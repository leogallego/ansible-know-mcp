"""Summarize trusted pytest JUnit output without hiding failures."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from xml.etree import ElementTree


def summarize(path: Path, *, advisory: bool = False, outcome: str = "unknown") -> tuple[str, bool]:
    """Require successful execution and consistent JUnit before reporting PASS."""
    label = "Live-network tests (advisory, non-gating)" if advisory else "Deterministic integration tests"
    if not path.is_file():
        return f"## {label}\n\nFAILED: JUnit report is missing; this run is not verified.\n", True
    try:
        root = ElementTree.parse(path).getroot()
    except (ElementTree.ParseError, OSError):
        return f"## {label}\n\nFAILED: JUnit report is unreadable; this run is not verified.\n", True
    if root.tag not in {"testsuites", "testsuite"}:
        return f"## {label}\n\nFAILED: Unrecognized JUnit root; this run is not verified.\n", True

    cases = list(root.iter("testcase"))
    failed = sum(case.find("failure") is not None or case.find("error") is not None for case in cases)
    skipped = sum(case.find("skipped") is not None for case in cases)
    passed = len(cases) - failed - skipped
    inconsistent = False
    for suite in root.iter():
        if suite.tag not in {"testsuite", "testsuites"}:
            continue
        suite_cases = list(suite.iter("testcase"))
        counts = {
            "tests": len(suite_cases),
            "failures": sum(len(case.findall("failure")) for case in suite_cases),
            "errors": sum(len(case.findall("error")) for case in suite_cases),
            "skipped": sum(len(case.findall("skipped")) for case in suite_cases),
        }
        for name, expected in counts.items():
            if name not in suite.attrib:
                continue
            try:
                actual = int(suite.attrib[name])
            except ValueError:
                inconsistent = True
            else:
                inconsistent |= actual != expected
    unsuccessful = failed > 0 or passed == 0 or outcome != "success" or inconsistent
    # Advisory only (#298 review): validation/error tests can pass
    # without any successful upstream operation, so a run where most
    # live tests were skipped is an outage signal, not a clean result.
    majority_skipped = advisory and skipped > passed
    if majority_skipped:
        unsuccessful = True
    status = "FAILED / NOT VERIFIED" if unsuccessful else "PASSED"
    report = f"## {label}\n\n**{status}** — {passed} passed, {failed} failed/errors, {skipped} skipped.\n"
    report += f"\nExecution outcome: {outcome}. JUnit totals consistent: {not inconsistent}.\n"
    if majority_skipped:
        report += (
            "\nMajority of live tests skipped — likely an upstream "
            "outage; treated as not verified.\n"
        )
    if advisory:
        report += "\nAdvisory failures do not block merging, but are not a clean test result.\n"
    return report, unsuccessful


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit", type=Path)
    parser.add_argument("--advisory", action="store_true")
    parser.add_argument(
        "--outcome", choices=("success", "failure", "cancelled", "skipped", "unknown"), default="unknown",
    )
    args = parser.parse_args()
    report, unsuccessful = summarize(args.junit, advisory=args.advisory, outcome=args.outcome)
    print(report)  # noqa: T201 — console output is this CLI's interface.
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(report)
    return int(unsuccessful)


if __name__ == "__main__":
    raise SystemExit(main())
