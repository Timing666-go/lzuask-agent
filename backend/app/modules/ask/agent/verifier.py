import re
from typing import Any

from langchain_core.messages import AIMessage
from langgraph.runtime import Runtime

from app.modules.ask.agent.schemas import LzuAgentContext, LzuAgentState
from app.core.logging import get_logger

logger = get_logger(__name__)

_CITATION_RE = re.compile(r"\[c(\d+)\]")
_INSUFFICIENT_HINTS = (
    "未检索到足够资料",
    "没有检索到相关",
    "未找到相关教师",
    "资料不足",
    "无法确认",
)


def _extract_last_ai_text(state: LzuAgentState) -> str:
    for msg in reversed(state.get("messages", [])):
        if isinstance(msg, AIMessage) and not msg.tool_calls and msg.text:
            return msg.text
    return ""


async def verifier_node(
    state: LzuAgentState,
    runtime: Runtime[LzuAgentContext],
) -> dict[str, Any]:
    """后置防幻觉 Verifier 节点：
    1. 校验回答中的 [cN] 是否真实存在于本轮工具收集的 citations_by_id 中；
    2. 自动清洗伪造的 [cN] 标记；
    3. 按前端契约组装严格的 citations（仅 teacher 来源）与 teacher_ids；
    4. 判定最终状态 answered / insufficient_evidence。
    """
    raw_answer = _extract_last_ai_text(state)
    collector = runtime.context.collector
    allowed = set(runtime.context.lookup_scope.teacher_ids)
    valid_citations_map = {
        cid: citation for cid, citation in collector.citations_by_id.items()
        if citation.get("source_type") == "teacher" and (not allowed or citation["teacher_id"] in allowed)
    }

    # 1. 提取并过滤回答中出现的 [cN]
    cited_ids: list[str] = []
    hallucinated_ids: list[str] = []

    def _replace_marker(match: re.Match[str]) -> str:
        cid = f"c{match.group(1)}"
        if cid in valid_citations_map:
            if cid not in cited_ids:
                cited_ids.append(cid)
            return f"[{cid}]"
        hallucinated_ids.append(cid)
        return ""

    cleaned_answer = _CITATION_RE.sub(_replace_marker, raw_answer).strip()
    if hallucinated_ids:
        logger.warning(f"Verifier 拦截并清除了伪造引用标记: {hallucinated_ids}")

    # Only citations actively used in the answer can become reference cards.
    final_citations = [valid_citations_map[cid] for cid in cited_ids]

    # 3. 收集严格校验过的 teacher_ids
    verified_teacher_ids: list[str] = []
    for cit in final_citations:
        tid = cit.get("teacher_id", "")
        if tid and tid not in verified_teacher_ids:
            verified_teacher_ids.append(tid)

    # 4. 判定最终状态与 route
    looks_insufficient = (
        not final_citations
        and not collector.used_attachment_tools
        and any(hint in cleaned_answer for hint in _INSUFFICIENT_HINTS)
    )
    status = "insufficient_evidence" if looks_insufficient else "answered"
    if runtime.context.incomplete_evidence:
        cleaned_answer += "\n\n部分查证未完成，以上结论以已取得的资料为准。"

    route = "rag" if (collector.used_teacher_tools or collector.used_attachment_tools or final_citations) else "general"

    logger.info(
        f"Verifier 校验完成: status={status}, route={route}, "
        f"citations={len(final_citations)}, teachers={len(verified_teacher_ids)}"
    )
    return {
        "route": route,
        "verified_status": status,
        "verified_answer": cleaned_answer,
        "verified_teacher_ids": verified_teacher_ids,
        "verified_citations": final_citations,
        "output_incomplete": bool(state.get("output_incomplete")),
    }
