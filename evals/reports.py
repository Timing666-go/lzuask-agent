import json
from collections import Counter, defaultdict
from math import ceil
from statistics import mean


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["module"] + "/" + row["track"]].append(row)
        groups[row["module"]].append(row)
    stats = {}
    for name, group in groups.items():
        values, trials = defaultdict(list), defaultdict(list)
        for row in group:
            trials[row["id"]].append(row["status"])
            for k, v in row["scores"].items():
                values[k].append(v)
            for k in ("duration_ms", "first_text_ms"):
                if row.get(k) is not None:
                    values[k].append(row[k])
            for prefix, key in (("", "usage"), ("judge_", "judge_usage")):
                for k, v in row.get(key, {}).items():
                    values[prefix + k].append(v)
        graded = [v for v in trials.values() if not {"unscored", "review"}.intersection(v)]
        stats[name] = dict(process=dict(Counter(r.get("process_status", r["status"]) for r in group)),
                           quality=dict(Counter(r.get("quality_status", "not_applicable") for r in group)),
                           count=len(group), statuses=dict(Counter(r["status"] for r in group)),
                           all_pass=sum(all(s == "pass" for s in v) for v in graded), graded=len(graded),
                           metrics={k:dict(mean=mean(v), n=len(v)) for k,v in values.items()})
        for k in ("duration_ms", "first_text_ms"):
            if k in values:
                for p in (50,95):
                    stats[name]["metrics"][k][f"p{p}"] = sorted(values[k])[ceil(len(values[k])*p/100)-1]
    return stats


def report(path, meta, rows):
    stats = summarize(rows)
    (path / "summary.json").write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    lines = ["# LZU_ASK 评测", "", f"模式 {meta['mode']} · Git {meta['revision']} · "
             f"{meta['cases']} 个场景 · 每题 {meta['repeat']} 次", "",
             f"教师词法基线 {meta.get('lexical')}，负例未生成答案。其余离线场景使用模型回放或外部服务桩。"
             if meta["mode"] == "offline" else "真实模型调用。渠道搜索与工商使用固定样本。问答和文稿经模型评审后才计综合通过，评审未经人工校准。",
             "流程通过代表场景的确定性检查通过。教师名单为非穷尽标注，检索命中不代表回答正确。"
             "延迟含业务执行，不含索引构建、账号初始化和可选 Judge。", "",
             "| 模块 / 分组 | 通过 | 失败 | 异常 | 未判分 | 待复核 | 全部轮次通过 / 可判场景 | P50 / P95 ms |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for name, s in sorted(stats.items()):
        counts = " | ".join(str(s["statuses"].get(k,0)) for k in ("pass","fail","error","unscored","review"))
        ms = s["metrics"]["duration_ms"]
        lines.append(f"| {name} | {counts} | {s['all_pass']} / {s['graded']} | {ms['p50']} / {ms['p95']} |")
    lines.extend(["", "## 流程与内容分开统计", ""])
    for name, group in sorted(stats.items()):
        if "/" not in name:
            lines.append(f"- {name} 流程 {group['process']}，内容评审 {group['quality']}")
    lines.extend(["", "## 分项指标", "", "| 分组 | 指标 | 均值 | 样本数 |", "|---|---|---:|---:|"])
    for name,s in sorted(stats.items()):
        if "/" in name and not name.startswith("ask/"):
            continue
        for key,m in sorted(s["metrics"].items()):
            if key != "duration_ms":
                lines.append(f"| {name} | {key} | {m['mean']:.4f} | {m['n']} |")
    lines.extend(["", "## 失败、异常及未判分", ""])
    for row in rows:
        if row["status"] != "pass":
            keys = [k for k,passed in row["checks"].items() if not passed]
            lines.append(f"- {row['id']} #{row['trial']} {row['status']} "
                         + (row.get("error") or ", ".join(keys) or row.get("judge_error") or row.get("quality_status") or "当前模式没有适用判据"))
    (path / "report.md").write_text("\n".join(lines)+"\n", encoding="utf-8")
