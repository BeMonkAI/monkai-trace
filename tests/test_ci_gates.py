"""Lock the CI quality gates so they cannot silently become advisory again (#73)."""

import re
from pathlib import Path

CI = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml").read_text()


def _step(command):
    """Text of the single workflow step that runs ``command``."""
    steps = [s for s in re.split(r"\n(?=      - |  \w)", CI) if re.search(command, s)]
    assert len(steps) == 1, f"expected one step running {command!r}, found {len(steps)}"
    return steps[0]


def test_ruff_is_blocking():
    assert "continue-on-error" not in _step(r"run: ruff check monkai_trace")


def test_pip_audit_is_blocking():
    assert "continue-on-error" not in _step(r"run: pip-audit \.")


def test_coverage_floor_does_not_drop():
    step = _step(r"pytest tests/")
    assert "continue-on-error" not in step
    assert int(re.search(r"--cov-fail-under=(\d+)", step).group(1)) >= 57


def test_step_helper_sees_advisory_steps():
    # Guards the helper itself: black is still advisory on purpose.
    assert "continue-on-error: true" in _step(r"run: black --check")
