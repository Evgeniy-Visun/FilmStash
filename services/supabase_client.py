"""
FilmStash Bot - Supabase data access layer.

Every read and write against the ``movies`` table goes through this module.
Handlers never build queries themselves, which keeps the multi-user isolation
boundary (``.eq("user_id", user_id)``) in exactly one place.

`tmdb_id` is the movie's real identity: it is what separates Dune (1984) from
Dune (2021), two films that share a title. Title lookups are therefore only a
*filter* used to find what the user might mean; every write after the user has
chosen targets that movie's ``tmdb_id``.

All functions are synchronous and must be invoked from a worker thread
(``asyncio.to_thread``).
"""

from __future__ import annotations

import logging
from typing import Any

from supabase import Client, create_client

from config import LIST_LIMIT, SUPABASE_KEY, SUPABASE_URL
from services.tmdb_client import ExternalServiceError

logger = logging.getLogger("filmstash.supabase")

# Columns every read returns, so a caller can render a card (or a /list line)
# without a second query. Keep in sync with schema.sql.
MOVIE_FIELDS = (
    "tmdb_id, title, release_year, personal_rating, imdb_rating, "
    "plot, poster_url, created_at"
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class DuplicateMovieError(ExternalServiceError):
    """Raised when this user already logged this exact movie (``tmdb_id``)."""


class SchemaOutdatedError(ExternalServiceError):
    """Raised when the ``movies`` table lacks a column this version needs."""


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
# The Supabase client is created once at import time and reused. It is
# thread-safe for our usage pattern (one request per call, no shared cursors).
supabase: Client | None = None
if SUPABASE_URL and SUPABASE_KEY:
    try:
        supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
    except Exception:  # pragma: no cover - only hit on bad credentials
        logger.exception("Failed to initialise the Supabase client.")
else:
    logger.warning(
        "SUPABASE_URL / SUPABASE_KEY are not set - database features are disabled."
    )


def _require_supabase() -> Client:
    """Return the Supabase client or raise if it was never configured."""
    if supabase is None:
        raise ExternalServiceError(
            "Database is not configured. Set SUPABASE_URL and SUPABASE_KEY."
        )
    return supabase


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _escape_like(value: str) -> str:
    """
    Neutralise LIKE wildcards in user input.

    ``ilike`` is a *pattern* match, so passing a raw title would let ``/remove %``
    delete a whole library and ``/search _`` match almost anything. Backslash is
    PostgreSQL's default LIKE escape character, so escaping it plus ``%`` and
    ``_`` makes the input literal again.
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _translate_write_error(exc: Exception) -> ExternalServiceError:
    """
    Turn a raw postgrest error into the exception the caller should raise.

    Kept as a factory (rather than raising directly) so callers can chain with
    ``raise _translate_write_error(exc) from exc`` and keep the original
    traceback in the log.
    """
    message = str(exc)
    lowered = message.lower()

    if "row-level security" in lowered or "42501" in message:
        return ExternalServiceError(
            "The database rejected the write because of Row Level Security. "
            "This usually means SUPABASE_KEY holds the 'anon' key. Use the "
            "'service_role' key instead (Supabase Dashboard -> Project "
            "Settings -> API)."
        )

    if "23505" in message or "duplicate key" in lowered:
        return DuplicateMovieError(
            "This movie is already in the user's stash (unique user_id + tmdb_id)."
        )

    if "pgrst204" in lowered or ("column" in lowered and "schema cache" in lowered):
        return SchemaOutdatedError(
            "The 'movies' table is missing a column this bot needs. "
            "Run the current schema.sql in the Supabase SQL Editor."
        )

    if "pgrst205" in lowered or ("table" in lowered and "schema cache" in lowered):
        return ExternalServiceError(
            "The 'movies' table was not found. Run schema.sql in the "
            "Supabase SQL Editor first."
        )

    return ExternalServiceError("Could not save the movie to the database.")


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def db_insert_movie(row: dict[str, Any]) -> dict[str, Any]:
    """Insert one movie row and return the stored record."""
    client = _require_supabase()
    try:
        response = client.table("movies").insert(row).execute()
    except Exception as exc:  # supabase-py raises various transport errors
        logger.exception("Supabase insert failed.")
        raise _translate_write_error(exc) from exc

    if not response.data:
        raise ExternalServiceError("The database did not confirm the insert.")
    inserted: dict[str, Any] = response.data[0]
    return inserted


def db_list_movies(user_id: int, limit: int = LIST_LIMIT) -> list[dict[str, Any]]:
    """Return this user's most recently added movies, newest first."""
    client = _require_supabase()
    try:
        response = (
            client.table("movies")
            .select(MOVIE_FIELDS)
            .eq("user_id", user_id)          # <-- multi-user isolation
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
    except Exception as exc:
        logger.exception("Supabase select (list) failed.")
        raise ExternalServiceError("Could not read your library right now.") from exc

    return response.data or []


def db_find_movies(user_id: int, title: str) -> list[dict[str, Any]]:
    """
    Return every entry of this user whose title matches (case insensitive,
    exact; LIKE wildcards in ``title`` are neutralised), newest first.

    A result containing more than one distinct ``tmdb_id`` means the user
    logged several *different* films that share a name, and the caller has to
    let them choose. Rows with ``tmdb_id IS NULL`` are entries logged before
    movie ids were stored and cannot be disambiguated - the caller treats them
    as one legacy group.
    """
    client = _require_supabase()
    try:
        response = (
            client.table("movies")
            .select(MOVIE_FIELDS)
            .eq("user_id", user_id)                 # <-- multi-user isolation
            .ilike("title", _escape_like(title))    # case-insensitive exact match
            .order("created_at", desc=True)
            .execute()
        )
    except Exception as exc:
        logger.exception("Supabase select (search) failed.")
        raise ExternalServiceError("Could not search your library right now.") from exc

    return response.data or []


def db_delete_movies_by_tmdb_id(user_id: int, tmdb_id: int) -> list[dict[str, Any]]:
    """
    Delete every entry for this user and this movie id, returning the rows.

    Deleting all rows - not just one - is deliberate: the table is a history
    log, so a user may have logged the same film more than once. ``/remove``
    means "take this movie out of my stash", which is the whole set.

    ``tmdb_id`` is what makes this safe when two films share a title: only the
    film the user picked is touched.

    The ``.eq("user_id", user_id)`` filter is the multi-user isolation boundary -
    without it this call would delete other users' rows. It is never optional.
    """
    client = _require_supabase()
    try:
        response = (
            client.table("movies")
            .delete()
            .eq("user_id", user_id)          # <-- multi-user isolation
            .eq("tmdb_id", tmdb_id)          # <-- this exact film
            .execute()
        )
    except Exception as exc:
        logger.exception("Supabase delete failed.")
        raise ExternalServiceError("Could not update your library right now.") from exc

    return response.data or []


def db_delete_untracked_movies_by_title(
    user_id: int, title: str
) -> list[dict[str, Any]]:
    """
    Delete this user's pre-``tmdb_id`` entries for a title.

    Only rows with ``tmdb_id IS NULL`` are removed, so entries that were
    already migrated to a real TMDB id are never touched by a legacy delete.

    Returns an empty list when nothing matched, so the caller can tell the
    difference between "removed" and "already gone".
    """
    client = _require_supabase()
    try:
        response = (
            client.table("movies")
            .delete()
            .eq("user_id", user_id)                 # <-- multi-user isolation
            .is_("tmdb_id", "null")                 # <-- legacy rows only
            .ilike("title", _escape_like(title))    # case-insensitive exact match
            .execute()
        )
    except Exception as exc:
        logger.exception("Supabase delete (legacy) failed.")
        raise ExternalServiceError("Could not update your library right now.") from exc

    return response.data or []


# ---------------------------------------------------------------------------
# Migration helpers (used by services.backfill_tmdb_ids, not by handlers)
# ---------------------------------------------------------------------------
def db_list_untracked_movies(limit: int = 1000) -> list[dict[str, Any]]:
    """
    Return rows that predate ``tmdb_id``, across *all* users, oldest first.

    This is the only read here that is not scoped to a single user, and it
    exists solely for the offline migration in :mod:`services.backfill_tmdb_ids`.
    That script is run by the bot's operator, never by a Telegram update, so the
    multi-user isolation boundary is not crossed at runtime.
    """
    client = _require_supabase()
    try:
        response = (
            client.table("movies")
            .select("id, user_id, title")
            .is_("tmdb_id", "null")
            .order("created_at")
            .limit(limit)
            .execute()
        )
    except Exception as exc:
        logger.exception("Supabase select (untracked) failed.")
        raise ExternalServiceError("Could not read untracked rows.") from exc

    return response.data or []


def db_set_movie_identity(
    row_id: str, tmdb_id: int, release_year: int | None
) -> list[dict[str, Any]]:
    """
    Attach a TMDB id (and release year) to one pre-migration row.

    Scoped by primary key *and* ``tmdb_id IS NULL``, so a row that was already
    migrated - or one written normally while the backfill was running - is never
    rewritten. Returns an empty list in that case.

    A 23505 (translated to :class:`DuplicateMovieError`) means this user already
    has the movie under a real id; the caller keeps the legacy row untouched and
    reports the duplicate.
    """
    client = _require_supabase()
    try:
        response = (
            client.table("movies")
            .update({"tmdb_id": tmdb_id, "release_year": release_year})
            .eq("id", row_id)               # <-- one exact row
            .is_("tmdb_id", "null")         # <-- still a legacy row
            .execute()
        )
    except Exception as exc:
        logger.exception("Supabase update (movie identity) failed.")
        raise _translate_write_error(exc) from exc

    return response.data or []
