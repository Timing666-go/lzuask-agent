from datetime import datetime, timedelta, timezone

from app.core.model_context import estimate_text_tokens
from app.modules.memory.context import MemorySelection, select_memory
from app.modules.memory.extraction import extract_candidates, filter_candidates, skip_profile
from app.modules.memory.retrieval import retrieve_workflow_profile, select_teacher_profile
from app.modules.memory.schemas import MemoryCandidate, MemorySource, WORKFLOW_MEMORY_NAMES, WORKFLOW_PROFILE_FIELDS
from app.modules.memory.service import consolidate, current_topics, read_profile


def labels(items):
    return sorted(f"{i.field}={i.value}" for i in items)


async def run(data, trace, env):
    user = env.user
    accepted = []
    async with env.sessions() as session:
        for step in data["steps"]:
            text = step["text"]
            source = MemorySource(datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(seconds=step["at"]), None)
            module = step["module"]
            before = await read_profile(session, user)
            command = step.get("command")
            with trace.span("extract", module=module, at=step["at"]):
                if env.live:
                    edits = await extract_candidates(text, workflow_name=WORKFLOW_MEMORY_NAMES.get(module),
                        topics=await current_topics(session, user, source), command=command)
                else:
                    # 回放模型输出。引用在本次临时库解析，绝不把标准画像作为模型入参。
                    edits = []
                    for raw in step["edits"]:
                        edit = MemoryCandidate.model_validate(dict(operation="add", scope="user", evidence=text) | raw)
                        if edit.operation == "update" and not edit.target_ref:
                            edit.target_ref = next((i.reference for i in before
                                if i.field == edit.field and i.value == edit.previous_value), None)
                        edits.append(edit)
                    edits = filter_candidates(text, edits, command=command)
                    if module != "ask":
                        edits = [e for e in edits if e.field in WORKFLOW_PROFILE_FIELDS]
            # 记录过滤后真正交给合并层的操作。局部 update 与等价的 forget + add 统一计分。
            for edit in edits:
                if edit.operation == "update":
                    accepted.append(f"{step['at']}:forget:{edit.field}={edit.previous_value}")
                action = "add" if edit.operation == "update" else edit.operation
                accepted.extend(f"{step['at']}:{action}:{edit.field}={value}" for value in edit.values)
            with trace.span("consolidate", operations=[e.operation for e in edits]):
                await consolidate(session, user, source, edits)
                await session.commit()
                after = await read_profile(session, user)
            trace.log("profile", values=labels(after))
        read_user = env.other if data.get("other_user") else user
        query = data["query"]
        target = data["target"]
        with trace.span("retrieve", target=target):
            if target == "ask":
                items = await read_profile(session, read_user)
                chosen = () if skip_profile(query) else select_teacher_profile(items, query, fields=data["fields"])
                selection = select_memory(MemorySelection(profile=chosen), available_tokens=data.get("budget", 256))
            else:
                selection = await retrieve_workflow_profile(session, read_user, query, module=target)
        trace.log("inject", estimated_tokens=estimate_text_tokens(selection.render()), values=labels(selection.profile))
        profile = labels(await read_profile(session, user))
        return dict(profile=profile, injected=labels(selection.profile), accepted=sorted(accepted))
