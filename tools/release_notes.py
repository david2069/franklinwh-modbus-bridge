"""Print the release notes for one version: its section of CHANGELOG.md.

Used by publish-pypi.yml to fill the GitHub Release page for a v* tag, as the Direct
Connect bridge's release.yml does. Exits non-zero if CHANGELOG.md has no section for the
version, so a release is never published with empty notes.

    python3 tools/release_notes.py 0.2.78 > notes.md
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"


def release_notes(text: str, version: str) -> str:
    """The body of the ``## [version]`` section, without its heading."""
    heading = re.compile(rf"^## \[{re.escape(version)}\](?:\s|$)")
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if heading.match(line):
            body = []
            for nxt in lines[i + 1 :]:
                if nxt.startswith("## "):
                    break
                body.append(nxt)
            notes = "\n".join(body).strip()
            if notes:
                return notes + "\n"
            break
    raise LookupError(f"CHANGELOG.md has no notes for {version}")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: release_notes.py X.Y.Z", file=sys.stderr)
        return 2
    try:
        sys.stdout.write(release_notes(CHANGELOG.read_text(encoding="utf-8"), argv[1]))
    except LookupError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
