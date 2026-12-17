"""The docs site's per-release changelog pages (tools/mkdocs_changelog_hook.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("hook", ROOT / "tools" / "mkdocs_changelog_hook.py")
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)

SAMPLE = """# Changelog

## [Unreleased]

### Fixed
- **Not released yet.**

## [0.2.11] — 2026-12-18

A short summary of the release.

### Added
- **A new page (#12).** Text with `code #99` and a [doc](docs/x.md).

  Checked:
  - one;
  - two.
### Fixed
- **A fix**: detail.
- plain entry, no lead-in.

## [0.2.9] - 2026-10-08

### Security
- **Hardened.**
"""


def test_releases_parse_both_dash_styles_newest_first_and_skip_unreleased():
    rels = hook.releases(SAMPLE)
    assert [(v, d) for v, d, _ in rels] == [("0.2.11", "2026-12-18"), ("0.2.9", "2026-10-08")]
    assert "Not released yet" not in "".join(b for _, _, b in rels)


def test_summary_counts_and_headlines():
    _, _, body = hook.releases(SAMPLE)[0]
    intro, counts, heads = hook.summarise(body)
    assert intro == "A short summary of the release."
    assert counts == {"Added": 1, "Fixed": 2}
    assert heads == [("Added", "A new page"), ("Fixed", "A fix")]
    assert hook.count_line(counts) == "Added 1 · Fixed 2"


def test_page_has_pills_summary_once_and_site_ready_markdown():
    v, d, body = hook.releases(SAMPLE)[0]
    page = hook.version_page(v, d, body)
    assert page.startswith("# 0.2.11 — 2026-12-18\n\nA short summary of the release.\n")
    assert page.count("A short summary") == 1
    assert '<span class="fwh-pill fwh-pill--added">Added</span> A new page' in page
    # issue refs link, but not inside code; repo paths go to GitHub
    assert "[#12](https://github.com/david2069/franklinwh-modbus-bridge/issues/12)" in page
    assert "`code #99`" in page
    assert "(https://github.com/david2069/franklinwh-modbus-bridge/blob/main/docs/x.md)" in page
    # nested list indented for Python-Markdown, with a blank line before it
    assert "    Checked:\n\n    - one;" in page
    # a heading straight after a list gets a blank line
    assert "    - two.\n\n### Fixed" in page
    assert "/releases/tag/v0.2.11" in page


def test_index_lists_every_release():
    index = hook.index_page(hook.releases(SAMPLE))
    assert "| [0.2.11](0.2.11.md) | 2026-12-18 | Added 1 · Fixed 2 |" in index
    assert "| [0.2.9](0.2.9.md) | 2026-10-08 | Security 1 |" in index


def test_the_real_changelog_gives_a_page_per_release():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    rels = hook.releases(text)
    headings = [
        line for line in text.splitlines() if line.startswith("## [") and "Unreleased" not in line
    ]
    assert len(rels) == len(headings)
    for v, d, body in rels:
        assert hook.version_page(v, d, body).startswith(f"# {v} — {d}\n")
