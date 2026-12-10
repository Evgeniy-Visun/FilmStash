"""
FilmStash Bot - one-off migration for rows saved before ``tmdb_id`` existed.

Older versions of the bot stored only a title, so two films with the same name
(Dune 1984 / Dune 2021) are indistinguishable in those rows. This script looks
each such row up on TMDB and writes the id back, which upgrades it to full
disambiguation.

It is deliberately *not* part of the running bot: run it by hand, once, from a
machine that has ``SUPABASE_URL``, ``SUPABASE_KEY`` and ``TMDB_API_KEY`` set.

Usage
-----
    python -m services.backfill_tmdb_ids                  # dry run (default)
    python -m services.backfill_tmdb_ids --apply          # write the changes
    python -m services.backfill_tmdb_ids --limit 500      # scan fewer rows

Safety
------
* The default is a dry run - nothing is written without ``--apply``.
* A title that matches several films on TMDB is reported and skipped. Guessing
  there would attach the wrong movie, which is the exact bug this migration is
  meant to remove.
* A row is only updated while ``tmdb_id IS NULL``, and a 23505 (the user
  already has that movie under a real id) leaves the legacy row alone.
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Any

from services.supabase_client import (
    DuplicateMovieError,
    ExternalServiceError,
    db_list_untracked_movies,
    db_set_movie_identity,
)
from services.tmdb_client import is_unambiguous, resolve_movie_matches
from utils.formatters import format_movie_label

logger = logging.getLogger("filmstash.backfill")

# How many legacy rows to scan in one run. The table is a personal library, so
# this is comfortably above any realistic backlog; --limit raises it if not.
DEFAULT_LIMIT = 1000

# Exit codes, so the script can be used from a shell script or CI step.
EXIT_OK = 0
EXIT_FAILED = 2


def _make_console_safe() -> None:
    """
    Stop the report from crashing on a non-UTF-8 console.

    Windows terminals default to a legacy code page (cp1252/cp437), where a
    ``UnicodeEncodeError`` is raised for characters outside it - and that
    includes real film titles such as "Amélie" or any Cyrillic entry. Aborting
    halfway through a migration because of a print is unacceptable, so both
    streams are switched to replace unencodable characters with "?" instead of
    raising. Output stays byte-identical on UTF-8 platforms (Linux/Render).
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def _resolve(title: str) -> tuple[dict[str, Any] | None, str]:
    """
    Find the single movie a legacy row refers to.

    Returns ``(movie, "")`` on success and ``(None, reason)`` when TMDB knows no
    such title or knows several. Nothing is ever guessed.
    """
    matches = resolve_movie_matches(title)
    if not matches:
        return None, "not found on TMDB"
    if not is_unambiguous(matches):
        names = ", ".join(format_movie_label(match) for match in matches)
        return None, f"{len(matches)} possible matches ({names})"
    return matches[0], ""


def _migrate_row(row: dict[str, Any], *, apply: bool) -> str:
    """
    Resolve one row and, when ``apply`` is set, write the identity back.

    Returns one of ``"updated"``, ``"skipped"`` or ``"failed"`` so ``main`` can
    report a summary without parsing text.
    """
    row_id = row.get("id")
    title = (row.get("title") or "").strip()
    if not row_id or not title:
        print(f"  - row {row!r}: skipped - no id or no title")
        return "skipped"

    try:
        movie, reason = _resolve(title)
    except ExternalServiceError as exc:
        print(f"  !! {title!r}: TMDB lookup failed ({exc})")
        return "failed"

    if movie is None:
        print(f"  - {title!r}: skipped - {reason}")
        return "skipped"

    tmdb_id = int(movie["tmdb_id"])
    label = f"{format_movie_label(movie)} [tmdb {tmdb_id}]"

    if not apply:
        print(f"  -> {title!r} would become {label}")
        return "updated"

    try:
        changed = db_set_movie_identity(row_id, tmdb_id, movie.get("release_year"))
    except DuplicateMovieError:
        print(f"  = {title!r}: skipped - already in the stash as {label}")
        return "skipped"
    except ExternalServiceError as exc:
        print(f"  !! {title!r}: write failed ({exc})")
        return "failed"

    if not changed:
        print(f"  - {title!r}: skipped - already migrated")
        return "skipped"

    print(f"  ok {title!r} -> {label}")
    return "updated"


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m services.backfill_tmdb_ids``."""
    parser = argparse.ArgumentParser(
        prog="python -m services.backfill_tmdb_ids",
        description=(
            "Fill in tmdb_id / release_year for rows saved before movie ids "
            "were stored. Dry run unless --apply is given."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the changes (without this flag nothing is modified)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"maximum number of legacy rows to scan (default {DEFAULT_LIMIT})",
    )
    args = parser.parse_args(argv)

    # Must run before the first print: a legacy console code page would
    # otherwise abort the run with UnicodeEncodeError.
    _make_console_safe()

    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )

    try:
        rows = db_list_untracked_movies(args.limit)
    except ExternalServiceError as exc:
        logger.error("Could not read the database: %s", exc)
        return EXIT_FAILED

    if not rows:
        print("Nothing to do: every row already has a tmdb_id.")
        return EXIT_OK

    print(f"Found {len(rows)} row(s) without a tmdb_id.")
    if not args.apply:
        print("Dry run - nothing will be written. Re-run with --apply to save.\n")

    counts = {"updated": 0, "skipped": 0, "failed": 0}
    for row in rows:
        counts[_migrate_row(row, apply=args.apply)] += 1

    verb = "updated" if args.apply else "would be updated"
    print(
        f"\nDone: {counts['updated']} {verb}, "
        f"{counts['skipped']} skipped, {counts['failed']} failed."
    )
    return EXIT_FAILED if counts["failed"] else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
