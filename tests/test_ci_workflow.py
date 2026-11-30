"""Regression coverage for truthful CI selection, reporting, and E2E assertions."""

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from scripts.report_test_results import summarize

ROOT = Path(__file__).resolve().parents[1]


def test_workflow_actions_are_immutable_commit_pins():
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        workflow = yaml.safe_load(path.read_text())
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                action = step.get("uses", "")
                if action and not action.startswith("./"):
                    assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", action), (path, action)


def test_deterministic_and_network_ci_are_separate():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    jobs = workflow["jobs"]
    assert jobs["test"]["strategy"]["matrix"]["python-version"] == ["3.10", "3.11", "3.12", "3.13"]
    deterministic = jobs["integration"]
    assert not deterministic.get("continue-on-error", False)
    assert any("-m 'not network'" in step.get("run", "") for step in deterministic["steps"])
    assert not any(step.get("continue-on-error", False) for step in deterministic["steps"])
    live = jobs["network"]
    assert live["continue-on-error"] is True
    assert "advisory" in live["name"]
    assert any("-m network" in step.get("run", "") for step in live["steps"])
    assert not any(step.get("continue-on-error", False) for step in live["steps"])
    for job in (deterministic, live):
        assert any("report_test_results.py" in step.get("run", "") and step.get("if") == "always()"
                   for step in job["steps"])
        assert any(step.get("uses", "").startswith("actions/upload-artifact@") and step.get("if") == "always()"
                   for step in job["steps"])
    for job, step_id in ((deterministic, "deterministic"), (live, "live")):
        assert any(step.get("id") == step_id for step in job["steps"])
        assert any(f"steps.{step_id}.outcome" in step.get("run", "") for step in job["steps"])


@pytest.mark.parametrize(("body", "failed", "expected"), [
    ('<testcase name="ok"/>', False, "1 passed, 0 failed/errors"),
    ('<testcase name="bad"><failure/></testcase>', True, "0 passed, 1 failed/errors"),
    ('<testcase name="broken"><error/></testcase>', True, "0 passed, 1 failed/errors"),
    ('<testcase name="skip"><skipped/></testcase>', True, "0 passed, 0 failed/errors, 1 skipped"),
    ("", True, "NOT VERIFIED"),
])
def test_junit_summary_reflects_actual_outcome(tmp_path, body, failed, expected):
    path = tmp_path / "junit.xml"
    path.write_text(f"<testsuites><testsuite>{body}</testsuite></testsuites>")
    report, unsuccessful = summarize(path, advisory=True, outcome="success")
    assert unsuccessful is failed
    assert expected in report
    assert "advisory, non-gating" in report


@pytest.mark.parametrize("content", [None, "not xml"])
def test_missing_or_malformed_junit_is_not_clean(tmp_path, content):
    path = tmp_path / "junit.xml"
    if content is not None:
        path.write_text(content)
    report, unsuccessful = summarize(path)
    assert unsuccessful is True
    assert "not verified" in report


@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped", "unknown"])
def test_success_only_partial_report_does_not_override_failed_execution(tmp_path, outcome):
    path = tmp_path / "junit.xml"
    path.write_text('<testsuite tests="1"><testcase name="ok"/></testsuite>')
    report, unsuccessful = summarize(path, outcome=outcome)
    assert unsuccessful
    assert "**PASSED**" not in report


@pytest.mark.parametrize("xml", [
    '<not-junit><testcase name="ok"/></not-junit>',
    '<testsuite tests="2"><testcase name="ok"/></testsuite>',
    '<testsuite failures="1"><testcase name="ok"/></testsuite>',
    '<testsuite tests="unknown"><testcase name="ok"/></testsuite>',
])
def test_inconsistent_report_is_not_clean(tmp_path, xml):
    path = tmp_path / "junit.xml"
    path.write_text(xml)
    report, unsuccessful = summarize(path, outcome="success")
    assert unsuccessful
    assert "**PASSED**" not in report


async def test_http_blocker_teardown_catches_swallowed_attempt(tmp_path, monkeypatch):
    import httpx

    from tests.integration.test_mcp_e2e import client

    request = AsyncMock()
    request.node.get_closest_marker = lambda name: None
    fixture = client.__wrapped__(tmp_path, monkeypatch, request)
    await anext(fixture)
    async with httpx.AsyncClient() as transport:
        with pytest.raises(AssertionError, match="Unexpected external HTTP"):
            await transport.get("https://example.com")
    with pytest.raises(AssertionError, match="not have been awaited"):
        await fixture.aclose()


@pytest.mark.parametrize(("class_name", "method"), [
    ("TestDiscoveryTools", "test_get_module_doc_galaxy_fallback"),
    ("TestFetchDoc", "test_fetch_doc_title_is_clean"),
    ("TestFetchDoc", "test_fetch_doc_content_no_permalink_artifacts"),
    ("TestRoleTools", "test_get_role_doc_galaxy_fallback"),
])
async def test_live_success_assertions_reject_error_payloads(class_name, method):
    from tests.integration import test_mcp_e2e

    client = AsyncMock()
    client.call_tool.return_value = {"error": "upstream unavailable"}
    test = getattr(getattr(test_mcp_e2e, class_name)(), method)
    with pytest.raises(AssertionError):
        await test(client)
