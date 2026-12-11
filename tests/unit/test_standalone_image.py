"""The prebuilt standalone Docker image is the one docker-compose.yml pulls (#573).

``.github/workflows/publish-image.yml`` (job ``standalone``) builds the root
``Dockerfile`` for amd64 and arm64 as one image,
``ghcr.io/david2069/franklinwh-modbus-bridge:<version>``, before the release PR merges.
``docker-compose.yml`` names it pinned to the version, so a user's
``docker compose pull`` gets exactly that release and nothing is compiled on their
machine. A compose file naming another version, or ``latest``, is an install that pulls
the wrong code (or nothing).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "publish-image.yml"
IMAGE = "ghcr.io/david2069/franklinwh-modbus-bridge"


def _version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def _job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["standalone"]


def _build() -> dict:
    action = "docker/build-push-action"
    steps = [s for s in _job()["steps"] if str(s.get("uses", "")).startswith(action)]
    assert len(steps) == 1
    return steps[0]["with"]


def test_compose_pulls_the_release_image_pinned_to_the_version():
    app = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["app"]
    assert app["image"] == f"{IMAGE}:{_version()}"
    assert "build" not in app, "the shipped compose file pulls; building is the overlay's job"


def test_build_from_source_overlay():
    app = yaml.safe_load((ROOT / "docker-compose.build.yml").read_text())["services"]["app"]
    assert app == {"build": "."}


def test_builds_the_root_dockerfile_for_both_arches_as_one_image():
    build = _build()
    assert build["context"] == "."
    assert build["file"] == "Dockerfile"
    assert build["platforms"] == "linux/amd64,linux/arm64"
    assert build["tags"] == "${{ steps.meta.outputs.image }}:${{ steps.meta.outputs.version }}"
    assert "latest" not in build["tags"]
    assert f'image="{IMAGE}"' in WORKFLOW.read_text()


def test_checks_versions_and_never_overwrites():
    text = yaml.safe_dump(_job())
    assert "pyproject" in text and "addon/config.yaml" in text and "docker-compose.yml" in text
    assert "docker manifest inspect" in text and "already exists" in text


def test_root_and_addon_images_install_the_same_library():
    """The root Dockerfile sat on franklinwh-modbus v0.16.0 while the add-on and
    pyproject had moved to 0.17; now it is a published image, they must agree."""

    def ref(path: Path) -> str:
        m = re.search(r"^ARG FWM_REF=(\S+)$", path.read_text(), flags=re.M)
        assert m, f"{path} has no ARG FWM_REF"
        return m[1]

    assert ref(ROOT / "Dockerfile") == ref(ROOT / "addon" / "Dockerfile")
