"""
FilmStash Bot - movie management commands.

Handlers here stay lean: read the user's input, call a service function, format
the result with ``utils.formatters``, and send the Telegram response. All
blocking work (TMDB, Supabase) is dispatched with ``asyncio.to_thread`` so the
event loop never stalls.

Movie identity is the TMDB id, not the title. Titles are ambiguous by nature -
Dune (1984) and Dune (2021) are different films with the same name - so /add
either saves the single obvious match or asks the user to pick, and /remove
only ever deletes the film that was picked.
"""

from __future__ import annotations

import asyncio
import logging
import re

from telegram import Message, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config import LIST_LIMIT
from handlers.movie_flow import (
    PENDING_ADD_KEY,
    PENDING_REMOVE_KEY,
    PICK_ADD,
    candidate_keyboard,
    legacy_note,
    remember_pending,
    remove_and_confirm,
    remove_keyboard,
    safe_edit,
    store_and_confirm,
)
from services.supabase_client import (
    db_find_movies,
    db_list_movies,
)
from services.tmdb_client import (
    ExternalServiceError,
    is_unambiguous,
    resolve_movie_matches,
)
from utils.formatters import (
    PLACEHOLDER_RATING,
    PLACEHOLDER_TITLE,
    escape,
    format_movie_card,
    format_pick_prompt,
    format_stash_line,
    format_stash_list,
)

logger = logging.getLogger("filmstash.handlers.movies")

# A rating is a whole number 1-10, a year is a plausible four-digit release year.
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
def _parse_add_args(raw_args: list[str]) -> tuple[str, int | None, int] | None:
    """
    Split /add arguments into ``(title, year, rating)``.

    The rating is always the last token, so multi-word titles need no quoting.
    A four-digit token directly before it is read as a release year, which is
    what makes ``/add Dune 2021 8`` target the remake. That reading is only a
    guess: :func:`cmd_add` undoes it when the year-filtered search comes back
    empty, so ``/add Blade Runner 2049 9`` still resolves.

    Returns None when the rating is not a whole number (the caller reports the
    error, because it owns the message).
    """
    rating_token = raw_args[-1]
    if not re.fullmatch(r"\d{1,2}", rating_token):
        return None

    tokens = raw_args[:-1]
    year: int | None = None
    # Requiring at least two tokens keeps "/add 1984 8" searching for a movie
    # actually called "1984" instead of stripping the title away.
    if len(tokens) >= 2 and _YEAR_RE.fullmatch(tokens[-1]):
        year = int(tokens[-1])
        tokens = tokens[:-1]

    return " ".join(tokens).strip(), year, int(rating_token)


def _distinct_movies(rows: list[dict]) -> list[dict]:
    """
    Collapse stash rows into one entry per movie, keeping the newest row.

    Rows are already unique per ``(user_id, tmdb_id)``, but grouping explicitly
    keeps the handlers honest: the code never assumes, and pre-migration rows
    (``tmdb_id IS NULL``) are simply skipped - they are handled separately.
    """
    by_id: dict[int, dict] = {}
    for row in rows:
        tmdb_id = row.get("tmdb_id")
        if tmdb_id is None:
            continue
        by_id.setdefault(int(tmdb_id), row)
    return list(by_id.values())


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /add <Title> [<Year>] <Rating>

    The rating is the final whitespace-separated token; everything before it is
    the title, and an optional release year may precede the rating. See
    :func:`_parse_add_args` for the exact rule.

    Saving happens in one of two ways:

    * the search yields one obvious movie (or one that clearly dominates the
      rest) - it is saved immediately, exactly as before;
    * several films share the exact title, e.g. Dune (1984) and Dune (2021) -
      the user gets a picker and the choice arrives as a ``pick:<tmdb_id>``
      callback, handled in ``handlers.callbacks``.
    """
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return

    raw_args = context.args or []
    full_title = " ".join(raw_args[:-1]).strip()

    # --- Validate the command shape ---------------------------------------
    if len(raw_args) < 2:
        await message.reply_text(
            f"⚠️ <b>Usage:</b> <code>/add {PLACEHOLDER_TITLE} "
            f"[year] {PLACEHOLDER_RATING}</code>\n"
            "Example: <code>/add Dune 8</code> — or "
            "<code>/add Dune 2021 8</code> for the remake.",
            parse_mode=ParseMode.HTML,
        )
        return

    parsed = _parse_add_args(raw_args)
    if parsed is None:
        await message.reply_text(
            "⚠️ The rating must be a whole number between <b>1</b> and <b>10</b>.\n"
            "Example: <code>/add Dune 8</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    title, year, personal_rating = parsed
    if not 1 <= personal_rating <= 10:
        await message.reply_text(
            "⚠️ The rating must be between <b>1</b> and <b>10</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not title:
        await message.reply_text(
            "⚠️ Please include a movie title, e.g. <code>/add Arrival 9</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    # --- Tell the user we are working (network calls take a moment) --------
    status = await message.reply_text(f"🔎 Looking up “{escape(title)}”…")

    # --- 1. Find the candidates (off the event loop) -----------------------
    try:
        matches = await asyncio.to_thread(resolve_movie_matches, title, year)
        if not matches and year is not None:
            # The token we read as a year was part of the title after all:
            # "/add Blade Runner 2049 9" means the film "Blade Runner 2049".
            logger.info(
                "No match for %r released in %s; retrying with %r.",
                title,
                year,
                full_title,
            )
            matches = await asyncio.to_thread(
                resolve_movie_matches, full_title, None
            )
            if matches:
                title, year = full_title, None
    except ExternalServiceError as exc:
        logger.warning("TMDB lookup failed for %r: %s", full_title, exc)
        await safe_edit(
            status,
            "😕 The movie database is unavailable right now. "
            "Please try again in a moment.",
            fallback=message,
        )
        return

    if not matches:
        await safe_edit(
            status,
            f"❌ I couldn't find <b>{escape(full_title)}</b> on TMDB.\n"
            "Try a different spelling, the original-language title, or add the "
            "release year, e.g. <code>/add Dune 2021 8</code>.",
            fallback=message,
        )
        return

    # --- 2a. One obvious answer: save it -----------------------------------
    if is_unambiguous(matches):
        await store_and_confirm(
            user=user,
            movie=matches[0],
            personal_rating=personal_rating,
            status=status,
            source=message,
        )
        return

    # --- 2b. Several possibilities: ask ------------------------------------
    # Nothing is written until the user answers. The rating and the typed
    # title go into per-user state; the movie itself travels in callback data.
    remember_pending(
        context,
        PENDING_ADD_KEY,
        {"rating": personal_rating, "query": title},
    )
    prompt = format_pick_prompt(title, matches, "add")
    keyboard = candidate_keyboard(matches, PICK_ADD)
    try:
        await status.edit_text(
            prompt, parse_mode=ParseMode.HTML, reply_markup=keyboard
        )
    except Exception:  # status deleted or too old to edit
        logger.debug("Could not edit the status message; sending a new one.")
        await message.reply_text(prompt, parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/list - the 10 most recent movies logged by the requesting user."""
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return

    try:
        rows = await asyncio.to_thread(db_list_movies, user.id, LIST_LIMIT)
    except ExternalServiceError:
        await message.reply_text(
            "😕 I couldn't read your library right now. Please try again later."
        )
        return

    if not rows:
        await message.reply_text(
            "📭 Your stash is empty.\n"
            f"Add your first movie with <code>/add {PLACEHOLDER_TITLE} {PLACEHOLDER_RATING}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.reply_text(
        format_stash_list(rows, LIST_LIMIT), parse_mode=ParseMode.HTML
    )


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /remove <Title> - delete a movie from this user's stash.

    The title is the whole argument list, so multi-word titles need no quoting.
    Matching is case-insensitive and exact, mirroring /search, so the user can
    confirm what they are about to delete.

    When several *different* films in the stash share the title (Dune 1984 and
    Dune 2021), the user is asked which one they mean; nothing is deleted
    before their answer arrives as a ``del:<tmdb_id>`` callback.
    """
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return

    title = " ".join(context.args or []).strip()
    if not title:
        await message.reply_text(
            f"⚠️ <b>Usage:</b> <code>/remove {PLACEHOLDER_TITLE}</code>\n"
            "Example: <code>/remove Dune</code> — add the year, "
            "<code>/remove Dune 1984</code>, when two films share a name.",
            parse_mode=ParseMode.HTML,
        )
        return

    # --- 1. Find what in this user's stash could match ---------------------
    # Looking up first gives a precise "you never logged this" answer instead
    # of a delete that silently affects zero rows.
    try:
        rows = await asyncio.to_thread(db_find_movies, user.id, title)
    except ExternalServiceError:
        await message.reply_text(
            "😕 I couldn't read your library right now. Please try again later."
        )
        return

    if not rows:
        await message.reply_text(
            f"🔍 You haven't logged <b>{escape(title)}</b>, "
            "so there's nothing to remove.",
            parse_mode=ParseMode.HTML,
        )
        return

    movies = _distinct_movies(rows)
    has_legacy = any(row.get("tmdb_id") is None for row in rows)

    # --- 2. Exactly one movie: delete it ----------------------------------
    if len(movies) == 1 and not has_legacy:
        await remove_and_confirm(
            user=user,
            movie=movies[0],
            status=None,
            source=message,
        )
        return

    # --- 3. Several movies: ask -------------------------------------------
    # Nothing is deleted until the user picks. The typed title is remembered so
    # the legacy group button knows which rows it is scoped to.
    remember_pending(context, PENDING_REMOVE_KEY, {"title": title})

    if movies:
        prompt = format_pick_prompt(title, movies, "remove")
        if has_legacy:
            prompt += "\n\n" + legacy_note(title)
    else:
        prompt = (
            "🤔 Only entries saved before movie ids were stored match "
            f"“{escape(title)}”."
        )

    await message.reply_text(
        prompt,
        parse_mode=ParseMode.HTML,
        reply_markup=remove_keyboard(movies, include_legacy=has_legacy),
    )


async def _send_found_card(message: Message, row: dict) -> None:
    """
    Show one stored movie with the standard card, poster included if possible.
    """
    caption = format_movie_card(
        title=row.get("title"),
        personal_rating=row.get("personal_rating"),
        imdb_rating=row.get("imdb_rating"),
        plot=row.get("plot"),
        release_year=row.get("release_year"),
        heading="Found in your stash",
    )

    poster_url = row.get("poster_url")
    if poster_url:
        try:
            await message.reply_photo(
                photo=poster_url, caption=caption, parse_mode=ParseMode.HTML
            )
            return
        except Exception:
            logger.warning(
                "Could not send poster for %r; falling back to text.",
                row.get("title"),
            )

    await message.reply_text(caption, parse_mode=ParseMode.HTML)


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /search <Title> - has this user already logged the movie?

    One match shows the usual card. Several distinct films sharing a title are
    listed instead, with their years, so the user can see that both Dune films
    are in the stash - and which one /remove should target.
    """
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return

    title = " ".join(context.args or []).strip()
    if not title:
        await message.reply_text(
            f"⚠️ <b>Usage:</b> <code>/search {PLACEHOLDER_TITLE}</code>\n"
            "Example: <code>/search Parasite</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        rows = await asyncio.to_thread(db_find_movies, user.id, title)
    except ExternalServiceError:
        await message.reply_text(
            "😕 I couldn't search your library right now. Please try again later."
        )
        return

    if not rows:
        await message.reply_text(
            f"🔍 You haven't logged <b>{escape(title)}</b> yet.\n"
            f"Add it with <code>/add {escape(title)} {PLACEHOLDER_RATING}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    movies = _distinct_movies(rows)
    has_legacy = any(row.get("tmdb_id") is None for row in rows)

    if len(movies) == 1 and not has_legacy:
        await _send_found_card(message, movies[0])
        return

    lines: list[str] = []
    if movies:
        noun = "movie" if len(movies) == 1 else "movies"
        lines.append(
            f"🔍 <b>{len(movies)} matching {noun}</b> in your stash for "
            f"“{escape(title)}”:"
        )
        lines.append("")
        lines.extend(
            format_stash_line(index, movie)
            for index, movie in enumerate(movies, start=1)
        )
    else:
        lines.append(
            f"🔍 Only entries saved before movie ids were stored match "
            f"“{escape(title)}”."
        )
    if has_legacy:
        lines += ["", legacy_note(title)]
    lines += ["", "Use <code>/remove …</code> to delete one."]

    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fallback for any unrecognised command."""
    if update.message:
        await update.message.reply_text(
            "🤔 I don't know that command. Try /start to see what I can do."
        )
