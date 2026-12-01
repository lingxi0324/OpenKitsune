"""okmem CLI query entry point.

Makes the once-hallucinated ``python -m okmem.query`` command real: it reads
the okmem SQLite store read-only and returns recent memories filtered by
type. No writes, no service dependency. Any failure exits non-zero with a
clear message, so callers never confuse a failed query with an empty result.

Usage (run from the repo root)::

    python -m okmem.query --type error --limit 100
    python -m okmem.query --type fact --limit 20 --max-chars 500
    python -m okmem.query --type all --limit 10
    python -m okmem.query --help
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

# Public memory type -> okmem nine-format set (mirrors okmem_provider mappings).
# "experience" additionally covers episodic records; "context" covers working+session.
_FMT_BY_TYPE: dict[str, set[str] | None] = {
    "fact": {"semantic"},
    "preference": {"semantic"},
    "rule": {"semantic"},
    "skill": {"procedural"},
    "error": {"reflective"},
    "experience": {"reflective", "episodic"},
    "context": {"working", "session"},
    "session": {"session"},
    "episodic": {"episodic"},
    "semantic": {"semantic"},
    "procedural": {"procedural"},
    "reflective": {"reflective"},
    "working": {"working"},
    "all": None,  # no format filter
}

_DB_CANDIDATES = (
    r"E:\agents\openkitsune-brain\data\okmem\memory.db",
    r"D:\ai\OpenKitsune-main\data\okmem\memory.db",
    str(Path.home() / "openkitsune-brain" / "data" / "okmem" / "memory.db"),
)


def find_db() -> Path:
    """Locate the okmem SQLite store; honour OPENKITSUNE_OKMEM_HOME first."""
    env = os.environ.get("OPENKITSUNE_OKMEM_HOME")
    if env:
        candidate = Path(env) / "data" / "okmem" / "memory.db"
        if candidate.is_file():
            return candidate
    for candidate in _DB_CANDIDATES:
        if Path(candidate).is_file():
            return Path(candidate)
    raise FileNotFoundError(
        "okmem SQLite store not found. Set OPENKITSUNE_OKMEM_HOME or check: "
        + "; ".join(_DB_CANDIDATES)
    )


def resolve_fmts(type_name: str) -> set[str] | None:
    """Map a public --type value to the okmem formats it covers."""
    key = type_name.strip().lower()
    if key not in _FMT_BY_TYPE:
        raise ValueError(
            "unknown --type {!r}; valid types: {}".format(
                type_name, ", ".join(sorted(_FMT_BY_TYPE))
            )
        )
    return _FMT_BY_TYPE[key]


def query(db: Path, fmts: set[str] | None, limit: int, max_chars: int) -> list[dict]:
    """Read-only query of active memories, newest first."""
    uri = "file:" + str(db).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        sql = (
            "SELECT id, fmt, created_at, source, state, summary, content "
            "FROM memories WHERE state='active'"
        )
        params: list[object] = []
        if fmts is not None:
            placeholders = ",".join("?" for _ in fmts)
            sql += f" AND fmt IN ({placeholders})"
            params.extend(sorted(fmts))
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": r["id"],
                "fmt": r["fmt"],
                "created_at": r["created_at"],
                "source": r["source"],
                "summary": (r["summary"] or "")[:max_chars],
                "content": (r["content"] or "")[:max_chars],
            }
            for r in rows
        ]
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m okmem.query",
        description="Query okmem memory store by type (read-only).",
    )
    parser.add_argument("--type", default="all", help="memory type filter (default: all)")
    parser.add_argument("--limit", type=int, default=100, help="max rows (default: 100)")
    parser.add_argument(
        "--max-chars",
        type=int,
        default=400,
        help="truncate summary/content to N chars (default: 400)",
    )
    args = parser.parse_args(argv)

    try:
        fmts = resolve_fmts(args.type)
        db = find_db()
        rows = query(db, fmts, max(1, args.limit), max(40, args.max_chars))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except (FileNotFoundError, sqlite3.Error, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    json.dump(rows, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
