"""Regression coverage for truthful CI selection, reporting, and E2E assertions."""

import re
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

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


def _junit_with(passed: int, skipped: int) -> str:
    cases = "".join('<testcase name="ok"/>' for _ in range(passed))
    cases += "".join('<testcase name="s"><skipped/></testcase>' for _ in range(skipped))
    return f"<testsuites><testsuite>{cases}</testsuite></testsuites>"


def test_advisory_skip_majority_is_not_clean(tmp_path):
    """Most live tests skipping means upstream outage, not a pass (#298 review)."""
    path = tmp_path / "junit.xml"
    path.write_text(_junit_with(passed=13, skipped=22))
    report, unsuccessful = summarize(path, advisory=True, outcome="success")
    assert unsuccessful is True
    assert "Majority of live tests skipped" in report


def test_advisory_minority_skips_still_clean(tmp_path):
    path = tmp_path / "junit.xml"
    path.write_text(_junit_with(passed=40, skipped=7))
    report, unsuccessful = summarize(path, advisory=True, outcome="success")
    assert unsuccessful is False
    assert "**PASSED**" in report


def test_advisory_skip_equality_is_clean(tmp_path):
    """Strict-majority policy: skipped == passed stays clean (2nd review)."""
    path = tmp_path / "junit.xml"
    path.write_text(_junit_with(passed=2, skipped=2))
    report, unsuccessful = summarize(path, advisory=True, outcome="success")
    assert unsuccessful is False
    assert "**PASSED**" in report


def test_deterministic_job_not_subject_to_skip_majority_rule(tmp_path):
    """The rule is advisory-only: deterministic skips are expected."""
    path = tmp_path / "junit.xml"
    path.write_text(_junit_with(passed=2, skipped=3))
    report, unsuccessful = summarize(path, advisory=False, outcome="success")
    assert unsuccessful is False
    assert "**PASSED**" in report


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


@pytest.mark.parametrize("aggregate", [
    'tests="2"', 'failures="1"', 'errors="1"', 'skipped="1"', 'tests="unknown"', 'tests="-1"',
])
def test_inconsistent_aggregate_totals_are_not_clean(tmp_path, aggregate):
    path = tmp_path / "junit.xml"
    path.write_text(
        f'<testsuites {aggregate}><testsuite tests="1" failures="0" errors="0" skipped="0">'
        '<testcase name="ok"/></testsuite></testsuites>'
    )
    report, unsuccessful = summarize(path, outcome="success")
    assert unsuccessful
    assert "JUnit totals consistent: False" in report
    assert "**PASSED**" not in report


@pytest.mark.parametrize("failed_case", [False, True])
def test_nested_junit_compares_containers_to_cases_without_double_counting(tmp_path, failed_case):
    path = tmp_path / "junit.xml"
    failure_count = int(failed_case)
    failure = "<failure/>" if failed_case else ""
    path.write_text(
        f'<testsuites tests="2" failures="{failure_count}">'
        f'<testsuite tests="2" failures="{failure_count}">'
        '<testsuite tests="1"><testcase name="one"/></testsuite>'
        f'<testsuite tests="1" failures="{failure_count}"><testcase name="two">{failure}</testcase></testsuite>'
        '</testsuite></testsuites>'
    )
    report, unsuccessful = summarize(path, outcome="success")
    assert unsuccessful is failed_case
    assert "JUnit totals consistent: True" in report
    assert f"{2 - failure_count} passed, {failure_count} failed/errors" in report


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


@pytest.mark.parametrize(("arguments", "kwargs"), [
    ((["ansible-galaxy", "collection", "install", "ansible.utils"],), {}),
    ((["curl", "https://example.com"],), {}),
    ((["/untrusted/ansible-doc", "--version"],), {}),
    (("ansible-doc --version",), {}),
    (([],), {}),
    ((), {"args": ["ansible-galaxy", "--version"]}),
])
async def test_process_guard_records_swallowed_attempt_without_spawning(
    tmp_path, monkeypatch, arguments, kwargs,
):
    from tests.integration import test_mcp_e2e

    # Exercise executable identity even in dev-only CI without ansible-core.
    trusted = (tmp_path / "trusted" / "ansible-doc").resolve()
    monkeypatch.setattr(test_mcp_e2e, "_ansible_doc_path", lambda: trusted)
    delegate = MagicMock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", delegate)
    request = MagicMock()
    request.node.get_closest_marker.return_value = None
    fixture = test_mcp_e2e.client.__wrapped__(tmp_path, monkeypatch, request)
    await anext(fixture)
    try:
        subprocess.run(*arguments, **kwargs)
    except AssertionError:
        pass  # Simulate an application handler swallowing the guard failure.
    with pytest.raises(AssertionError, match="Unexpected subprocess"):
        await fixture.aclose()
    delegate.assert_not_called()


@pytest.mark.parametrize("kwargs", [{"shell": True}, {"executable": "/different/program"}])
async def test_process_guard_rejects_execution_overrides(tmp_path, monkeypatch, kwargs):
    from tests.integration import test_mcp_e2e

    trusted = (tmp_path / "trusted" / "ansible-doc").resolve()
    monkeypatch.setattr(test_mcp_e2e, "_ansible_doc_path", lambda: trusted)
    delegate = MagicMock()
    monkeypatch.setattr(subprocess, "run", delegate)
    request = MagicMock()
    request.node.get_closest_marker.return_value = None
    fixture = test_mcp_e2e.client.__wrapped__(tmp_path, monkeypatch, request)
    await anext(fixture)
    with pytest.raises(AssertionError, match="Unexpected subprocess"):
        subprocess.run([str(trusted), "--version"], **kwargs)
    with pytest.raises(AssertionError, match="Unexpected subprocess"):
        await fixture.aclose()
    delegate.assert_not_called()


@pytest.mark.parametrize("trusted_available", [False, True])
async def test_process_guard_requires_known_executable(tmp_path, monkeypatch, trusted_available):
    from tests.integration import test_mcp_e2e

    executable = (tmp_path / "trusted" / "ansible-doc").resolve()
    monkeypatch.setattr(test_mcp_e2e, "_ansible_doc_path", lambda: executable if trusted_available else None)
    completed = subprocess.CompletedProcess([str(executable)], 0)
    delegate = MagicMock(return_value=completed)
    monkeypatch.setattr(subprocess, "run", delegate)
    request = MagicMock()
    request.node.get_closest_marker.return_value = None
    fixture = test_mcp_e2e.client.__wrapped__(tmp_path, monkeypatch, request)
    await anext(fixture)
    if trusted_available:
        assert subprocess.run([executable, "--version"]) is completed
        await fixture.aclose()
        delegate.assert_called_once_with([executable, "--version"])
    else:
        with pytest.raises(AssertionError, match="Unexpected subprocess"):
            subprocess.run([executable, "--version"])
        with pytest.raises(AssertionError, match="Unexpected subprocess"):
            await fixture.aclose()
        delegate.assert_not_called()


async def test_teardown_reports_http_and_process_attempts_together(tmp_path, monkeypatch):
    import httpx

    from tests.integration.test_mcp_e2e import client

    delegate = MagicMock()
    monkeypatch.setattr(subprocess, "run", delegate)
    request = MagicMock()
    request.node.get_closest_marker.return_value = None
    fixture = client.__wrapped__(tmp_path, monkeypatch, request)
    await anext(fixture)
    async with httpx.AsyncClient() as transport:
        with pytest.raises(AssertionError):
            await transport.get("https://example.com")
    with pytest.raises(AssertionError):
        subprocess.run(["ansible-galaxy", "--version"])
    with pytest.raises(AssertionError) as error:
        await fixture.aclose()
    assert "HTTP" in str(error.value)
    assert "Unexpected subprocess" in str(error.value)
    delegate.assert_not_called()


async def test_network_fixture_keeps_real_subprocess_path(tmp_path, monkeypatch):
    from tests.integration.test_mcp_e2e import client

    completed = subprocess.CompletedProcess([], 0)
    delegate = MagicMock(return_value=completed)
    monkeypatch.setattr(subprocess, "run", delegate)
    request = MagicMock()
    request.node.get_closest_marker.return_value = object()
    fixture = client.__wrapped__(tmp_path, monkeypatch, request)
    await anext(fixture)
    assert subprocess.run is delegate
    assert subprocess.run(["ansible-galaxy", "--version"]) is completed
    await fixture.aclose()
    delegate.assert_called_once()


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
