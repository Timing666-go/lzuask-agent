import asyncio
import json
import re
from collections import deque
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, TextContent

from app.core.config import ChannelSettings
from app.core.logging import get_logger
from app.modules.channel.schemas import CompanyCheck, SearchHit

logger = get_logger(__name__)

BOCHA_URL = "https://api.bocha.cn/v1/web-search"
QCC_BASE = "https://agent.qcc.com/mcp"
AWARD_DOMAINS = ("ccgp.gov.cn", "ggzy.gov.cn", "ccgp-gansu.gov.cn", "ggzyjy.gansu.gov.cn")
AWARD_PAGE_LIMIT = 2
BOCHA_MAX_CALLS_PER_MINUTE = 30
CREDIT_CODE = re.compile(r"[0-9A-HJ-NPQRTUWXY]{18}")
ACTIVE_REGISTRATIONS = {"存续", "在业", "正常", "开业", "在营", "存续(在营、开业、在册)", "存续（在营、开业、在册）"}
CORE_RISK_TOOLS = {
    "get_business_exception": "经营异常",
    "get_serious_violation": "严重违法",
    "get_dishonest_info": "失信信息",
    "get_high_consumption_restriction": "限制高消费",
    "get_judgment_debtor_info": "被执行人",
}


class ChannelProviderError(Exception):
    def __init__(self, message: str, code: str = "upstream") -> None:
        super().__init__(message)
        self.code = code


def source_host(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and not parts.username and not parts.password:
            return parts.hostname or ""
    except ValueError:
        pass
    return ""


def in_domains(url: str, domains: tuple[str, ...]) -> bool:
    host = source_host(url)
    # 主机名需与指定域名相同，或为它的子域名，避免把相似域名纳入来源范围。
    return bool(host and any(host == domain or host.endswith("." + domain) for domain in domains))


# 区域履历只读取白名单站点的中标或成交结果公告，排除采购意向、候选公示和更正等。
def is_award_notice(hit: SearchHit) -> bool:
    title = re.sub(r"[()（）\s]", "", hit.title)
    if any(word in title for word in ("候选人", "更正", "终止", "废标", "采购意向", "资格预审")):
        return False
    return in_domains(hit.url, AWARD_DOMAINS) and any(
        phrase in title for phrase in ("中标公告", "成交公告", "中标结果", "成交结果", "采购结果")
    )


def _first_text(result: CallToolResult) -> str:
    return next((item.text for item in result.content if isinstance(item, TextContent)), "")


def _result_data(result: CallToolResult) -> dict:
    if result.isError:
        error_text = _first_text(result)
        if "429" in error_text or "限流" in error_text:
            raise ChannelProviderError("企业核验达到上游频率限制。", "rate_limit")
        raise ChannelProviderError("企查查暂时无法完成本次查证。")

    if isinstance(result.structuredContent, dict):
        data = result.structuredContent
    else:
        try:
            content = _first_text(result).strip()
            fence = chr(96) * 3
            if content.startswith(fence):
                content = content.split("\n", 1)[-1].removesuffix(fence).strip()
            data = json.loads(content)
        except ValueError as exc:
            raise ChannelProviderError("企查查返回了无法识别的数据。") from exc

    # 展开企查查 MCP 返回的外层包装，业务字段仍使用上游名称。
    while isinstance(data, dict):
        key = next((key for key in ("data", "result", "Result") if key in data), None)
        if key is None:
            return data
        nested = data[key]
        if not isinstance(nested, dict) or any(
            field in data for field in ("企业名称", "企业信息", "风险因子扫描")
        ):
            return data
        data = nested
    raise ChannelProviderError("企查查返回了无法识别的数据。")


def _code(data: dict) -> str:
    raw = data.get("统一社会信用代码")
    code = raw.strip().upper() if isinstance(raw, str) else ""
    return code if CREDIT_CODE.fullmatch(code) else ""


def _select_company(data: dict, query: str) -> str:
    entries = data.get("企业信息")
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        entries = []
    entries = [item for item in entries if isinstance(item, dict)]
    exact = {code for item in entries if item.get("企业名称") == query and (code := _code(item))}
    if len(exact) == 1:
        return exact.pop()
    if str(data.get("匹配结果", "")).startswith("唯一精确匹配"):
        matched = entries[0] if len(entries) == 1 else data if not entries else {}
        # 对简称也要求登记全称直接包含该名称，避免关联命中转查集团。
        if query in str(matched.get("企业名称") or ""):
            return _code(matched)
    return ""


def _risk_counts(data: dict) -> dict[str, int]:
    rows = data.get("风险因子扫描")
    if not isinstance(rows, list):
        return {}
    counts: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        tool = row.get("明细工具")
        count = row.get("条目数")
        if isinstance(tool, str) and tool in CORE_RISK_TOOLS and type(count) is int and count >= 0:
            counts[tool] = max(count, counts.get(tool, 0))
    return counts


class ChannelProviders:
    def __init__(self, config: ChannelSettings, http: httpx.AsyncClient) -> None:
        self.config = config
        self.http = http
        self._search_lock = asyncio.Lock()
        self._search_times: deque[float] = deque(maxlen=BOCHA_MAX_CALLS_PER_MINUTE)

    @property
    def search_configured(self) -> bool:
        return bool(self.config.bocha_api_key.get_secret_value().strip())

    async def search(self, query: str, *, domains: tuple[str, ...] = ()) -> list[SearchHit]:
        from app.core.tool_retry import retry_read

        try:
            return await retry_read("channel.web_search", lambda: self._search(query, domains), timeout=12)
        except (TimeoutError, httpx.HTTPError) as exc:
            raise ChannelProviderError("博查搜索暂时不可用。") from exc

    async def _search(self, query: str, domains: tuple[str, ...]) -> list[SearchHit]:
        key = self.config.bocha_api_key.get_secret_value().strip()
        if not key:
            raise ChannelProviderError("拓渠道尚未配置博查 API Key。", "configuration")
        data = {"query": query, "count": 5, "summary": True}
        if domains:
            data["include"] = "|".join(domains)
        try:
            # 在当前服务实例内串行请求，并同时限制最短发起间隔和滚动一分钟内的调用次数。
            # 同一次搜索的不同查询与其他用户请求共用上游配额。
            async with self._search_lock:
                clock = asyncio.get_running_loop().time
                now = clock()
                target = self._search_times[-1] + 1.01 if self._search_times else now
                if len(self._search_times) == BOCHA_MAX_CALLS_PER_MINUTE:
                    target = max(target, self._search_times[0] + 60.01)
                if target > now:
                    await asyncio.sleep(target - now)
                self._search_times.append(clock())
                response = await self.http.post(BOCHA_URL, json=data, headers={"Authorization": f"Bearer {key}"})
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("code") not in (200, "200", None):
                raise ChannelProviderError("博查搜索暂时不可用。")
            envelope = payload.get("data")
            if not isinstance(envelope, dict):
                raise ChannelProviderError("博查搜索返回了无法识别的数据。")
            pages = envelope.get("webPages") or {}
            rows = pages.get("value", [])
            if not isinstance(rows, list):
                raise ChannelProviderError("博查搜索返回了无法识别的数据。")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (408, 500, 502, 503, 504):
                raise
            if exc.response.status_code == 429:
                raise ChannelProviderError("博查搜索达到请求频率限制。", "rate_limit") from exc
            raise ChannelProviderError("博查搜索暂时不可用。") from exc
        except (ValueError, AttributeError) as exc:
            raise ChannelProviderError("博查搜索暂时不可用。") from exc

        hits = []
        seen: set[str | tuple[str, str]] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            title = str(row.get("name") or "").strip()
            if not title or len(url) > 1800 or (url and not source_host(url)):
                continue
            if domains and not in_domains(url, domains):
                continue
            snippet = str(row.get("snippet") or "").strip()
            summary = str(row.get("summary") or "").strip()
            excerpt = summary if not snippet or snippet in summary else "\n".join(filter(None, (snippet, summary)))
            key = url or (title, excerpt)
            if key in seen:
                continue
            seen.add(key)
            hits.append(SearchHit(
                title=title[:200],
                url=url,
                snippet=excerpt[:1600],
                site=str(row.get("siteName") or "")[:100],
                published_at=str(row.get("datePublished") or "")[:40],
            ))
        return hits[:5]

    async def fetch_awards(self, hits: list[SearchHit]) -> dict[str, str]:
        # 只让满足公告条件的链接进入 Fetch MCP，先去重，再限制每次请求要读取的页数。
        allowed = list(dict.fromkeys(hit.url for hit in hits if is_award_notice(hit)))[:AWARD_PAGE_LIMIT]
        if not self.config.fetch_enabled or not allowed:
            return {}
        command = StdioServerParameters(
            command="uvx",
            args=[
                "--from", "mcp-server-fetch==2026.12.5", "mcp-server-fetch",
                "--timeout-ms", "4500", "--no-readability-js", "--allowed-hosts",
                *(host for domain in AWARD_DOMAINS for host in (domain, "*." + domain)),
            ],
        )
        bodies: dict[str, str] = {}
        try:
            async with asyncio.timeout(16):
                async with stdio_client(command) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()

                        async def fetch(url: str) -> None:
                            try:
                                result = await session.call_tool(
                                    "fetch", {"url": url, "max_length": 9500},
                                    read_timeout_seconds=timedelta(seconds=5),
                                )
                                if not result.isError and (body := _first_text(result).strip()):
                                    bodies[url] = body[:9500]
                            except Exception as exc:
                                logger.info("channel_fetch_notice_failed", error_type=type(exc).__name__)

                        await asyncio.gather(*(fetch(url) for url in allowed))
        except Exception as exc:
            logger.info("channel_fetch_unavailable", error_type=type(exc).__name__)
        return bodies

    async def lookup_company(
        self, name: str, *, need_profile: bool = False, check_risk: bool = True,
    ) -> CompanyCheck:
        token = self.config.qcc_api_key.get_secret_value().strip()
        if not token:
            return CompanyCheck(note="企查查未配置，企业登记和风险待核验。")
        headers = {"Authorization": f"Bearer {token}"}
        check = CompanyCheck()
        try:
            async with asyncio.timeout(17), httpx.AsyncClient(headers=headers, timeout=5) as qcc_http:
                async with streamable_http_client(
                    f"{QCC_BASE}/company/stream", http_client=qcc_http,
                ) as (reader, writer, _):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        # 完整企业名称直接查登记。简称先定位唯一信用代码，再按代码查询登记并核对返回主体。
                        exact_name = name.endswith(("有限公司", "有限责任公司", "股份公司"))
                        expected_code = ""
                        if not exact_name:
                            result = await session.call_tool("get_company_by_query", {"searchKey": name})
                            expected_code = _select_company(_result_data(result), name)
                            if not expected_code:
                                return CompanyCheck(note="未定位到唯一企业登记主体，请核对企业全称。")
                        result = await session.call_tool(
                            "get_company_registration_info", {"searchKey": expected_code or name},
                        )
                        registration = _result_data(result)
                        registered_name = registration.get("企业名称")
                        code = _code(registration)
                        name_matches = (
                            registered_name == name if exact_name
                            else isinstance(registered_name, str) and name in registered_name
                        )
                        if not code or not name_matches or (expected_code and code != expected_code):
                            return CompanyCheck(note="企查查返回的登记主体不一致。")
                        check = CompanyCheck(
                            name=registered_name,
                            credit_code=code,
                            registration_status=str(registration.get("登记状态") or ""),
                            checked_at=datetime.now(UTC),
                        )
                        if check_risk:
                            if not check.registration_status:
                                return check.model_copy(update={"note": "登记状态缺失，请人工复核。"})
                            if check.registration_status not in ACTIVE_REGISTRATIONS:
                                return check.model_copy(update={"risk_status": "flagged", "note": "登记状态需复核。"})
                        # 只有线索仍需要主营业务来支持匹配时，才多查一次企业简介。
                        if need_profile:
                            try:
                                result = await session.call_tool(
                                    "get_company_profile", {"searchKey": code},
                                    read_timeout_seconds=timedelta(seconds=3),
                                )
                                profile = _result_data(result)
                                if profile.get("企业名称") == check.name:
                                    products = profile.get("主营产品")
                                    if isinstance(products, list):
                                        check.business_products = [
                                            item.strip()[:80] for item in products[:12]
                                            if isinstance(item, str) and item.strip()
                                        ]
                            except Exception as exc:
                                logger.info("channel_company_profile_unavailable", error_type=type(exc).__name__)

                if not check_risk:
                    return check

                async with streamable_http_client(
                    f"{QCC_BASE}/risk/stream", http_client=qcc_http,
                ) as (reader, writer, _):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        result = await session.call_tool("get_company_risk_scan", {"searchKey": check.credit_code})
                        risk = _result_data(result)
        except Exception as exc:
            logger.info("channel_company_verification_incomplete", error_type=type(exc).__name__)
            return check.model_copy(update={"note": "企业查证未完成，可能是上游超时、限流或权限不足。"})

        if risk.get("企业名称") != check.name or (
            "统一社会信用代码" in risk and _code(risk) != check.credit_code
        ):
            return check.model_copy(update={"note": "风险结果与业务承担主体不一致。"})

        # 任一核心风险项有记录就标记待复核。只有所需风险项全部返回且为零，才标记为 clear。
        counts = _risk_counts(risk)
        flagged = [label for tool, label in CORE_RISK_TOOLS.items() if counts.get(tool, 0) > 0]
        if flagged:
            return check.model_copy(update={"risk_status": "flagged", "risk_items": flagged, "note": "核心风险项有记录，请复核。"})
        if counts.keys() >= CORE_RISK_TOOLS.keys():
            return check.model_copy(update={"risk_status": "clear"})
        return check.model_copy(update={"note": "核心风险字段未完整返回，请复核。"})

