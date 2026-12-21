import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
from langchain_core.messages import AIMessage, HumanMessage
from mcp.types import CallToolResult, TextContent
from pydantic import SecretStr

from app.core.config import ChannelSettings
from app.core.security import SlidingWindowRateLimiter
from app.infra.database import get_session
from app.main import app
from app.modules.auth.deps import require_current_user
from app.modules.channel import providers as transport
from app.modules.channel.providers import ChannelProviderError, ChannelProviders, _select_company
from app.modules.channel.schemas import (
    ChannelSearchRequest, ChannelSearchResult, CompanyDraft, CompanyDrafts, SearchHit, SearchPlan,
)
from app.modules.channel.service import ChannelService
from app.modules.channel.workflow import build_channel_graph
from app.modules.conversation.workflow import PlanningContext

PARENT = "宁德时代"
OPERATOR = "广东邦普"
CHILD_NAME = "广东邦普循环科技有限公司"
CHILD_CODE = "91440600000000000A"
SUPPLIER = "甘肃光仪技术有限公司"
AWARD_URL = "https://www.ccgp.gov.cn/cggg/dfgg/zbgg/202611/example.htm"
AWARD_TITLE = "光纤传感中试验证技术服务中标（成交）结果公告"
BUSINESS_URL = "https://www.catl.com/solution/recycling/"
RESEARCH_URL = "https://example.test/tech"
RESEARCH_NEED = "面向高校征集低温再生工艺联合攻关方案。"


class FakeModel:
    def __init__(self):
        self.planning_inputs = []

    def with_structured_output(self, model, **kwargs):
        async def invoke(messages):
            if model is SearchPlan:
                self.planning_inputs.extend(messages)
                return SearchPlan(topic="动力电池回收", application="电池材料再生", engineering="低温再生工艺")
            assert model is CompanyDrafts
            data = json.loads(messages[-1].text)
            ids = {source["title"]: source["id"] for source in data["sources"]}
            business = ids["循环回收业务"]
            drafts = [
                CompanyDraft(
                    company_name=OPERATOR, business_scope="动力电池回收和材料再生", parent_group=PARENT,
                    parent_quote=f"{CHILD_NAME}（以下简称“{OPERATOR}”）是{PARENT}旗下子公司", source_ids=[business, 99],
                ),
                CompanyDraft(company_name="材料未提到的公司", source_ids=[business]),
            ]
            if "联合攻关课题" in ids:
                research = ids["联合攻关课题"]
                drafts.extend([
                    CompanyDraft(company_name=CHILD_NAME, research_need_quote=RESEARCH_NEED, source_ids=[research]),
                    CompanyDraft(
                        company_name="材料创新公司", research_need_quote="虚构的攻关需求",
                        source_ids=[ids["材料创新公司产品介绍"]],
                    ),
                ])
            return CompanyDrafts(companies=drafts)
        return SimpleNamespace(ainvoke=invoke)


class FakeProviders:
    search_configured = True

    def __init__(self, *, research_available=True):
        self.research_available = research_available
        self.queries = []
        self.lookups = []

    async def search(self, query):
        self.queries.append(query)
        if "产品 业务" in query:
            return [SearchHit(
                "循环回收业务", BUSINESS_URL,
                f"{CHILD_NAME}（以下简称“{OPERATOR}”）是{PARENT}旗下子公司，负责动力电池回收和材料再生业务。",
            )]
        if not self.research_available:
            raise ChannelProviderError("测试研发查询暂时不可用。")
        return [
            SearchHit("联合攻关课题", RESEARCH_URL, f"{CHILD_NAME} {RESEARCH_NEED}"),
            SearchHit("材料创新公司产品介绍", "", "材料创新公司提供电极材料分选服务。"),
        ]

    async def lookup_company(self, name, *, need_profile, check_risk):
        self.lookups.append((name, need_profile, check_risk))
        raise ChannelProviderError("测试企查查暂时不可用。")


def test_channel_passes_materials_to_the_query_planner():
    model = FakeModel()
    planning = PlanningContext(
        history=[HumanMessage(content="帮我找电池回收的企业"), AIMessage(content="找到行业候选线索")],
        document="附加要求，中试应涵盖再生材料纯度", images=["data:image/png;base64,cGlj"],
    )
    graph = build_channel_graph(model, FakeProviders())
    result = asyncio.run(graph.ainvoke({"request": ChannelSearchRequest(requirement="继续查中试能力")}, context=planning))
    assert result["companies"]
    assert "帮我找电池回收的企业" in model.planning_inputs[1].text
    current = model.planning_inputs[-1]
    assert "中试应涵盖再生材料纯度" in current.text
    assert current.content[-1]["image_url"]["url"] == planning.images[0]


def test_channel_lists_companies_without_awards_or_available_registration():
    service = ChannelService.__new__(ChannelService)
    service.providers = FakeProviders()
    service.graph = build_channel_graph(FakeModel(), service.providers)

    found = asyncio.run(service.search(ChannelSearchRequest(requirement="储能")))
    business, other = found.companies
    assert business.company_name == CHILD_NAME
    assert business.parent_group == PARENT
    assert business.business_scope == "动力电池回收和材料再生"
    assert business.research_need == RESEARCH_NEED
    assert [source.url for source in business.sources] == [RESEARCH_URL, BUSINESS_URL]
    assert other.company_name == "材料创新公司"
    assert other.business_scope == ""
    assert other.research_need == ""
    assert other.sources == []
    assert service.providers.lookups == [(other.company_name, True, False)]
    assert len(service.providers.queries) == 2
    assert all("甘肃" not in query and "中标" not in query for query in service.providers.queries)


def test_channel_preserves_business_results_if_research_search_is_unavailable():
    providers = FakeProviders(research_available=False)
    graph = build_channel_graph(FakeModel(), providers)
    result = asyncio.run(graph.ainvoke({"request": ChannelSearchRequest(
        requirement="动力电池回收", region="甘肃", purpose="pilot_validation",
    )}))

    assert [company.company_name for company in result["companies"]] == [CHILD_NAME]
    assert not result["companies"][0].research_need
    assert result["warnings"] == ["研发需求：测试研发查询暂时不可用。"]
    assert all("甘肃" in query for query in providers.queries)
    assert "中试验证" in providers.queries[1]


def test_company_name_resolution_does_not_pick_first_affiliated_candidate():
    data = {
        "匹配结果": "多候选",
        "企业信息": [
            {"企业名称": "宁德时代新能源科技股份有限公司", "统一社会信用代码": "91350900587527783P"},
            {"企业名称": CHILD_NAME, "统一社会信用代码": CHILD_CODE},
        ],
    }
    assert _select_company(data, OPERATOR) == ""
    assert _select_company(data, CHILD_NAME) == CHILD_CODE
    data["匹配结果"] = "唯一精确匹配"
    data["企业信息"].pop()
    assert _select_company(data, OPERATOR) == ""


def test_company_lookup_uses_the_subsidiary_code_for_risk_or_business_profile(monkeypatch):
    calls = []

    @asynccontextmanager
    async def streamable_http(url, *, http_client):
        assert http_client.headers["Authorization"] == "Bearer test-token"
        yield url, None, None

    class Session:
        def __init__(self, url, _writer):
            self.url = url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def initialize(self):
            pass

        async def call_tool(self, name, args, **kwargs):
            calls.append((self.url, name, args["searchKey"]))
            registration = {
                "企业名称": CHILD_NAME, "统一社会信用代码": CHILD_CODE, "登记状态": "在业",
            }
            if name == "get_company_by_query":
                data = {"匹配结果": "唯一精确匹配", "企业信息": [registration]}
            elif name == "get_company_registration_info":
                data = registration
            elif name == "get_company_profile":
                data = {"企业名称": CHILD_NAME, "主营产品": ["再生电池材料"]}
            else:
                assert name == "get_company_risk_scan"
                data = {
                    "企业名称": CHILD_NAME,
                    "风险因子扫描": [
                        {"明细工具": tool, "条目数": int(tool == "get_business_exception")}
                        for tool in transport.CORE_RISK_TOOLS
                    ],
                }
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))])

    monkeypatch.setattr(transport, "streamable_http_client", streamable_http)
    monkeypatch.setattr(transport, "ClientSession", Session)

    async def verify():
        async with httpx.AsyncClient() as client:
            settings = ChannelSettings(QCC_API_KEY=SecretStr("test-token"))
            return await ChannelProviders(settings, client).lookup_company(OPERATOR)

    result = asyncio.run(verify())
    assert calls == [
        ("https://agent.qcc.com/mcp/company/stream", "get_company_by_query", OPERATOR),
        ("https://agent.qcc.com/mcp/company/stream", "get_company_registration_info", CHILD_CODE),
        ("https://agent.qcc.com/mcp/risk/stream", "get_company_risk_scan", CHILD_CODE),
    ]
    assert result.risk_status == "flagged"
    assert result.risk_items == ["经营异常"]

    async def profile():
        async with httpx.AsyncClient() as client:
            settings = ChannelSettings(QCC_API_KEY=SecretStr("test-token"))
            return await ChannelProviders(settings, client).lookup_company(
                CHILD_NAME, need_profile=True, check_risk=False,
            )

    calls.clear()
    details = asyncio.run(profile())
    assert details.business_products == ["再生电池材料"]
    assert calls == [
        ("https://agent.qcc.com/mcp/company/stream", "get_company_registration_info", CHILD_NAME),
        ("https://agent.qcc.com/mcp/company/stream", "get_company_profile", CHILD_CODE),
    ]


def test_bocha_uses_native_domain_filter_and_validates_returned_hosts():
    def reply(request):
        assert request.headers["Authorization"] == "Bearer test-search"
        assert json.loads(request.content)["include"] == "ccgp.gov.cn"
        return httpx.Response(200, json={"code": 200, "data": {"webPages": {"value": [
            {"name": AWARD_TITLE, "url": AWARD_URL, "snippet": "候选公告", "summary": "候选公告，供应商名称：甘肃光仪技术有限公司。"},
            {"name": "第三方转载", "url": "https://example.cn/award"},
        ]}}})

    async def fetch():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            return await ChannelProviders(ChannelSettings(BOCHA_API_KEY=SecretStr("test-search")), client).search(
                "甘肃 光纤传感 中标", domains=("ccgp.gov.cn",),
            )

    hits = asyncio.run(fetch())
    assert [item.url for item in hits] == [AWARD_URL]
    assert SUPPLIER in hits[0].snippet


def test_bocha_retains_an_excerpt_that_has_no_link():
    def reply(_request):
        return httpx.Response(200, json={"data": {"webPages": {"value": [
            {"name": "企业业务简介", "snippet": "光仪技术提供传感器研发服务。"},
            {"name": "无效链接", "url": "javascript:alert(1)"},
        ]}}})

    async def search():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            settings = ChannelSettings(BOCHA_API_KEY=SecretStr("test-search"))
            return await ChannelProviders(settings, client).search("光纤传感 企业")

    assert asyncio.run(search()) == [SearchHit("企业业务简介", "", "光仪技术提供传感器研发服务。")]


def test_parallel_branches_respect_free_tier_start_interval():
    starts = []

    def reply(_request):
        starts.append(asyncio.get_running_loop().time())
        return httpx.Response(200, json={"code": 200, "data": {"webPages": {"value": []}}})

    async def fetch():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            providers = ChannelProviders(ChannelSettings(BOCHA_API_KEY=SecretStr("test-search")), client)
            await asyncio.gather(providers.search("one"), providers.search("two"))

    asyncio.run(fetch())
    assert len(starts) == 2
    assert starts[1] - starts[0] >= 1


def test_channel_normal_route_wraps_result_and_handles_missing_search_key(monkeypatch):
    class Service:
        async def search(self, body, *, planning=None):
            assert body.requirement == "光纤传感技术中试"
            return ChannelSearchResult(companies=[])

    class Session:
        async def rollback(self):
            pass

    monkeypatch.setitem(app.dependency_overrides, require_current_user, lambda: SimpleNamespace(user_id="test-user"))
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: Session())
    monkeypatch.setattr(app.state, "channel_service", Service(), raising=False)
    monkeypatch.setattr(app.state, "channel_limiter", SlidingWindowRateLimiter(5, 60), raising=False)

    async def check():
        with_key = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=with_key, base_url="http://test") as client:
            response = await client.post("/api/v1/channel/search", json={"requirement": "光纤传感技术中试"})
            assert response.status_code == 200
            assert response.json()["data"]["companies"] == []
            empty_service = ChannelService.__new__(ChannelService)
            empty_service.providers = SimpleNamespace(search_configured=False)
            app.state.channel_service = empty_service
            response = await client.post("/api/v1/channel/search", json={"requirement": "光纤传感技术中试"})
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "CHANNEL_NOT_CONFIGURED"

    asyncio.run(check())




def test_channel_short_prompt_and_bounded_retry():
    class Empty(FakeProviders):
        async def search(self, query):
            self.queries.append(query)
            return []

    for text, short in [("智能储能，电池检测站", True), ("智能储能，电池检测站点", False)]:
        model, providers = FakeModel(), Empty()
        graph = build_channel_graph(model, providers)
        result = asyncio.run(graph.ainvoke({"request": ChannelSearchRequest(requirement=text, region="甘肃")}))
        assert ("本轮不足10字" in model.planning_inputs[0].text) is short
        assert len(providers.queries) == 3 and all("甘肃" in q for q in providers.queries)
        assert not result["companies"] and result["warnings"]


def test_parent_requires_original_quote_naming_both_companies():
    from app.modules.channel.workflow import _company_list

    quote = "甲科技由乙集团持有全部权益"
    hit = SearchHit("企业情况", BUSINESS_URL, quote + "。丙集团旗下另有多家企业。")
    draft = CompanyDraft(company_name="甲科技", parent_group="乙集团", source_ids=[1], parent_quote=quote)
    assert _company_list(CompanyDrafts(companies=[draft]), [hit])[0].parent_group == "乙集团"
    for invalid in ("甲科技是乙集团子公司", "丙集团旗下另有多家企业", "乙集团持有全部权益", ""):
        draft.parent_quote = invalid
        assert not _company_list(CompanyDrafts(companies=[draft]), [hit])[0].parent_group
