"""Offline benchmark. Run with --source pointing at either revision's src directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
from time import perf_counter_ns

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def read(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def corpus(scale=False):
    from ach.registry.models import Capability, VerifiedMaintainerCapability
    cards = []
    for row in read("resolver_cards.json"):
        key, kind, text = row["id"], row["type"], row["description"]
        roles = list(row.get("profession", {}).values())
        meta = {"display_names": row.get("display_names", []), "purpose_role_context": roles,
                "purpose_descriptions": [text], "purpose_evidence": {"fields": ["description"]}}
        formal = kind == "workflow"
        if not formal:
            meta["admission_kind"] = "review_choice_v1"
        prefix = "library" if formal else ".review-choice-library/entries"
        cls = Capability if formal else VerifiedMaintainerCapability
        cards.append(cls(id=key, type=kind, name=roles[0] if roles else key, description=text,
                         asset_path=f"{prefix}/{kind}s/{key}", trust_level="reviewed",
                         compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
                         source_metadata=meta))
    if scale:
        known = {(c.type, c.id) for c in cards}
        catalog = ROOT / "src/ach/resources/review-catalog.json"
        for item in json.loads(catalog.read_text(encoding="utf-8"))["items"]:
            prefix, key = item["asset_id"].split("/", 1)
            kind = prefix[:-1]
            if (kind, key) not in known:
                cards.append(VerifiedMaintainerCapability(
                    id=key, type=kind, name=key, trust_level="reviewed",
                    asset_path=".review-choice-library/entries/" + item["asset_id"],
                    source_metadata={"admission_kind": "review_choice_v1"}))
    return cards


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "src")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--scale", action="store_true", help="add ID-only distractors from public inventory")
    parser.add_argument("--challenge", action="store_true", help="use the separate transfer questions")
    opt = parser.parse_args()
    source = opt.source.resolve()

    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "urllib.Request", "subprocess.Popen"}:
            raise RuntimeError(f"unexpected external activity during the benchmark: {event}")

    sys.addaudithook(offline)
    sys.path.insert(0, str(source))
    from ach import resolver
    if Path(resolver.__file__).resolve() != source / "ach/resolver.py":
        parser.error("wrong resolver was imported, check --source")
    resolve_task = resolver.resolve_task
    queries = read("resolver_challenge_cases.json" if opt.challenge else "resolver_golden_cases.json")
    assert opt.runs > 0 and len({q["task"] for q in queries}) == len(queries)
    cards = corpus(opt.scale)
    ids = {c.type + ":" + c.id for c in cards}
    assert all(set(q["expected"] + q.get("forbidden", [])) <= ids for q in queries)
    start = perf_counter_ns()
    resolve_task(queries[0]["task"], cards)
    cold = (perf_counter_ns()-start)/1e6
    durations, results = [], []
    for run in range(opt.runs):
        for i, q in enumerate(queries):
            start = perf_counter_ns()
            plan = resolve_task(q["task"], cards)
            durations.append((perf_counter_ns()-start)/1e6)
            actual = [s.type + ":" + s.id for s in plan.selected]
            if run:
                assert actual == results[i]["actual"] and list(plan.missing) == results[i]["missing"], q["task"]
                continue
            results.append({**q, "actual": actual, "missing": list(plan.missing)})
    positives = [r for r in results if r["expected"]]

    def hit(r, k):
        return bool(set(r["expected"]) & set(r["actual"][:k]))

    metrics = {"top1": [sum(hit(r, 1) for r in positives), len(positives)],
               "top3": [sum(hit(r, 3) for r in positives), len(positives)]}
    for group in sorted({r["kind"] for r in results}):
        rows = [r for r in results if r["kind"] == group]
        if group in ("intent", "named"):
            metrics[group+"_recall"] = [sum(hit(r, len(r["actual"])) for r in rows), len(rows)]
        else:
            metrics[group+"_false_positives"] = [sum(bool(r["actual"]) for r in rows), len(rows)]
    metrics["extra_predictions"] = [sum(bool(set(r["actual"])-set(r["expected"])) for r in positives),
                                    len(positives)]
    metrics["p95_ms"] = round(sorted(durations)[math.ceil(.95*len(durations))-1], 3)
    metrics["p50_ms"] = round(statistics.median(durations), 3)
    metrics["cold_first_ms"] = round(cold, 3)
    failures = [r for r in results if (not hit(r, 1) if r["expected"] else bool(r["actual"]))
                or set(r["actual"]) & set(r.get("forbidden", []))]
    digest = hashlib.sha256(json.dumps([queries, read("resolver_cards.json")],
                                       sort_keys=True).encode()).hexdigest()
    print(json.dumps(dict(cases=len(queries), cards=len(cards), runs=opt.runs, suite=digest, metrics=metrics,
                          failures=failures, results=results), ensure_ascii=False, indent=2))
    print(len(cards), len(queries), metrics, file=sys.stderr)


if __name__ == "__main__":
    main()
