"""The PyPI workflow builds on every PR and, on a tag, publishes, creates the GitHub Release
and installs the published package, as the Direct Connect bridge's release.yml does."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "publish-pypi.yml"

_spec = importlib.util.spec_from_file_location("release_notes", ROOT / "tools" / "release_notes.py")
release_notes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_notes)

CHANGELOG = """# Changelog

## [Unreleased]

## [1.2.3] — 2026-01-02

### Fixed
- A fix.

## [1.2.2] — 2026-01-01

### Added
- A feature.
"""


def _workflow() -> dict:
    wf = yaml.safe_load(WORKFLOW.read_text())
    wf["on"] = wf.pop(True, wf.get("on"))  # YAML 1.1 reads the key `on` as True
    return wf


def test_notes_are_the_version_section():
    assert release_notes.release_notes(CHANGELOG, "1.2.3") == "### Fixed\n- A fix.\n"
    assert release_notes.release_notes(CHANGELOG, "1.2.2") == "### Added\n- A feature.\n"


def test_missing_or_empty_section_is_an_error():
    with pytest.raises(LookupError):
        release_notes.release_notes(CHANGELOG, "9.9.9")
    with pytest.raises(LookupError):
        release_notes.release_notes(CHANGELOG, "Unreleased")
    with pytest.raises(LookupError):
        release_notes.release_notes(CHANGELOG, "1.2")  # no prefix match on 1.2.3


def test_released_versions_have_notes():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert release_notes.release_notes(text, "0.2.77").strip()


def test_prs_build_and_tags_publish():
    wf = _workflow()
    assert "pull_request" in wf["on"]
    assert wf["on"]["push"]["tags"] == ["v*"]
    jobs = wf["jobs"]
    assert jobs["publish"]["needs"] == "build"
    assert "pull_request" not in jobs["publish"]["if"]
    # Trusted publishing: OIDC, no stored token.
    assert jobs["publish"]["permissions"] == {"id-token": "write"}


def test_tag_creates_github_release_and_installs_from_pypi():
    jobs = _workflow()["jobs"]
    release = jobs["github-release"]
    assert "publish" in release["needs"]
    assert release["permissions"] == {"contents": "write"}
    run = "\n".join(s.get("run", "") for s in release["steps"])
    assert "tools/release_notes.py" in run and "gh release create" in run

    installed = jobs["pypi-installed"]
    assert "publish" in installed["needs"]
    run = "\n".join(s.get("run", "") for s in installed["steps"])
    assert "franklinwh-modbus-bridge==$VERSION" in run
    assert "tools/install_smoke.py" in run
