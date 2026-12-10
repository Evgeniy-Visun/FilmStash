"""
FilmStash Bot - presentation helpers.

Everything that turns raw data (a TMDB dict, a Supabase row) into a
Telegram-ready string lives here. Handlers call these functions and send the
result; they never build HTML by hand.

All output targets Telegram's **HTML** parse mode, so every piece of
user/API-supplied text is escaped before interpolation.
"""

from __future__ import annotations

import html
from typing import Any

from config import MAX_PLOT_CHARS

# ---------------------------------------------------------------------------
# HTML-safe usage placeholders
# ---------------------------------------------------------------------------
# Telegram's HTML parser accepts only a fixed tag whitelist (<b>, <i>, <code>,
# <a>, ...). A bare "<Title>" is therefore read as an unsupported start tag and
# the send fails with:
#     BadRequest: Can't parse entities: unsupported start tag "title"
# We build the escaped forms once here and interpolate them into every usage
# hint, so the angle brackets render literally inside <code> blocks.
# Built from character codes so the literal angle brackets are unambiguous and
# cannot be silently normalised by an editor or patch tool.
_LT = chr(38) + "lt;"   # renders as "<"
_GT = chr(38) + "gt;"   # renders as ">"

PLACEHOLDER_TITLE = f"{_LT}Title{_GT}"
PLACEHOLDER_RATING = f"{_LT}Rating{_GT}"


# ---------------------------------------------------------------------------
# Primitives
# ---------------------------------------------------------------------------
def escape(text: str | None) -> str:
    """Escape user/API text for Telegram HTML parse mode."""
    return html.escape(text or "", quote=False)


def truncate(text: str | None, limit: int = MAX_PLOT_CHARS) -> str:
    """Trim long plot text on a word boundary and add an ellipsis."""
    if not text:
        return "No plot summary available."
    clean = " ".join(text.split())  # collapse newlines/extra spaces
    if len(clean) <= limit:
        return clean
    return clean[:limit].rsplit(" ", 1)[0] + "..."


def format_rating(value: float | None) -> str:
    """Render a numeric rating or a friendly placeholder."""
    return f"{value:.1f}/10" if value is not None else "N/A"


def format_stars(value: float | None) -> str:
    """
    Render a 0-10 rating as a five-star bar, e.g. ``★★★★☆``.

    Used by the Mini App dashboard and any future text summary. Returns an
    empty string when there is no rating to show.
    """
    if value is None:
        return ""
    filled = max(0, min(5, round(float(value) / 2)))
    return "★" * filled + "☆" * (5 - filled)


# ---------------------------------------------------------------------------
# Disambiguation
# ---------------------------------------------------------------------------
def format_year(year: int | str | None) -> str:
    """
    Render a release year in parentheses, e.g. ``" (1984)"``.

    Returns an empty string when the year is unknown, so callers can append it
    unconditionally to a title.
    """
    return f" ({escape(str(year))})" if year else ""


def format_movie_label(movie: dict[str, Any]) -> str:
    """
    Plain-text title with year, e.g. ``"Dune (1984)"``.

    Telegram renders button text literally (no HTML), so this variant exists
    alongside :func:`format_movie_title` rather than reusing it.
    """
    title = (movie.get("title") or "Unknown").strip()
    year = movie.get("release_year")
    return f"{title} ({year})" if year else title


def format_movie_title(movie: dict[str, Any]) -> str:
    """HTML-bold title with year, e.g. ``"<b>Dune</b> (1984)"``."""
    return f"<b>{escape(movie.get('title'))}</b>{format_year(movie.get('release_year'))}"


def format_candidate_line(index: int, movie: dict[str, Any]) -> str:
    """
    One numbered line of a disambiguation list.

    Both the year and the TMDB rating are shown: the year separates remakes,
    and the rating usually matches whichever film the user has in mind.
    """
    return (
        f"{index}. {format_movie_title(movie)} — "
        f"TMDB {format_rating(movie.get('imdb_rating'))}"
    )


def format_pick_prompt(
    query: str, matches: list[dict[str, Any]], action: str = "add"
) -> str:
    """
    Headline plus numbered candidates for an inline-keyboard picker.

    ``action`` only changes the wording - "add" announces a save, "remove"
    announces a deletion - so both flows share one layout.
    """
    if action == "remove":
        noun = "movie" if len(matches) == 1 else "movies"
        intro = (
            f"🤔 <b>{len(matches)} matching {noun}</b> in your stash for "
            f"“{escape(query)}”.\nWhich one should I remove?"
        )
    else:
        noun = "movie" if len(matches) == 1 else "movies"
        intro = (
            f"🤔 <b>{len(matches)} matching {noun}</b> for "
            f"“{escape(query)}”.\nWhich one did you mean?"
        )

    lines = [intro, ""]
    lines.extend(
        format_candidate_line(index, movie)
        for index, movie in enumerate(matches, start=1)
    )
    return "\n".join(lines)


def format_stash_line(index: int, row: dict[str, Any]) -> str:
    """
    One numbered entry of the stash list.

    Shared by /list and the paginated callback view so both stay identical, and
    by /search when several distinct films share a title.
    """
    created = (row.get("created_at") or "")[:10]  # YYYY-MM-DD
    return (
        f"{index}. {format_movie_title(row)} — "
        f"you: <b>{row.get('personal_rating')}/10</b>, "
        f"TMDB: {format_rating(row.get('imdb_rating'))} "
        f"<i>({escape(created)})</i>"
    )


# ---------------------------------------------------------------------------
# Composite cards
# ---------------------------------------------------------------------------
def format_movie_card(
    title: str | None,
    personal_rating: int | None,
    imdb_rating: float | None,
    plot: str | None,
    release_year: int | str | None = None,
    heading: str = "Saved to your stash",
    emoji: str = "✅",
) -> str:
    """
    Build the standard movie card used by /add and /search.

    Parameters
    ----------
    title
        Movie title (escaped here).
    personal_rating
        The user's own 1-10 score.
    imdb_rating
        TMDB's vote_average, or None.
    plot
        Overview text; truncated and escaped here.
    release_year
        Optional four-digit year, rendered in parentheses.
    heading
        Card headline, e.g. "Saved to your stash".
    emoji
        Leading emoji for the headline.
    """
    year = format_year(release_year)
    return (
        f"{emoji} <b>{escape(heading)}</b>\n\n"
        f"🎬 <b>{escape(title)}</b>{year}\n"
        f"⭐ Your rating: <b>{personal_rating}/10</b>\n"
        f"🌍 TMDB rating: <b>{format_rating(imdb_rating)}</b>\n\n"
        f"📖 <i>{escape(truncate(plot))}</i>"
    )


def format_stash_list(rows: list[dict[str, Any]], limit: int = 10) -> str:
    """
    Render the /list output for a user's most recent movies.

    ``rows`` are Supabase records with keys: title, release_year,
    personal_rating, imdb_rating, created_at.
    """
    lines = [f"🍿 <b>Your last {limit} movies</b>\n"]
    lines.extend(
        format_stash_line(index, row) for index, row in enumerate(rows, start=1)
    )
    return "\n".join(lines)
