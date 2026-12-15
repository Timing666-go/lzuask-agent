import asyncio

import httpx
from langchain.chat_models import init_chat_model

from app.core.context_budget import budgeted
from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.metrics import ModelMetrics
from app.modules.channel.providers import ChannelProviderError, ChannelProviders
from app.modules.channel.schemas import ChannelSearchRequest, ChannelSearchResult
from app.modules.channel.workflow import build_channel_graph
from app.modules.conversation.workflow import PlanningContext

logger = get_logger(__name__)


def channel_model():
    return init_chat_model(
        model=settings.llm.chat_model,
        model_provider="deepseek",
        api_key=settings.llm.api_key,
        max_retries=0,
        timeout=14,
        max_tokens=4096,
        extra_body={"thinking": {"type": "disabled"}},
    )


class ChannelService:
    def __init__(self, http: httpx.AsyncClient) -> None:
        # 复用应用提供的 HTTP 客户端。这个服务实例也持有搜索限流状态。
        self.providers = ChannelProviders(settings.channel, http)
        self.graph = build_channel_graph(channel_model(), self.providers)

    @budgeted("channel")
    async def search(self, request: ChannelSearchRequest, *, planning: PlanningContext | None = None) -> ChannelSearchResult:
        if not self.providers.search_configured:
            raise AppError(
                "CHANNEL_NOT_CONFIGURED",
                "拓渠道尚未配置博查 API Key，请联系管理员。",
                503,
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + settings.channel.timeout_seconds
        try:
            async with asyncio.timeout_at(deadline):
                result = await self.graph.ainvoke(
                    {"request": request}, config={"callbacks": [ModelMetrics()]},
                    context=planning,
                )
        except TimeoutError as exc:
            raise AppError("CHANNEL_TIMEOUT", "拓渠道查询超时，请缩小需求范围后重试。", 504) from exc

        companies = result["companies"]
        candidate = next((company for company in companies if not company.business_scope), None)
        # 最多补一家的主营产品。时间不足或工商接口不可用时，直接返回现有列表。
        remaining = deadline - loop.time()
        if candidate is not None and remaining > 0:
            try:
                async with asyncio.timeout(min(3.0, remaining)):
                    check = await self.providers.lookup_company(
                        candidate.company_name, need_profile=True, check_risk=False,
                    )
            except (TimeoutError, ChannelProviderError) as exc:
                logger.info("channel_business_enrichment_unavailable", error_type=type(exc).__name__)
            else:
                if check.business_products:
                    candidate.business_scope = "、".join(check.business_products[:4])
        return ChannelSearchResult(companies=companies, warnings=result["warnings"],
                                   expanded_requirement=result["plan"].expanded_requirement)
