"""判分与业务执行隔离。只有标注可穷尽时才使用完整的 IR 指标。"""
from math import log2


def ranking(ids, grades, k=10, *, complete=False):
    if k < 1:
        raise ValueError("k 应为正整数")
    top = list(dict.fromkeys(ids))[:k]
    positives = {key for key, grade in grades.items() if grade > 0}
    if not positives:
        return {}
    ranks = [i for i, key in enumerate(top, 1) if key in positives]
    coverage = len(ranks) / len(positives)
    if not complete:
        return {f"anchor_coverage@{k}": coverage, f"anchor_hit@{k}": int(bool(ranks)),
                f"anchor_mrr@{k}": 1 / ranks[0] if ranks else 0}

    def dcg(values):
        return sum((2**value - 1) / log2(rank + 1) for rank, value in enumerate(values, 1))

    ideal = dcg(sorted(grades.values(), reverse=True)[:k])
    return {f"recall@{k}": coverage, f"precision@{k}": len(ranks) / k,
            f"mrr@{k}": 1 / ranks[0] if ranks else 0,
            f"ndcg@{k}": dcg([grades.get(key, 0) for key in top]) / ideal}


def sets(actual, expected, prefix):
    actual, expected = set(actual), set(expected)
    tp = len(actual & expected)
    # 空集负例单独判对错，避免大量空样本抬高正例 F1。
    scores = {}
    if actual:
        scores[prefix + "_precision"] = tp / len(actual)
    if expected:
        scores[prefix + "_recall"] = tp / len(expected)
    if expected or actual:
        scores[prefix + "_f1"] = 2 * tp / (len(actual) + len(expected))
    return scores


def score(case, out, mode, identities=None):
    checks, scores = {}, {}
    gold = case.gold
    if case.module == "ask":
        # 跨学院的同名同邮箱档案按同一人评估。限定学院或具体档案时严格遵循请求范围。
        aliases = {} if case.input.get("filters") else (identities or {})
        def person(tid):
            return aliases.get(tid, tid)
        grades = {}
        for teacher in gold["relevant_teachers"]:
            key = person(teacher["teacher_id"])
            grades[key] = max(grades.get(key, 0), teacher["relevance_grade"])
        if mode == "live":
            if gold.get("conditions", {}).get("directory_only"):
                checks["directory_only"] = not {"search_teacher_papers", "search_user_attachments"}.intersection(out.get("tools", []))
            if "tool_calls" in out:
                scores["tool_calls"] = out["tool_calls"]
                checks["within_budget"] = out["tool_calls"] <= 7
            checks["complete_evidence"] = not out["incomplete"] and not out["tool_errors"]
        if case.track == "negative_rag":
            if mode == "live":
                if not grades:
                    checks["no_substitution"] = not out["answer_ids"] and not out["citations"]
                    checks["abstention_status"] = out["status"] == "insufficient_evidence"
                else:
                    # 有依据地纠正错误前提时允许引用目标教师，不能要求统一返回拒答状态。
                    checks["no_unrelated_citation"] = set(map(person, out["answer_ids"])) <= grades.keys()
                    checks["evidence_or_abstention"] = bool(out["citations"]) or out["status"] == "insufficient_evidence"
            return checks, scores
        if out.get("retrieved"):
            for k in (5, 10):
                scores.update(ranking(map(person, out["ids"]), grades, k))
            if mode == "offline":
                checks["anchor_hit@10"] = bool(scores["anchor_hit@10"])
        if mode == "live":
            answered = set(map(person, out["answer_ids"]))
            anchor = bool(answered & grades.keys())
            scores["answer_anchor"] = int(anchor)
            if out.get("retrieved") and not scores["anchor_hit@10"]:
                # 首次漏召回后，后续改写、SQL 或档案查询也能找回正确教师。
                scores["recovered_after_miss"] = int(anchor)
            required = set(map(person, gold.get("required_teacher_ids", [])))
            if required:
                checks["required_teachers"] = required <= answered
            conditions = gold.get("conditions", {})
            if conditions.get("cover_each_branch_in_answer"):
                branches = conditions["branches"]
                scores["branch_anchor_coverage"] = sum(
                    bool(answered.intersection(map(person, b["anchor_teacher_ids"]))) for b in branches
                ) / len(branches)
                # 非穷尽标注只能确认命中。对于完全落在标注内的答案，可确定是否缺少某个方向。
                if answered <= grades.keys() and not conditions.get("same_teacher_required"):
                    checks["all_branches"] = scores["branch_anchor_coverage"] == 1
            if conditions.get("allow_clarification") and not answered and not out["citations"]:
                checks["clarification_candidate"] = bool(out["answer"].strip())
            else:
                checks["cited"] = bool(out["citations"]) and bool(answered)
        # 仅度量逐字引文。没有逐字命中不等于语义上无依据。
        quotes = gold["evidence"]
        if quotes:
            clean = lambda s: "".join(s.split())
            scores["quote_coverage"] = sum(
                any(person(tid) == person(q["teacher_id"]) and clean(q["quote"]) in clean(body)
                    for tid, body in out.get("context", [])) for q in quotes
            ) / len(quotes)
        return checks, scores

    for key, value in gold.items():
        if key == "forbidden" and case.module == "memory":
            checks[key] = not set(value).intersection(out["profile"] + out["injected"])
        elif case.module == "proposal" and mode == "live" and key == "stages" and value:
            # 真实模型允许一次格式重试和一次按需修订。回放模式仍须精确复现脚本。
            checks[key] = out[key] in [
                ["generate", *retry, "reflection", *revise, "finalize"]
                for retry in ([], ["regenerate"]) for revise in ([], ["revise"])
            ]
        else:
            checks[key] = key in out and out[key] == value
    if case.module == "memory":
        for key in ("profile", "injected", "accepted"):
            scores.update(sets(out[key], gold[key], key))
        scores["injection_exact"] = int(checks["injected"])
        scores["profile_exact"] = int(checks["profile"])
        if case.track in ("temporary", "third_party", "uncertain", "ungrounded", "skip_write"):
            scores["incorrect_write"] = int(bool(out["profile"]))
        if gold.get("forbidden"):
            # 应删除的方向来自独立标注；即使模型漏掉遗忘操作也要被捕获。
            scores["stale_injected"] = int(bool(set(out["injected"]) & set(gold["forbidden"])))
        if case.track == "isolation":
            scores["other_account_leak"] = int(bool(out["injected"]))
    if case.module == "team":
        if gold["status"] != "clarify":
            scores["role_coverage"] = out["count"] / case.input["count"]
        if "replan" in gold and gold["replan"]:
            scores["replan_gain"] = out["count"] - out["initial_count"]
        scores["tool_calls"] = out["tool_calls"]
        scores["budget_violation"] = int(out["tool_calls"] > 16)
        checks["within_budget"] = out["tool_calls"] <= 16
    if case.module == "channel":
        scores["search_calls"] = out["calls"]
        scores["lookup_calls"] = out["lookups"]
    return checks, scores
