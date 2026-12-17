"""MkDocs hook: one docs page per release, built from CHANGELOG.md.

CHANGELOG.md stays the single source (``tools/release_notes.py`` fills the GitHub Release
from it). At each docs build this hook adds:

* ``changelog/index.md``: every release, newest first, with its counts per kind;
* ``changelog/X.Y.Z.md``: one release, like the Direct Connect bridge's pages: version and
  date, the release's own summary paragraph if it has one, a line per headline change with
  a kind pill, then the full notes;

and a Changelog tab listing them. Nothing is written to the repo, so the pages can't drift
from the changelog and a release needs no extra step.

The pure functions are tested in ``tests/unit/test_changelog_pages.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_URL = "https://github.com/david2069/franklinwh-modbus-bridge"
CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"

SECTION_RE = re.compile(r"^## \[(\d+\.\d+\.\d+)\]\s*[—–-]\s*(\d{4}-\d{2}-\d{2})\s*$", re.M)
KINDS = ("Breaking", "Added", "Changed", "Fixed", "Removed")
MAX_HEADLINES = 6
MAX_LEAD = 110

_FENCE = re.compile(r"^(\s*)(```|~~~)")
_LINK = re.compile(r"\]\(([^)\s]+)\)")
_ISSUE = re.compile(r"(?<![\w/&#\[])#(\d{1,5})\b")
_CODE_SPAN = re.compile(r"(`+)(.+?)\1")


def _vkey(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def releases(text: str) -> list[tuple[str, str, str]]:
    """``[(version, date, body)]`` for every released section, newest first."""
    found = list(SECTION_RE.finditer(text))
    out = []
    for i, m in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        body = text[m.end() : end]
        # a following non-release "## " heading (none today) ends the section too
        nxt = re.search(r"^## ", body, re.M)
        if nxt:
            body = body[: nxt.start()]
        out.append((m.group(1), m.group(2), body.strip("\n") + "\n"))
    out.sort(key=lambda r: _vkey(r[0]), reverse=True)
    return out


def _outside_code(line: str, fn) -> str:
    """Apply ``fn`` to the parts of a line that are not inline code."""
    parts, pos = [], 0
    for m in _CODE_SPAN.finditer(line):
        parts.append(fn(line[pos : m.start()]))
        parts.append(m.group(0))
        pos = m.end()
    parts.append(fn(line[pos:]))
    return "".join(parts)


def _relink(url_match: re.Match) -> str:
    url = url_match.group(1)
    if re.match(r"[a-z][a-z0-9+.-]*:", url, re.I) or url.startswith("#"):
        return url_match.group(0)
    return f"]({REPO_URL}/blob/main/{url.lstrip('./')})"


def _issues(text: str) -> str:
    return _ISSUE.sub(lambda m: f"[#{m.group(1)}]({REPO_URL}/issues/{m.group(1)})", text)


def for_site(body: str) -> str:
    """CHANGELOG.md markdown made right for MkDocs.

    * Nested lists: the changelog indents them 2 spaces (GitHub's rule); Python-Markdown
      needs 4, so leading indentation is doubled (code blocks move with their fence).
    * Repo-relative links become GitHub links (the site builds only part of docs/).
    * ``#123`` becomes a link to the issue or PR.
    """
    out, fence_shift, in_fence = [], 0, False
    para_from_bullet: bool | None = None  # did the current paragraph start with a bullet?
    for line in body.splitlines():
        m = _FENCE.match(line)
        if in_fence:
            if m:
                in_fence = False
            out.append(" " * fence_shift + line if line.strip() else line)
            continue
        indent = len(line) - len(line.lstrip(" "))
        if m:
            in_fence, fence_shift = True, indent
            out.append(" " * indent + line)
            continue
        stripped = line.lstrip(" ")
        is_bullet = bool(re.match(r"[-*+] |\d+\. ", stripped))
        if not stripped:
            para_from_bullet = None
        elif stripped.startswith("#") and out and out[-1].strip():
            out.append("")  # a heading right under a list would be swallowed by it
            para_from_bullet = None
        elif is_bullet and para_from_bullet is False and out and out[-1].strip():
            out.append("")  # GitHub starts a list under a paragraph; Python-Markdown needs a blank
            para_from_bullet = True
        if stripped and para_from_bullet is None:
            para_from_bullet = is_bullet
        line = " " * indent + line
        line = _LINK.sub(_relink, line)
        line = _outside_code(line, _issues)
        out.append(line)
    return "\n".join(out).rstrip("\n") + "\n"


def _kind(heading: str) -> str | None:
    h = heading.strip().lower()
    return next((k for k in KINDS if k.lower() == h), None)


def _lead(bullet: str) -> str:
    text = bullet[2:].strip()
    m = re.match(r"\*\*(.+?)\*\*", text)
    lead = m.group(1) if m else re.split(r"(?<=[.;:!?])\s|\s[—–]\s", text, maxsplit=1)[0]
    lead = re.sub(r"\s*\(#\d+(?:,\s*#\d+)*\)\.?$", "", lead.strip()).rstrip(".:;").strip()
    if len(lead) > MAX_LEAD:
        lead = lead[:MAX_LEAD].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return lead


def summarise(body: str) -> tuple[str, dict[str, int], list[tuple[str, str]]]:
    """The summary paragraph (text before the first ``###``), the count of entries per
    subsection, and the headline changes ``[(kind, lead)]`` (top-level bold lead-ins,
    Breaking, Added, Fixed, Changed, Removed in that order)."""
    intro: list[str] = []
    counts: dict[str, int] = {}
    entries: dict[str, list[str]] = {}
    current: str | None = None
    in_fence = False
    for line in body.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        if in_fence:
            continue
        m = re.match(r"^### (.+?)\s*$", line)
        if m:
            current = m.group(1)
            counts.setdefault(current, 0)
            entries.setdefault(current, [])
            continue
        if current is None:
            intro.append(line)
        elif line.startswith("- "):
            counts[current] += 1
            entries[current].append(line)
    order = ["Breaking", "Added", "Fixed", "Changed", "Removed"]
    heads: list[tuple[str, str]] = []
    for kind in order:
        for name, bullets in entries.items():
            if _kind(name) == kind:
                heads += [(kind, _lead(b)) for b in bullets if b[2:].lstrip().startswith("**")]
    return "\n".join(intro).strip(), counts, heads[:MAX_HEADLINES]


def pill(kind: str) -> str:
    return f'<span class="fwh-pill fwh-pill--{kind.lower()}">{kind}</span>'


def count_line(counts: dict[str, int]) -> str:
    named = [k for k in KINDS if any(_kind(c) == k for c in counts)]
    rest = [c for c in counts if _kind(c) is None]
    out = []
    for k in named:
        n = sum(v for c, v in counts.items() if _kind(c) == k)
        if n:
            out.append(f"{k} {n}")
    out += [f"{c} {counts[c]}" for c in rest if counts[c]]
    return " · ".join(out)


def version_page(version: str, date: str, body: str) -> str:
    intro, _, heads = summarise(body)
    out = [f"# {version} — {date}", ""]
    if intro:
        out += [for_site(intro).rstrip("\n"), ""]
    if heads:
        out += [f"- {pill(k)} {_issues(lead)}" for k, lead in heads] + [""]
    # the intro already shown: the notes start at the first subsection
    start = body.find("\n### ") + 1 if intro and "\n### " in body else 0
    out += [for_site(body[start:]).rstrip("\n"), ""]
    github = f"{REPO_URL}/releases/tag/v{version}"
    out += [f"[All releases](index.md) · [Release on GitHub]({github})", ""]
    return "\n".join(out)


def index_page(rels: list[tuple[str, str, str]]) -> str:
    out = [
        "# Changelog",
        "",
        "Every release, newest first. Each page has the release's headline changes, then its full "
        f"notes. The source is [CHANGELOG.md]({REPO_URL}/blob/main/CHANGELOG.md), where changes "
        "not yet released are listed under *Unreleased*.",
        "",
        "| Release | Date | Changes |",
        "|---|---|---|",
    ]
    for version, date, body in rels:
        out.append(f"| [{version}]({version}.md) | {date} | {count_line(summarise(body)[1])} |")
    return "\n".join(out) + "\n"


# ── MkDocs events ────────────────────────────────────────────


def _rels() -> list[tuple[str, str, str]]:
    return releases(CHANGELOG.read_text(encoding="utf-8"))


def on_config(config, **kwargs):
    entries = [{"All releases": "changelog/index.md"}]
    entries += [{v: f"changelog/{v}.md"} for v, _, _ in _rels()]
    nav = config.get("nav")
    if nav is not None:
        nav[:] = [n for n in nav if not (isinstance(n, dict) and "Changelog" in n)]
        nav.append({"Changelog": entries})
    return config


def on_files(files, config, **kwargs):
    from mkdocs.structure.files import File

    rels = _rels()
    files.append(File.generated(config, "changelog/index.md", content=index_page(rels)))
    for version, date, body in rels:
        page = version_page(version, date, body)
        files.append(File.generated(config, f"changelog/{version}.md", content=page))
    return files
