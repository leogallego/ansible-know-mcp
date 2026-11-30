"""Summarize trusted pytest JUnit output without hiding failures."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from xml.etree import ElementTree


def summarize(path: Path, *, advisory: bool = False) -> tuple[str, bool]:
    """Return a Markdown report and whether any test failed or no tests ran."""
    label = "Live-network tests (advisory, non-gating)" if advisory else "Deterministic integration tests"
    if not path.is_file():
        return f"## {label}\n\nFAILED: JUnit report is missing; this run is not verified.\n", True
    try:
        root = ElementTree.parse(path).getroot()
    except (ElementTree.ParseError, OSError):
        return f"## {label}\n\nFAILED: JUnit report is unreadable; this run is not verified.\n", True

    cases = list(root.iter("testcase"))
    failed = sum(case.find("failure") is not None or case.find("error") is not None for case in cases)
    skipped = sum(case.find("skipped") is not None for case in cases)
    passed = len(cases) - failed - skipped
    unsuccessful = failed > 0 or passed == 0
    status = "FAILED / NOT VERIFIED" if unsuccessful else "PASSED"
    report = f"## {label}\n\n**{status}** — {passed} passed, {failed} failed/errors, {skipped} skipped.\n"
    if advisory:
        report += "\nAdvisory failures do not block merging, but are not a clean test result.\n"
    return report, unsuccessful


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit", type=Path)
    parser.add_argument("--advisory", action="store_true")
    args = parser.parse_args()
    report, unsuccessful = summarize(args.junit, advisory=args.advisory)
    print(report)  # noqa: T201 — console output is this CLI's interface.
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(report)
    return int(unsuccessful)


if __name__ == "__main__":
    raise SystemExit(main())
