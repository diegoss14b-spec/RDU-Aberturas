"""Contratos offline do fluxo de captura, incluindo indisponibilidade da reserva."""
from pathlib import Path
import os
import subprocess
import textwrap

import pytest


WORKFLOW = (Path(__file__).parent / ".github/workflows/valor.yml").read_text()
STEPS = WORKFLOW.split("  atualizar:\n", 1)[1].split("\n      - ")


def step(key):
    return next(s for s in STEPS if "\n        id: " + key + "\n" in s)


def test_browser_is_optional_but_tests_are_required():
    browser = step("browser")
    assert "continue-on-error: true" in browser and "timeout-minutes:" in browser
    assert "continue-on-error: true" in next(s for s in STEPS if "actions/cache@" in s)
    assert "steps.browser.outcome == 'failure'" in WORKFLOW
    assert "continue-on-error: true" not in next(s for s in STEPS if "python -m pytest" in s)
    capture = step("capture")
    assert "steps.browser" not in capture and "if:" not in capture
    assert "python run_capture.py" in capture
    assert WORKFLOW.index("python -m pytest") < WORKFLOW.index("id: browser") < WORKFLOW.index("id: capture")


@pytest.mark.parametrize("key", ["history", "ops", "persist"])
def test_no_snapshot_when_capture_was_skipped(key):
    condition = step(key).split("        if: ", 1)[1].splitlines()[0]
    assert "!cancelled()" in condition
    assert "steps.capture.outcome == 'success' || steps.capture.outcome == 'failure'" in condition


@pytest.mark.parametrize("mode,capture", [
    ("full", "skipped"), ("close", "skipped"), ("full", "cancelled"), ("close", "failure")
])
def test_verdict_identifies_capture_problem(mode, capture):
    verdict = next(s for s in STEPS if s.startswith("name: Veredito"))
    shell = textwrap.dedent(verdict.split("        run: |\n", 1)[1])
    env = dict(os.environ, MODE=mode, MESA_ODDS_ONLY="1", CAPTURE_OUTCOME=capture,
               PERSIST_OUTCOME="success", HISTORY_OUTCOME="success", OPS_OUTCOME="success")
    result = subprocess.run(["bash", "-c", shell], capture_output=True, text=True, env=env)
    assert result.returncode == 1
    assert "::error::Captura" in result.stdout
    assert "Montagem do board" not in result.stdout


def test_partial_capture_is_visible_before_board(tmp_path):
    notice = next(s for s in STEPS if "steps.capture.outcome == 'failure'" in s and "GITHUB_STEP_SUMMARY" in s)
    assert "if: steps.capture.outcome == 'failure'" in notice
    assert STEPS.index(step("capture")) < STEPS.index(notice) < STEPS.index(step("board"))
    shell = textwrap.dedent(notice.split("        run: |\n", 1)[1])
    summary = tmp_path / "summary"
    result = subprocess.run(["bash", "-c", shell], capture_output=True, text=True,
                            env=dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)), check=True)
    assert "::warning::" in result.stdout
    assert "abaixo do mínimo" in summary.read_text()
