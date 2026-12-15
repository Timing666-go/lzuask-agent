"""A12 改造前后查证输入的离线复算。

只读本地教师库，不调用模型、向量库或任何付费接口，因此产出全部是 token 估算，
不是提供方回传的实测用量。

- 改造前：按 HEAD 版工具的原始规则复算（SQL 长名单整条拼接后由作答侧按 2200 字符硬切；
  教师详情为 profile + markdown[:2600] 再硬切；知识库父块取 ch.content[:900]）。
- 改造后：直接调用当前实现，取真实回执与装配片段。

用法：& ".\\.venv\\Scripts\\python.exe" scripts\\measure_context_repair.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

from app.core.model_context import estimate_text_tokens
from app.modules.teacher.passages import select_teacher_excerpt
from app.infra.faculty_db import faculty_repo
from app.modules.ask.agent.schemas import EvidenceCollector
from app.modules.ask.agent.tools import get_teacher_detail, search_teachers_sql
from app.modules.teacher.profiles import read_teacher_markdown
from app.modules.teacher.scope import TeacherScope

OLD_TOOL_MESSAGE_CHARS = 2200  # 改造前作答/查证侧的 ToolMessage 硬切长度


def _ctx(**overrides):
    base = dict(
        collector=EvidenceCollector(), named_teacher_ids=(), lookup_scope=TeacherScope(),
        question="", tool_results=[], extraction_used=False, excluded_recommendation_ids=(),
        previous_constraints={}, teacher_scope=TeacherScope(), previous_teacher_ids=(),
        resolved_teacher_ids=(), paper_year_from=None, recommendation_limit=None,
        attachment_ids=(), attachment_text_cache={},
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _run(tool, ctx, **kwargs):
    return asyncio.run(tool.coroutine(runtime=SimpleNamespace(context=ctx), **kwargs))


def _old_sql_receipt(rows):
    blocks = []
    for index, row in enumerate(rows, start=1):
        fields = [
            f"姓名：{row['name']}", f"学院：{row['college']}",
            f"职称：{row.get('title') or '未注明'}",
        ]
        if row.get("research_interests"):
            fields.append(f"研究方向：{row['research_interests'][:220]}")
        if row.get("email"):
            fields.append(f"邮箱：{row['email']}")
        if row.get("office"):
            fields.append(f"办公地点：{row['office']}")
        blocks.append(f"[c{index}] {'；'.join(fields)}\n教师ID：{row['teacher_id']}")
    return f"本次返回 {len(rows)} 条符合条件的教师记录：\n\n" + "\n\n".join(blocks)


def _old_detail_receipt(teacher):
    profile = (
        f"姓名：{teacher['name']}\n学院：{teacher['college']}\n"
        f"职称：{teacher.get('title') or '未注明'}\n邮箱：{teacher.get('email') or '未注明'}\n"
        f"办公地点：{teacher.get('office') or '未注明'}\n"
        f"研究方向：{(teacher.get('research_interests') or '')[:400]}"
    )
    markdown = read_teacher_markdown(teacher["teacher_id"]) or (teacher.get("biography") or "")
    return f"[c1] 教师完整档案\n教师ID：{teacher['teacher_id']}\n{profile}\n\n{markdown[:2600]}"


def main() -> int:
    rows = faculty_repo.search_teachers(limit=20)
    if not rows:
        print("教师库为空，无法复算。")
        return 1

    print("== 场景一：长名单（每个学院取前 20 位，改造前会被 2200 字符硬切）==")
    colleges = sorted({row["college"] for row in faculty_repo.search_teachers(limit=200) if row.get("college")})
    totals = {"old_chars": 0, "old_tokens": 0, "old_kept": 0, "new_chars": 0, "new_tokens": 0,
              "new_items": 0, "rows": 0, "clipped_colleges": 0, "pages": 0}
    for college in colleges:
        candidates = faculty_repo.search_teachers(college, None, None, None, 20)
        if not candidates:
            continue
        old = _old_sql_receipt(candidates)
        old_sent = old[:OLD_TOOL_MESSAGE_CHARS]
        old_kept = old_sent.count("教师ID：")
        new = _run(search_teachers_sql, _ctx(), college=college, limit=20)
        payload = json.loads(new)
        items = payload.get("items", [])
        totals["old_chars"] += len(old_sent)
        totals["old_tokens"] += estimate_text_tokens(old_sent)
        totals["old_kept"] += old_kept
        totals["new_chars"] += len(new)
        totals["new_tokens"] += estimate_text_tokens(new)
        totals["new_items"] += len(items)
        totals["rows"] += len(candidates)
        totals["pages"] += 1
        totals["clipped_colleges"] += old_kept < len(candidates)
        if old_kept < len(candidates):
            print(
                f"{college}：命中 {len(candidates)} 位 | 改造前 {len(old)} 字符 / "
                f"{estimate_text_tokens(old)} tok，硬切后只剩 {old_kept} 位的姓名与教师 ID | "
                f"改造后本页 {len(items)} 位（每条身份完整）+ 游标续页"
            )
    if totals["pages"]:
        print(
            f"合计 {totals['pages']} 个学院、{totals['rows']} 条记录：改造前硬切后总计可辨识 "
            f"{totals['old_kept']} 位（{totals['old_tokens']} tok，{totals['clipped_colleges']} 个学院发生丢失）| "
            f"改造后首页合计 {totals['new_items']} 位身份完整，{totals['new_tokens']} tok，其余靠 next_cursor 续页"
        )

    print("\n== 场景二：单教师详情（改造前为 2600 字符前缀再硬切）==")
    longest = max(rows, key=lambda row: len(read_teacher_markdown(row["teacher_id"]) or ""))
    old_detail = _old_detail_receipt(longest)
    new_detail = _run(get_teacher_detail, _ctx(), teacher_id=longest["teacher_id"])
    print(
        f"{longest['name']}：改造前 {len(old_detail)} 字符 / {estimate_text_tokens(old_detail)} tok，"
        f"硬切后 {min(len(old_detail), OLD_TOOL_MESSAGE_CHARS)} 字符"
        f"（保留章节标记 {old_detail[:OLD_TOOL_MESSAGE_CHARS].count('##')} 个）| "
        f"改造后概览 {len(new_detail)} 字符 / {estimate_text_tokens(new_detail)} tok，"
        f"章节导航 {len(json.loads(new_detail).get('sections', []))} 个，完整档案转存证据区"
    )

    print("\n== 场景三：知识库父块摘录（改造前后都只送片段）==")
    markdown = read_teacher_markdown(longest["teacher_id"]) or ""
    block = markdown[:4000] or "（无档案正文）"
    question = "这位老师近年主持了哪些科研项目"
    old_chunk = block[:900]
    new_chunk = select_teacher_excerpt(block, question, 220, max_chars=280)
    print(
        f"父块 {len(block)} 字符：改造前送 {len(old_chunk)} 字符 / {estimate_text_tokens(old_chunk)} tok"
        f"（与问题无关的前缀）；改造后送 {len(new_chunk)} 字符 / {estimate_text_tokens(new_chunk)} tok"
        f"（按问题选段），完整父块保留在证据区供引用回查"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())