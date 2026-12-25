#!/usr/bin/env python3
"""Read-only verifier for configured ATS company boards.

Usage:
    python scripts/verify_ats_boards.py
    python scripts/verify_ats_boards.py --boards greenhouse:databricks,lever:paytm

Loads boards from --boards, ATS_BOARDS / ATS_BOARDS_FILE (same rules as
ats_board_feed.load_boards), fetches each board, and prints total, India-matched,
and sample titles. Exit code 1 if any board fails to fetch or has 0 matches.
Never writes .env or any state file.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ats_board_feed import fetch_board, load_boards, matches_filters  # noqa: E402


def parse_boards_arg(raw: str) -> list[dict]:
    """Parse ``type:slug`` entries; supports both comma lists and ATS_BOARDS pipe syntax."""
    boards = []
    for part in (raw or "").split(","):
        item = part.strip()
        if not item:
            continue
        typ, _, slugs_raw = item.partition(":")
        typ = typ.strip().lower()
        if typ not in ("greenhouse", "lever", "ashby") or not slugs_raw.strip():
            raise ValueError(f"Invalid board spec: {item!r} (expected type:slug)")
        for slug in (s.strip() for s in slugs_raw.split("|")):
            if not slug:
                continue
            boards.append({"type": typ, "slug": slug, "name": slug})
    return boards


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify ATS board reachability and filter matches.")
    parser.add_argument("--boards", help="Comma-separated type:slug list (overrides env/file)")
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args()

    if args.boards:
        try:
            boards = parse_boards_arg(args.boards)
        except ValueError as exc:
            print(f"[ATS Verify] {exc}", file=sys.stderr)
            return 2
    else:
        boards = load_boards()
    if not boards:
        print("[ATS Verify] No boards configured (ATS_BOARDS / ATS_BOARDS_FILE / --boards).")
        return 2

    failures = []
    for b in boards:
        label = f"{b['type']}:{b['slug']}"
        try:
            try:
                jobs = fetch_board(b, timeout=args.timeout)
            except Exception:
                jobs = fetch_board(b, timeout=args.timeout)  # one retry for transient timeouts
            matched = [j for j in jobs if matches_filters(j)]
            if not jobs:
                failures.append(f"{label}: empty board")
                print(f"FAIL {label:28s} total=0 matched=0 (empty board)")
                continue
            if not matched:
                failures.append(f"{label}: 0 matches")
            samples = " | ".join(f"{j['title']} ({j['location']})" for j in matched[:3])
            print(f"{'OK  ' if matched else 'WARN'} {label:28s} total={len(jobs):4d} matched={len(matched):3d}"
                  + (f"  samples: {samples}" if samples else ""))
        except Exception as exc:
            failures.append(f"{label}: {exc}")
            print(f"FAIL {label:28s} error: {str(exc)[:120]}")

    print(f"\n[ATS Verify] boards={len(boards)} failures={len(failures)}")
    for f in failures:
        print(f"  - {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
