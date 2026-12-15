from app.modules.project.planner import ProjectPlan, plan_query
from app.modules.project.service import search_projects, set_bookmark


async def run(data, trace, env):
    query = data["query"]
    async with env.sessions() as session:
        with trace.span("plan"):
            plan = await plan_query(query) if env.live else ProjectPlan.model_validate(data["plan"])
        if plan is None:
            raise ValueError("未形成检索计划")
        trace.log("filters", plan=plan.model_dump())
        with trace.span("search"):
            found = await search_projects(session, env.user, query=query, plan=plan, kind=data.get("kind"),
                                          saved_only=False, limit=10, offset=0)
        ids = [x.project_id for x in found.items]
        out = dict(ids=ids, notice=bool(found.notice))
        if data.get("bookmark") and ids:
            with trace.span("bookmark_twice"):
                for _ in range(2):
                    await set_bookmark(session, env.user, ids[0], True)
                for label, uid in [("saved", env.user), ("others", env.other)]:
                    rows = await search_projects(session, uid, query="", kind=None, saved_only=True, limit=10, offset=0)
                    out[label] = [x.project_id for x in rows.items]
        return out
