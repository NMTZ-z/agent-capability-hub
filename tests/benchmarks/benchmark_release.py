"""Measure a *disposable copy* of the public review catalog. No downloads or resource execution."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import replace
import hashlib
import json
from math import ceil
from pathlib import Path
import re
import sys
from time import perf_counter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# Preselected one-based positions, spanning all groups, for the expensive disk measurements.
SAMPLE = (1, 6, 11, 16, 19, 23, 26, 28, 34, 36, 41, 47, 50, 55, 59, 61, 69, 76, 86, 96)


def load_cases():
    data = (HERE / "release_blind_cases.json").read_bytes()
    cases = json.loads(data)
    old = [row for name in ("golden", "challenge")
           for row in json.loads((HERE / f"resolver_{name}_cases.json").read_bytes())]

    def normalize(row):
        return re.sub(r"\W+", "", row["task"].casefold())

    tasks = set(map(normalize, cases))
    assert len(tasks) == len(cases) and not tasks.intersection(map(normalize, old))
    return cases, hashlib.sha256(data).hexdigest()


def evaluate(case, selected, missing):
    targets = case["targets"]
    expected = {k for group in targets for k in group}
    named_miss = any("capability:" in m for m in missing)
    return {"kind": case["kind"], "picks": selected, "positive": bool(targets),
            "top1": bool(expected.intersection(selected[:1])),
            "top3": bool(expected.intersection(selected[:3])),
            "complete": bool(targets) and all(set(g).intersection(selected) for g in targets),
            "extra": bool(set(selected) - expected),
            "rejected": not targets and not selected and (case["kind"] != "missing" or named_miss)}


def percentile(samples):
    return round(sorted(samples)[ceil(len(samples) * .95) - 1], 3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "src")
    parser.add_argument("--snapshot-copy", type=Path, required=True, help="isolated copy, never a live data root")
    parser.add_argument("--disk", action="store_true", help="time full resolve_task_response on 20 preset tasks")
    parser.add_argument("--rows", action="store_true", help="include selected public IDs, no descriptions")
    opts = parser.parse_args()
    root, src = opts.snapshot_copy.resolve(), opts.source.resolve()
    if not (root / ".review-choice-library/entries").is_dir():
        parser.error("expected a disposable local snapshot with review receipts")

    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "urllib.Request"}:
            raise RuntimeError("benchmark requires an offline snapshot")

    sys.addaudithook(offline)
    sys.path.insert(0, str(src))
    from ach import resolver
    from ach.planning import resolve_task_response
    from ach.review_choice_library import ReviewChoiceLibrary
    if Path(resolver.__file__).resolve() != src / "ach/resolver.py":
        parser.error("unexpected resolver source")
    cases, digest = load_cases()
    start = perf_counter()
    cards = [replace(c, body="") for c in ReviewChoiceLibrary(root).capabilities()]
    load_ms = (perf_counter() - start) * 1000
    inventory = {r["asset_id"] for r in json.loads((ROOT / "src/ach/resources/review-catalog.json").read_bytes())["items"]}
    keys = {c.type + "s/" + c.id for c in cards}
    if len(keys) != 723 or len(cards) != 723 or not keys <= inventory:
        parser.error("expected 723 distinct verified public capabilities")
    assert {k for r in cases for group in r["targets"] for k in group} <= keys
    rows, samples, disk = [], [], []
    for trial in range(3):
        for pos, case in enumerate(cases):
            start = perf_counter()
            plan = resolver.resolve_task(case["task"], cards)
            samples.append((perf_counter() - start) * 1000)
            row = evaluate(case, [c.type + "s/" + c.id for c in plan.selected], plan.missing)
            if trial == 0:
                rows.append(row)
            else:
                assert row == rows[pos], pos + 1

    positive = [r for r in rows if r["positive"]]
    groups = {k: [r for r in rows if r["kind"] == k] for k in sorted({r["kind"] for r in rows})}
    report = {"suite": digest, "total": len(rows), "types": Counter(c.type for c in cards),
              "load_ms": round(load_ms, 3), "first_ms": round(samples[0], 3),
              "resolver_p95_ms": percentile(samples[1:]), "positive": len(positive),
              **{metric: sum(r[metric] for r in positive) for metric in ("top1", "top3", "complete", "extra")},
              "groups": {k: [sum(r["complete"] if r["positive"] else r["rejected"] for r in group), len(group)]
                         for k, group in groups.items()}}
    print(json.dumps(report), file=sys.stderr, flush=True)
    if opts.disk:
        for i in SAMPLE:
            start = perf_counter()
            result = resolve_task_response(root, cases[i-1]["task"], detail="summary")
            disk.append((perf_counter() - start) * 1000)
            assert [c["type"] + "s/" + c["id"] for c in result["selected"]] == rows[i-1]["picks"], i
        report.update(disk_p95_ms=percentile(disk), disk_ms=[round(ms, 3) for ms in disk])
    if opts.rows:
        report["rows"] = rows
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
