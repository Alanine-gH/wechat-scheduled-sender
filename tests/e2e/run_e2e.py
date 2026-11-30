# -*- coding: utf-8 -*-
"""Unified E2E test suite CLI runner.

Usage:
    ./vendor/python/python.exe tests/e2e/run_e2e.py --tier smoke -v
    ./vendor/python/python.exe tests/e2e/run_e2e.py --tier 1 -v
    ./vendor/python/python.exe tests/e2e/run_e2e.py --tier all --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import unittest
from typing import Dict, List, Optional

E2E_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(E2E_DIR))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

TIER_PATTERNS: Dict[str, List[str]] = {
    "smoke": ["test_e2e_00_harness_smoke.py"],
    "1": ["test_e2e_tier1_features.py"],
    "2": ["test_e2e_tier2_boundaries.py"],
    "3": ["test_e2e_tier3_pairwise.py"],
    "4": ["test_e2e_tier4_scenarios.py"],
    "r3": ["test_e2e_r3_packaging.py"],
}


def build_suite(tiers: List[str], pattern_filter: Optional[str] = None) -> unittest.TestSuite:
    loader = unittest.TestLoader()
    if pattern_filter:
        loader.testNamePatterns = [f"*{pattern_filter}*"]
    suite = unittest.TestSuite()
    seen = set()
    for t in tiers:
        if t == "all":
            order = ("smoke", "1", "2", "3", "4", "r3")
        else:
            order = (t,)
        for key in order:
            for fname in TIER_PATTERNS[key]:
                if fname in seen:
                    continue
                seen.add(fname)
                fpath = os.path.join(E2E_DIR, fname)
                if not os.path.isfile(fpath):
                    raise FileNotFoundError(f"Missing E2E test file: {fpath}")
                suite.addTests(loader.discover(start_dir=E2E_DIR, pattern=fname, top_level_dir=REPO_ROOT))
    return suite


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="WeChat Scheduled Sender E2E Test Runner")
    ap.add_argument(
        "--tier",
        action="append",
        choices=["smoke", "1", "2", "3", "4", "r3", "all"],
        help="Test tier(s) to execute (default: all)",
    )
    ap.add_argument("-v", "--verbose", action="store_true", help="Verbose unittest output")
    ap.add_argument("--json", action="store_true", dest="json_out", help="Print JSON summary")
    ap.add_argument("-k", "--filter", default=None, help="Substring filter for test names")
    args = ap.parse_args(argv)

    tiers = args.tier or ["all"]
    suite = build_suite(tiers, pattern_filter=args.filter)
    verbosity = 2 if args.verbose else 1

    stream = open(os.devnull, "w", encoding="utf-8") if args.json_out else sys.stderr
    t0 = time.perf_counter()
    try:
        runner = unittest.TextTestRunner(stream=stream, verbosity=verbosity)
        result = runner.run(suite)
    finally:
        if args.json_out:
            stream.close()
    elapsed = round(time.perf_counter() - t0, 3)

    if args.json_out:
        payload = {
            "tiers": tiers,
            "total": result.testsRun,
            "passed": result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped),
            "failures": len(result.failures),
            "errors": len(result.errors),
            "skipped": len(result.skipped),
            "elapsed_s": elapsed,
            "ok": result.wasSuccessful(),
            "failed_tests": [
                {"test": str(tc), "kind": "failure", "trace": tb}
                for tc, tb in result.failures
            ]
            + [
                {"test": str(tc), "kind": "error", "trace": tb}
                for tc, tb in result.errors
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
