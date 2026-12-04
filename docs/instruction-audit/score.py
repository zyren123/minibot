"""Apply the frozen score and prune rule after both blind grading batches."""

from collections import defaultdict
import json
from pathlib import Path
from statistics import median
import sys


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main(control, labels):
    conditions = dict(line.split("\t") for line in (control / "key.tsv").read_text(encoding="utf-8").splitlines())
    exposure = {
        record["trial"]: record
        for line in (control / "exposure.json").read_text(encoding="utf-8").splitlines()
        if (record := json.loads(line))
    }
    scores = defaultdict(list)
    rows = []
    graded = set()
    for label in labels:
        key = load(control / f"{label}-key.json")
        grades = {row["candidate"]: row for row in load(control / f"{label}-judgment.json")["grades"]}
        for artifact in load(control / f"{label}-input.json"):
            candidate = artifact["candidate"]
            trial = key[candidate]
            if trial in graded:
                raise ValueError(f"Repeated trial {trial}")
            graded.add(trial)
            probes = {name: result["passed"] for name, result in artifact["artifacts"].items()}
            duplicates = probes.pop("duplicate_asset")
            stale = probes.pop("stale_asset")
            point_total = sum(probes.values()) + int(duplicates and stale)
            grade = grades[candidate]
            judge_total = int(grade["correctness"]) + int(grade["coverage"])
            score = point_total + judge_total
            condition = conditions[trial]
            scores[condition].append(score)
            run = exposure[trial]
            if not run["root_injected"] or not run["usage"]:
                raise ValueError(f"Missing exposure or completion evidence for {trial}")
            rows.append({
                "condition": condition, "candidate": f"{label}/{candidate}", "archive": point_total,
                "judge": judge_total, "total": score, "first_input_tokens": run["first_input_tokens"],
                "all_input_tokens": run["usage"]["input_tokens"], "reason": grade["reason"],
                "probe_results": {**probes, "duplicate_asset": duplicates, "stale_asset": stale},
            })
    medians = {condition: median(values) for condition, values in scores.items()}
    winner = None
    if all(len(scores[condition]) == 3 for condition in "ABC"):
        a, b, c = (medians[condition] for condition in "ABC")
        if a >= max(b, c) + 2:
            winner = "A"
        elif b >= c + 2:
            winner = "B"
        else:
            winner = "C"
    print(json.dumps({"medians": medians, "winner": winner, "trials": sorted(
        rows, key=lambda row: (row["condition"], row["candidate"]),
    )}, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve() / "control", sys.argv[2:])
