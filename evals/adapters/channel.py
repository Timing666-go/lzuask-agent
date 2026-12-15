from types import SimpleNamespace

from app.core.exceptions import AppError
from app.modules.channel.providers import ChannelProviderError
from app.modules.channel.schemas import ChannelSearchRequest, SearchPlan, CompanyCheck
from app.modules.channel.service import ChannelService, channel_model
from app.modules.channel.workflow import build_channel_graph
from tests import test_channel as fixtures

from ..core import GraphTrace


async def run(data, trace, env):
    scenario = data["scenario"]

    class Model(fixtures.FakeModel):
        def with_structured_output(self, schema, **kwargs):
            delegate = super().with_structured_output(schema, **kwargs)

            async def invoke(messages):
                reply = await delegate.ainvoke(messages)
                if schema is SearchPlan:
                    reply.expanded_requirement = "寻找具备动力电池回收工艺的联合研发企业"
                elif scenario == "bad_quote":
                    for draft in reply.companies:
                        draft.research_need_quote = "杜撰的研究需求"
                elif scenario == "bad_parent":
                    for draft in reply.companies:
                        draft.parent_group = "无关集团"
                return reply
            return SimpleNamespace(ainvoke=invoke)

    class Providers(fixtures.FakeProviders):
        async def search(self, query):
            with trace.span("web_search", query=query):
                if scenario == "down":
                    self.queries.append(query)
                    raise ChannelProviderError("模拟查询失败")
                if scenario == "empty" or (scenario == "fallback" and "官网" not in query):
                    self.queries.append(query)
                    return []
                if scenario == "fallback":
                    self.queries.append(query)
                    return [fixtures.SearchHit("循环回收业务", fixtures.BUSINESS_URL,
                        f"{fixtures.CHILD_NAME}（简称“广东邦普”）从事循环回收业务。")]
                return await super().search(query)

        async def lookup_company(self, name, **kwargs):
            with trace.span("lookup_company", company=name):
                if scenario == "enrich":
                    self.lookups.append((name, kwargs["need_profile"], kwargs["check_risk"]))
                    return CompanyCheck(name=name, business_products=["材料分选"])
                return await super().lookup_company(name, **kwargs)

    providers = Providers(research_available=scenario != "partial")
    service = ChannelService.__new__(ChannelService)
    service.providers = providers
    model = channel_model() if env.live else Model()
    trace.log("providers", source="fixture")
    service.graph = build_channel_graph(model, providers).with_config(callbacks=[GraphTrace(trace)])
    request = ChannelSearchRequest(requirement=data["text"], region=data.get("region", ""))
    try:
        result = await service.search(request)
    except AppError as exc:
        if exc.code != "CHANNEL_SEARCH_FAILED":
            raise
        return dict(error=exc.code, calls=len(providers.queries), lookups=len(providers.lookups))
    companies = result.companies
    return dict(target_found=any(x.company_name == fixtures.CHILD_NAME for x in companies),
                target_sourced=any(x.company_name == fixtures.CHILD_NAME and x.sources for x in companies),
                names=[x.company_name for x in companies], needs=[x.research_need for x in companies],
                parent=companies[0].parent_group if companies else "",
                sources=[[s.url for s in x.sources] for x in companies],
                enriched=any(x.business_scope == "材料分选" for x in companies),
                expanded=bool(result.expanded_requirement), calls=len(providers.queries),
                warnings=bool(result.warnings), lookups=len(providers.lookups),
                region_ok=all(request.region in q for q in providers.queries))
