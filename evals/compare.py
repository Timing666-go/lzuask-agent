"""python -m evals.compare <baseline> <candidate>"""
import argparse
import json
from pathlib import Path


def read(directory):
    def load(name):
        return json.loads((directory / name).read_text(encoding="utf-8"))

    config = load("config.json")
    rows = [json.loads(line) for line in (directory / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    by_trial = {(r["id"],r["trial"]): r for r in rows}
    if len(by_trial) != len(rows) or len(rows) != config["cases"] * config["repeat"]:
        raise ValueError("结果不完整或包含重复轮次")
    return config, load("summary.json"), by_trial


def regressions(before, after):
    # 先逐题逐轮比较。其他题的提升不能掩盖已经通过的流程或内容退化。
    lost = []
    for key, row in before.items():
        newer = after[key]
        for field in ("status", "process_status", "quality_status"):
            if row.get(field) == "pass" and newer.get(field) != "pass":
                lost.append(f"{key[0]} #{key[1]} {field}")
        if newer.get("judge_error") or newer["status"] == "error":
            lost.append(f"{key[0]} #{key[1]} error")
    return lost


def compare(left, right):
    a, old, before = read(left)
    b, new, after = read(right)
    for field in ("mode", "dataset", "repeat", "corpus", "judge"):
        if a[field] != b[field]:
            raise ValueError(f"{field} 不一致，不能对比")
    if before.keys() != after.keys():
        raise ValueError("样本与轮次不匹配")
    lines = [f"# {left.name} → {right.name}", "",
             f"索引 {a.get('lexical')} → {b.get('lexical')}", "",
             f"Git {a['revision']} → {b['revision']}，模型 {a['model']} → {b['model']}", "",
             "| 分组 | 指标 | 基线 | 实验 | 差值 | 计数 |", "|---|---|---:|---:|---:|---:|"]
    for group, first in sorted(old.items()):
        if "/" in group and not group.startswith("ask/"):
            continue
        second = new[group]
        for key in ("pass","fail","error","unscored","review"):
            x, y = (s["statuses"].get(key,0) for s in (first,second))
            if x or y:
                lines.append(f"| {group} | {key} | {x} | {y} | {y-x:+} | {first['count']} |")
        for key in sorted(first["metrics"].keys() & second["metrics"].keys()):
            if key.endswith("estimated_cny") and a.get("price") != b.get("price"):
                continue
            x, y = first["metrics"][key], second["metrics"][key]
            # 指标缺失时不把不同样本集合的平均数相减。
            def observed(rows):
                return {k for k,r in rows.items() if group in (r["module"], r["module"]+"/"+r["track"])
                        and (key in r["scores"] or r.get(key) is not None or key in r.get("usage", {})
                             or key.removeprefix("judge_") in r.get("judge_usage", {}) and key.startswith("judge_"))}
            delta = f"{y['mean']-x['mean']:+.4f}" if observed(before)==observed(after) else "样本不同"
            lines.append(f"| {group} | {key} | {x['mean']:.4f} | {y['mean']:.4f} | {delta} | {x['n']} / {y['n']} |")
    lines.extend(["", "## 逐题状态变化", ""])
    for key, row in before.items():
        changed = after[key]
        if row["status"] != changed["status"] or row["checks"] != changed["checks"]:
            lines.append(f"- {key[0]} #{key[1]} {row['status']} → {changed['status']} "
                         + ", ".join(k for k,v in changed["checks"].items() if not v))
    lost = regressions(before, after)
    lines.extend(["", "## 回归与异常", "", *(f"- {item}" for item in lost)])
    if not lost:
        lines.append("未发现新增退化或运行异常。")
    return "\n".join(lines)+"\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--gate", action="store_true", help="出现单题退化或运行异常则返回非零值")
    args = parser.parse_args()
    try:
        content = compare(args.baseline, args.candidate)
    except ValueError as exc:
        parser.error(str(exc))
    path = args.candidate / "comparison.md"
    path.write_text(content, encoding="utf-8")
    print(path)
    if args.gate and regressions(read(args.baseline)[2], read(args.candidate)[2]):
        raise SystemExit(1)
