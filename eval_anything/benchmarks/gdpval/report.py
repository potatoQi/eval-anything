"""Pairwise preferences over completed tasks, with separate judge diagnostics."""

from collections import Counter, defaultdict
from math import log, sqrt


def preferences(votes):
    counts = Counter(v["outcome"] for v in votes)
    valid = counts["left"] + counts["right"] + counts["tie"]
    return {
        "compared": valid,
        "left_wins": counts["left"],
        "ties": counts["tie"],
        "right_wins": counts["right"],
        "errors": counts["error"],
        "left_preference": (counts["left"] + 0.5 * counts["tie"]) / valid if valid else None,
    }


def summarize(votes, rows):
    summary = preferences(votes)
    n = summary["compared"]
    # Hoeffding bound for independent scores in [0,1], including half-wins.
    p = summary["left_preference"]
    interval = None
    if n:
        margin = sqrt(log(40) / (2 * n))
        interval = [max(0, p - margin), min(1, p + margin)]

    groups = {name: defaultdict(list) for name in ("sector", "occupation", "judge")}
    positions = Counter()
    failures = Counter()
    attempts = []
    for vote in votes:
        row = rows[vote["task_id"]]
        for key in ("sector", "occupation"):
            groups[key][row[key]].append(vote)
        if "judge" in vote:
            groups["judge"][vote["judge"][0]].append(vote)
        if "winner" in vote:
            positions[vote["winner"]] += 1
            positions["left_as_" + ("A" if vote["a_source"] == "left" else "B")] += 1
        if vote["outcome"] == "error":
            failures[vote["error_kind"]] += 1
        attempts.extend(vote["attempts"])

    calls = [e for a in attempts for e in a["requests"] if e["operation"] == "verdict"]
    return {
        **summary,
        "selected": len(votes),
        "coverage": n / len(votes) if votes else None,
        "left_preference_ci95": interval,
        "positions": {k: positions[k] for k in ("A", "B", "tie", "left_as_A", "left_as_B")},
        "error_kinds": dict(failures),
        "judge_calls": {
            "count": len(calls),
            "retries": sum(e["attempt"] > 1 for e in calls),
            "seconds": round(sum(e["seconds"] for e in calls), 4),
            "usage_reports": sum("total_tokens" in e for e in calls),
            **{
                k: sum(e[k] for e in calls if k in e) if any(k in e for e in calls) else None
                for k in ("input_tokens", "output_tokens", "total_tokens")
            },
        },
        **{
            "by_" + name: {k: preferences(v) for k, v in group.items()}
            for name, group in groups.items()
        },
    }
