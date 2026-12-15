"""固定预算的上下文压力测试。只比较送达给模型的片段，不能推断回答质量或真实账单。"""
import json
import os
import sys
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

if __name__ == "__main__":
    os.environ.setdefault("DEEPSEEK_API_KEY", "offline")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.core.model_context import estimate_text_tokens, fit_messages, message_tokens, select_excerpt
from app.modules.ask.agent.evidence import pack_tool_results


def cost(items):
    return estimate_text_tokens(json.dumps(items, ensure_ascii=False))


def legacy(messages, limit):
    # 复现原查证路径。单次工具先截到 2200 字，作答端按整份回执判断能否装入。
    out = []
    for item in messages:
        candidate = [*out, item.text[:2200]]
        if cost(candidate) <= limit:
            out = candidate
    return out


def benchmark():
    rows = []
    query = "比较光纤传感和储能方向，分别说明研究任务和验收指标"
    for limit in (4000, 8000, 16000):
        for length in (80, 700, 2500):
            markers, replies = [], []
            for i in range(3):
                sections = []
                for j in range(2):
                    index = 2*i + j + 1
                    marker = f"光纤传感研究任务{index}" if j == 0 else f"储能验收指标{index}"
                    markers.append(marker)
                    sections.append(f"[c{index}] 档案{index}\n" + "甲"*length + marker + "乙"*length)
                replies.append(ToolMessage("\n".join(sections), name="retrieve_teacher_kb", tool_call_id=str(i)))
            question = HumanMessage(query)
            call = AIMessage("", tool_calls=[dict(id=m.tool_call_id, name=m.name, args={}) for m in replies])
            batch = [question, call, *replies]
            fitted = fit_messages(batch, limit)
            document = "项目简介" + "甲"*length*5 + "光纤传感研究任务" + "乙"*length*5 + "储能验收指标"
            for policy in ("legacy", "current"):
                if policy == "legacy":
                    packed = legacy(replies, limit)
                    turns = batch if sum(map(message_tokens, batch)) <= limit else [question]
                    doc = document[:min(2400, (limit-20)//6)]
                else:
                    packed = pack_tool_results(replies, lambda x: x, limit, question=query)
                    turns = fitted
                    doc = select_excerpt(document, query, min(7200, (limit-20)*2//3))
                rows.append(dict(policy=policy, limit=limit, length=length,
                                 facts=sum(any(key in s for s in packed) for key in markers),
                                 documents=sum(k in doc for k in ("光纤传感研究任务", "储能验收指标")),
                                 paired=int([m.tool_call_id for m in turns[2:]] == ["0", "1", "2"]),
                                 peak=max(cost(packed), estimate_text_tokens(doc), sum(map(message_tokens, turns)))))
    return rows


def summary(rows):
    metrics = {}
    for policy in ("legacy", "current"):
        group = [r for r in rows if r["policy"] == policy]
        metrics[policy] = {key: f"{sum(r[key] for r in group)}/{len(group)*n}"
                           for key, n in (("facts", 6), ("documents", 2), ("paired", 1))}
        metrics[policy]["over_budget"] = sum(r["peak"] > r["limit"] for r in group)
    return metrics


if __name__ == "__main__":
    print(json.dumps(summary(benchmark()), indent=2))
