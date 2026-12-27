"""Compare hybrid, graph and personalized retrieval on a labeled course.

Input JSON is a list of objects with "query" and "expected_content_ids".
Run against a test account and a course the account can access in the supplied role.
Set AI_SERVICE_SECRET in the environment. Reports contain no source excerpts.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
from pathlib import Path

import httpx


def evaluate(client: httpx.Client, args: argparse.Namespace, cases: list[dict]) -> dict:
    if not cases or any(not case["expected_content_ids"] or not case["query"].strip() for case in cases):
        raise ValueError("Each case requires a query and at least one expected content ID")
    modes = [("hybrid", False, False), ("graph", True, False)]
    if args.role == "student":
        modes.append(("personalized", True, True))

    report = {}
    for mode, graph, personalize in modes:
        reciprocal_ranks = []
        hit_count = 0
        latencies = []
        for case in cases:
            response = client.post("/ai/agents/course-search", json={
                "user_id": args.user_id, "course_id": args.course_id, "role": args.role,
                "query": case["query"], "graph": graph, "personalize": personalize, "limit": 5,
            })
            response.raise_for_status()
            data = response.json()
            expected = set(case["expected_content_ids"])
            first = next(
                (hit["rank"] for hit in data["results"] if hit["reference"]["content_id"] in expected),
                None,
            )
            hit_count += first is not None
            reciprocal_ranks.append(1.0 / first if first else 0.0)
            latencies.append(response.elapsed.total_seconds() * 1000)
        report[mode] = {
            "cases": len(cases),
            "hit_rate_at_5": hit_count / len(cases),
            "mrr_at_5": statistics.mean(reciprocal_ranks),
            "median_ms": round(statistics.median(latencies)),
            "max_ms": round(max(latencies)),
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--course-id", required=True, type=int)
    parser.add_argument("--user-id", required=True, type=int)
    parser.add_argument("--role", choices=("student", "teacher"), default="student")
    args = parser.parse_args()
    secret = os.environ.get("AI_SERVICE_SECRET")
    if not secret:
        parser.error("Set AI_SERVICE_SECRET")
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    with httpx.Client(base_url=args.base_url, headers={"X-AI-Secret": secret}, timeout=25) as client:
        print(json.dumps(evaluate(client, args, cases), indent=2))


if __name__ == "__main__":
    main()
