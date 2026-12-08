"""Lock declared Python support to the versions the CI matrix actually tests (#75)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = (ROOT / "pyproject.toml").read_text()
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text()


def _ci_matrix():
    match = re.search(r"python-version:\s*\[([^\]]+)\]", CI)
    assert match, "CI test matrix not found"
    return sorted(re.findall(r'"(3\.\d+)"', match.group(1)), key=lambda v: int(v.split(".")[1]))


def _classifier_versions():
    return re.findall(r'"Programming Language :: Python :: (3\.\d+)"', PYPROJECT)


def test_requires_python_floor_is_lowest_ci_version():
    floor = re.search(r'requires-python\s*=\s*">=(3\.\d+)"', PYPROJECT).group(1)
    assert floor == _ci_matrix()[0]


def test_every_ci_version_is_declared_as_classifier():
    assert set(_ci_matrix()) <= set(_classifier_versions())


def test_no_classifier_below_the_floor():
    assert not {"3.8", "3.9"} & set(_classifier_versions())


def test_tool_targets_follow_the_floor():
    assert 'target-version = "py310"' in PYPROJECT
    assert 'python_version = "3.10"' in PYPROJECT
