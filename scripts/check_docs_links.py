#!/usr/bin/env python3
"""Fail when a Markdown link in the live documentation points at a missing file.

Historical/immutable records (ADRs, analysis snapshots, release notes, revamp
logs, deferred-work roadmaps) legitimately reference paths that no longer
exist, so they are excluded. Navigation and guide documents must stay clean.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

# Frozen historical records: citations are intentionally not rewritten.
EXCLUDED_PREFIXES = ("adr/", "analysis/", "release-notes/", "revamp/", "follow-ups/")
# Research snapshots that cite source files removed since they were written.
EXCLUDED_FILES = {"policy_v2_research.md", "aigc-video-studio-test-plan.md"}

PATTERN = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
ALLOWED_EXT = {
    ".md",
    ".html",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".json",
    ".yaml",
    ".yml",
    ".py",
    ".ts",
    ".tsx",
    ".txt",
    ".sh",
    ".ps1",
}
SKIP_SCHEMES = ("http://", "https://", "mailto:", "#", "file:", "mdc:", "@", "url:")


def is_excluded(relative: Path) -> bool:
    if relative.name in EXCLUDED_FILES:
        return True
    posix = relative.as_posix()
    return any(posix.startswith(prefix) for prefix in EXCLUDED_PREFIXES)


def find_broken() -> list[tuple[Path, str]]:
    broken: list[tuple[Path, str]] = []
    for md in sorted(DOCS.rglob("*.md")):
        relative = md.relative_to(DOCS)
        if is_excluded(relative):
            continue
        text = md.read_text(encoding="utf-8", errors="ignore")
        for raw in PATTERN.findall(text):
            target = raw.strip().split()[0] if raw.strip() else ""
            if not target or target.startswith(SKIP_SCHEMES):
                continue
            target = target.split("#", 1)[0]
            if not target:
                continue
            suffix = Path(target).suffix.lower()
            looks_like_path = target.endswith("/") or "/" in target or "\\" in target
            if suffix not in ALLOWED_EXT and not looks_like_path:
                continue
            resolved = (md.parent / unquote(target)).resolve()
            if not resolved.exists():
                broken.append((md.relative_to(ROOT), target))
    return broken


def main() -> int:
    broken = find_broken()
    for source, target in broken:
        print(f"{source} -> {target}")
    print(f"BROKEN={len(broken)}")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
