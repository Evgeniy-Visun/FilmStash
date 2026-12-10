"""
FilmStash Bot - TMDB API client.

All HTTP calls to The Movie Database live here. Every function is synchronous
and must be invoked from a worker thread (``asyncio.to_thread``) so the bot's
event loop stays responsive.

The public surface is deliberately small and shaped around the two questions
the bot actually asks:

* :func:`resolve_movie_matches` - "which films could this title mean?"
  Returns a ranked, narrowed candidate list, so a handler can either save the
  single obvious answer or ask the user to choose between, say, Dune (1984)
  and Dune (2021).
* :func:`fetch_movie_by_id` - "give me the authoritative record for this TMDB
  id", used once the choice is unambiguous.

Failures are raised as typed exceptions rather than leaking ``requests``
internals to the caller.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any

import requests

from config import (
    TMDB_API_KEY,
    TMDB_IMAGE_BASE,
    TMDB_MOVIE_URL,
    TMDB_SEARCH_URL,
    TMDB_TIMEOUT,
)

logger = logging.getLogger("filmstash.tmdb")

# ---------------------------------------------------------------------------
# Ranking tuning
# ---------------------------------------------------------------------------
# How many candidates are ever offered. Telegram keyboards stay readable well
# below this, and five is enough to cover remakes plus same-name films.
MAX_CANDIDATES = 5

# Scoring weights used by :func:`_score_candidate`. The gaps are wide on
# purpose: an exact title must always outrank a popular loose match.
_EXACT_TITLE_BONUS = 1000.0
_YEAR_MATCH_BONUS = 200.0
_POPULARITY_WEIGHT = 0.5
_VOTE_WEIGHT = 5.0
_MAX_POPULARITY = 100.0

# A candidate without an exact title match is only saved automatically when it
# clearly dominates the runner-up. Otherwise the user is asked to choose, so a
# typo can never silently save the wrong film.
_DOMINANCE_FACTOR = 3.0


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class MovieNotFoundError(Exception):
    """Raised when TMDB returns no usable match for a title."""


class ExternalServiceError(Exception):
    """Raised when TMDB fails for an infrastructure reason."""


# ---------------------------------------------------------------------------
# Low-level transport
# ---------------------------------------------------------------------------
def _tmdb_get(url: str, params: dict[str, Any]) -> dict[str, Any]:
    """
    Perform a single authenticated GET against TMDB and return parsed JSON.

    Raises
    ------
    ExternalServiceError
        On timeout, connection failure, non-2xx status or malformed JSON.
    """
    if not TMDB_API_KEY:
        raise ExternalServiceError("TMDB_API_KEY is not configured.")

    # TMDB v3 accepts the key either as a query param or a Bearer token.
    # The query-param form is the simplest and works with every key type.
    query = {**params, "api_key": TMDB_API_KEY, "language": "en-US"}

    try:
        response = requests.get(url, params=query, timeout=TMDB_TIMEOUT)
    except requests.Timeout as exc:
        raise ExternalServiceError("TMDB request timed out.") from exc
    except requests.RequestException as exc:
        raise ExternalServiceError("Could not reach TMDB.") from exc

    if response.status_code == 404:
        # Only /movie/{id} can hit this: the id does not exist (or was merged).
        # Surfacing it as MovieNotFoundError keeps "unknown id" separate from
        # "TMDB is broken".
        raise MovieNotFoundError("TMDB has no movie with that id.")
    if response.status_code == 401:
        raise ExternalServiceError("TMDB rejected the API key (401).")
    if response.status_code == 429:
        raise ExternalServiceError("TMDB rate limit hit (429). Try again shortly.")
    if not response.ok:
        raise ExternalServiceError(f"TMDB returned HTTP {response.status_code}.")

    try:
        payload: dict[str, Any] = response.json()
    except ValueError as exc:
        raise ExternalServiceError("TMDB returned a malformed response.") from exc
    return payload


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------
def _normalise_title(title: str | None) -> str:
    """
    Reduce a title to lowercase alphanumeric words for comparison.

    Punctuation and spacing differences must not stop "Spider-Man: No Way Home"
    from matching "spider man no way home". Digits are kept because they are
    part of real titles ("Blade Runner 2049").
    """
    return " ".join(re.findall(r"[0-9a-z]+", (title or "").lower()))


def _release_year(release_date: str | None) -> int | None:
    """Extract the four-digit year from a TMDB ``YYYY-MM-DD`` release date."""
    if release_date and len(release_date) >= 4 and release_date[:4].isdigit():
        return int(release_date[:4])
    return None


def _normalise_movie(hit: dict[str, Any], fallback_title: str = "") -> dict[str, Any]:
    """Map a raw TMDB movie payload onto the bot's own field names."""
    title = hit.get("title") or hit.get("original_title") or fallback_title
    poster_path = hit.get("poster_path")
    vote_average = hit.get("vote_average")

    return {
        "tmdb_id": hit.get("id"),
        "title": title,
        "release_year": _release_year(hit.get("release_date")),
        # TMDB's vote_average is 0-10 with one decimal; 0.0 usually means
        # "not enough votes yet", so we normalise that to None.
        "imdb_rating": round(float(vote_average), 1) if vote_average else None,
        "poster_url": f"{TMDB_IMAGE_BASE}{poster_path}" if poster_path else None,
        "plot": (hit.get("overview") or "").strip() or None,
    }


def _score_candidate(candidate: dict[str, Any], year: int | None) -> float:
    """
    Rank one search hit.

    The weights encode the product rules: an exact title beats everything, a
    matching release year is a strong hint, and popularity/vote count only
    separate films that are otherwise equally good.
    """
    score = 0.0
    if candidate["exact_title"]:
        score += _EXACT_TITLE_BONUS
    if year is not None and candidate["release_year"] == year:
        score += _YEAR_MATCH_BONUS
    popularity = float(candidate["popularity"])
    vote_count = int(candidate["vote_count"])
    score += min(popularity, _MAX_POPULARITY) * _POPULARITY_WEIGHT
    score += math.log10(vote_count + 1) * _VOTE_WEIGHT
    return score


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def search_movie_candidates(
    title: str, year: int | None = None, limit: int = MAX_CANDIDATES
) -> list[dict[str, Any]]:
    """
    Search TMDB and return up to ``limit`` candidates, best match first.

    Each candidate is a normalised movie dict (see :func:`_normalise_movie`)
    plus the ranking helpers ``popularity``, ``vote_count``, ``match_key``,
    ``exact_title`` and ``score``. Those extra keys are what let the handlers
    label the picker "Dune (1984)" vs "Dune (2021)" without another API call.

    Raises
    ------
    ExternalServiceError
        On any transport/API failure.
    """
    params: dict[str, Any] = {"query": title, "include_adult": "false"}
    if year is not None:
        # TMDB filters on the *primary* release year. It is only applied when
        # the user asked for a year, because the primary release date is
        # regional and can otherwise hide the film they mean.
        params["year"] = str(year)

    payload = _tmdb_get(TMDB_SEARCH_URL, params)
    query_key = _normalise_title(title)

    candidates: list[dict[str, Any]] = []
    for hit in payload.get("results") or []:
        if not hit.get("id"):
            continue
        candidate = _normalise_movie(hit)
        candidate["popularity"] = float(hit.get("popularity") or 0.0)
        candidate["vote_count"] = int(hit.get("vote_count") or 0)
        candidate["match_key"] = _normalise_title(candidate["title"])
        candidate["exact_title"] = bool(query_key) and (
            candidate["match_key"] == query_key
        )
        candidate["score"] = _score_candidate(candidate, year)
        candidates.append(candidate)

    candidates.sort(key=lambda item: item["score"], reverse=True)
    return candidates[:limit]


def resolve_movie_matches(
    title: str, year: int | None = None
) -> list[dict[str, Any]]:
    """
    Return the candidates the user should be asked about.

    Exact title matches win: when TMDB answers "The Matrix" with *The Matrix*,
    *The Matrix Reloaded* and *The Matrix Resurrections*, only the first one is
    offered. When nothing matches the title exactly the full ranked list is
    returned, so a typo produces a picker instead of a silent guess.

    An empty result means TMDB found nothing at all.
    """
    candidates = search_movie_candidates(title, year)
    exact = [candidate for candidate in candidates if candidate["exact_title"]]
    return exact or candidates


def is_unambiguous(matches: list[dict[str, Any]]) -> bool:
    """
    True when ``matches[0]`` can be saved without asking the user.

    Several films sharing one exact title (a remake, a reboot, a re-release)
    always require a choice - that is the whole point of the picker. A lone
    result, or one that clearly dominates the runner-up, is saved straight away.
    """
    if not matches:
        return False
    if len(matches) == 1:
        return True
    if matches[0]["exact_title"]:
        return False
    top_score = float(matches[0]["score"])
    runner_up = max(float(matches[1]["score"]), 1.0)
    return top_score >= _DOMINANCE_FACTOR * runner_up


def fetch_movie_by_id(tmdb_id: int) -> dict[str, Any]:
    """
    Fetch the authoritative detail record for one TMDB movie id.

    Returns
    -------
    dict with keys: title, imdb_rating, poster_url, plot, tmdb_id, release_year

    Raises
    ------
    MovieNotFoundError
        When TMDB has no movie with that id.
    ExternalServiceError
        On any transport/API failure.
    """
    detail = _tmdb_get(TMDB_MOVIE_URL.format(movie_id=tmdb_id), {})
    movie = _normalise_movie(detail)
    if movie["tmdb_id"] is None:
        movie["tmdb_id"] = tmdb_id
    return movie

