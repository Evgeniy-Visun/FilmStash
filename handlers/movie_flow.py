"""
FilmStash Bot - the flow shared by /add and the disambiguation picker.

Both a one-shot ``/add`` and a button press on a picker end in exactly the same
place: one resolved movie, one rating, one row in Supabase, one confirmation
card. That shared tail - plus the message plumbing and the pending-selection
state it needs - lives here so ``handlers.movies`` (commands) and
``handlers.callbacks`` (button presses) never duplicate it.

Import direction stays ``handlers`` -> ``services`` / ``utils`` / ``config``:
this module imports neither ``handlers.movies`` nor ``handlers.callbacks``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, User
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from services.supabase_client import (
    DuplicateMovieError,
    SchemaOutdatedError,
    db_delete_movies_by_tmdb_id,
    db_delete_untracked_movies_by_title,
    db_insert_movie,
)
from services.tmdb_client import ExternalServiceError
from utils.formatters import (
    escape,
    format_movie_card,
    format_movie_label,
    format_movie_title,
)

logger = logging.getLogger("filmstash.handlers.flow")

# ---------------------------------------------------------------------------
# Pending picker state
# ---------------------------------------------------------------------------
# Both keys live in ``context.user_data``, which is per-user: one pending add
# and one pending removal per user at a time. A new command overwrites the
# previous state, which is the behaviour we want - the newest request wins.
PENDING_ADD_KEY = "pending_add"
PENDING_REMOVE_KEY = "pending_remove"

# How long an unanswered picker stays usable. Long enough to read the list and
# decide, short enough that a stale menu cannot surprise the user later.
PENDING_TTL_SECONDS = 10 * 60

PICK_ADD = "pick"
PICK_REMOVE = "del"
LEGACY_CHOICE = "legacy"

PENDING_EXPIRED_TEXT = "⌛ That menu has expired. Please run the command again."


def remember_pending(
    context: ContextTypes.DEFAULT_TYPE, key: str, payload: dict[str, Any]
) -> None:
    """
    Store pending picker state for the current user, stamped for expiry.

    ``user_data`` is only None when python-telegram-bot is configured without a
    persistence store *and* the update carries no user; the pickers are useless
    in that case, so this degrades to a log line instead of raising.
    """
    user_data = context.user_data
    if user_data is None:
        logger.warning("No user_data storage available; cannot remember %s.", key)
        return
    user_data[key] = {**payload, "created_at": time.time()}


def take_pending(
    context: ContextTypes.DEFAULT_TYPE, key: str
) -> dict[str, Any] | None:
    """
    Pop pending picker state, or return None when it is missing or stale.

    The state is consumed on read, so a double tap on the same keyboard cannot
    insert the movie twice.
    """
    user_data = context.user_data
    if user_data is None:
        return None

    pending: dict[str, Any] | None = user_data.pop(key, None)
    if not pending:
        return None
    age = time.time() - float(pending.pop("created_at", 0.0))
    if age > PENDING_TTL_SECONDS:
        logger.info("Discarded pending %s: %.0fs old.", key, age)
        return None
    return pending


# ---------------------------------------------------------------------------
# Message plumbing
# ---------------------------------------------------------------------------
async def safe_delete(message: Message | None) -> None:
    """Delete a message, ignoring failures (it may already be gone)."""
    if message is None:
        return
    try:
        await message.delete()
    except Exception:  # best effort only
        logger.debug("Could not delete a message.", exc_info=True)


async def safe_edit(
    message: Message | None,
    text: str,
    fallback: Message | None = None,
) -> None:
    """
    Edit ``message`` in place, falling back to a fresh reply.

    The status message may already be deleted (or older than Telegram's edit
    window); neither should abort a flow half-way, so this degrades instead of
    raising.
    """
    if message is not None:
        try:
            await message.edit_text(text, parse_mode=ParseMode.HTML)
            return
        except Exception:  # message gone / not editable
            logger.debug("Could not edit a message.", exc_info=True)

    if fallback is not None:
        try:
            await fallback.reply_text(text, parse_mode=ParseMode.HTML)
        except Exception:
            logger.exception("Could not deliver a fallback reply.")


async def send_movie_card(
    movie: dict[str, Any],
    personal_rating: int,
    *,
    status: Message | None,
    source: Message | None,
    heading: str = "Saved to your stash",
    emoji: str = "✅",
) -> None:
    """
    Deliver the confirmation card, as a poster photo when possible.

    ``status`` is the transient "working…" message that gets replaced;
    ``source`` is the message the photo should reply to.
    """
    caption = format_movie_card(
        title=movie.get("title"),
        personal_rating=personal_rating,
        imdb_rating=movie.get("imdb_rating"),
        plot=movie.get("plot"),
        release_year=movie.get("release_year"),
        heading=heading,
        emoji=emoji,
    )

    poster_url = movie.get("poster_url")
    if poster_url and source is not None:
        try:
            await source.reply_photo(
                photo=poster_url, caption=caption, parse_mode=ParseMode.HTML
            )
        except Exception:
            logger.warning(
                "Could not send poster for %r; falling back to text.",
                movie.get("title"),
            )
        else:
            await safe_delete(status)
            return

    await safe_edit(status, caption, fallback=source)


# ---------------------------------------------------------------------------
# Save + confirm
# ---------------------------------------------------------------------------
def _duplicate_text(movie: dict[str, Any]) -> str:
    """Explain a 23505 rejection in the user's own terms."""
    title = escape(movie.get("title"))
    return (
        # RUF001: the information-source emoji is intentional.
        f"ℹ️ {format_movie_title(movie)} is already in your stash.\n\n"  # noqa: RUF001
        f"To change your rating, remove it first with <code>/remove {title}</code>."
    )


async def store_and_confirm(
    *,
    user: User,
    movie: dict[str, Any],
    personal_rating: int,
    status: Message | None,
    source: Message | None,
) -> bool:
    """
    Insert one movie for ``user`` and show the result.

    Returns True when the row was written. A False return only means the user
    has already been told what went wrong; callers do not need to react.
    """
    row = {
        "user_id": user.id,                    # Telegram numeric id
        "username": user.username,             # may be None
        "title": movie["title"],
        "tmdb_id": movie.get("tmdb_id"),       # the movie's identity
        "release_year": movie.get("release_year"),
        "personal_rating": personal_rating,
        "imdb_rating": movie.get("imdb_rating"),
        "poster_url": movie.get("poster_url"),
        "plot": movie.get("plot"),
    }

    try:
        await asyncio.to_thread(db_insert_movie, row)
    except DuplicateMovieError:
        # The unique (user_id, tmdb_id) index fired: a normal outcome, not an
        # error, so it is logged at info level.
        logger.info("User %s re-added tmdb_id %s.", user.id, movie.get("tmdb_id"))
        await safe_edit(status, _duplicate_text(movie), fallback=source)
        return False
    except SchemaOutdatedError:
        logger.error("Schema is out of date; the insert was rejected.")
        await safe_edit(
            status,
            "💾 Your database needs an update before I can save movies.\n"
            "Run the current <code>schema.sql</code> in the Supabase SQL Editor "
            "(see the README).",
            fallback=source,
        )
        return False
    except ExternalServiceError as exc:
        logger.error("Insert failed for user %s: %s", user.id, exc)
        await safe_edit(
            status,
            "😕 I found the movie but couldn't save it. Please try again later.",
            fallback=source,
        )
        return False

    await send_movie_card(movie, personal_rating, status=status, source=source)
    return True


# ---------------------------------------------------------------------------
# Picker keyboards
# ---------------------------------------------------------------------------
def candidate_keyboard(
    movies: list[dict[str, Any]], prefix: str
) -> InlineKeyboardMarkup:
    """
    Build one button per candidate: ``<prefix>:<tmdb_id>``.

    The callback data carries the TMDB id rather than an index into a list we
    sent earlier, so the answer identifies the movie itself and cannot drift if
    the user taps an old keyboard. At ~13 bytes it is far below Telegram's
    64-byte ``callback_data`` limit.
    """
    rows: list[list[InlineKeyboardButton]] = []
    for index, movie in enumerate(movies, start=1):
        label = f"{index}. {format_movie_label(movie)}"
        rows.append(
            [
                InlineKeyboardButton(
                    label[:60],  # Telegram caps button text at 64 chars
                    callback_data=f"{prefix}:{movie['tmdb_id']}",
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def legacy_keyboard() -> InlineKeyboardMarkup:
    """
    Keyboard for pre-``tmdb_id`` rows, which cannot be told apart.

    They are still removable, but only as a group: nothing identifies which
    same-named film an old row refers to.
    """
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🗑️ Legacy entries (no movie id)",
                    callback_data=f"{PICK_REMOVE}:{LEGACY_CHOICE}",
                )
            ]
        ]
    )


def legacy_note(title: str) -> str:
    """One-line explanation of the legacy group, used in picker prompts."""
    return (
        f"• <b>{escape(title)}</b> entries saved before movie ids were stored "
        "— removable as a group only."
    )


def remove_keyboard(
    movies: list[dict[str, Any]], *, include_legacy: bool
) -> InlineKeyboardMarkup:
    """
    Picker keyboard for /remove: one button per movie, plus the legacy group.

    ``include_legacy`` is set when the stash also holds rows without a
    ``tmdb_id``; they cannot be named individually, so they get one group
    button at the bottom.
    """
    rows: list[list[InlineKeyboardButton]] = []
    if movies:
        rows.extend(
            list(row)
            for row in candidate_keyboard(movies, PICK_REMOVE).inline_keyboard
        )
    if include_legacy:
        rows.extend(list(row) for row in legacy_keyboard().inline_keyboard)
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# Remove + confirm
# ---------------------------------------------------------------------------
def _removed_text(movie: dict[str, Any], count: int) -> str:
    """Confirmation for a single removed movie."""
    extra = f" <i>({count} entries)</i>" if count > 1 else ""
    return f"🗑️ <b>Removed from your stash</b>\n\n{format_movie_title(movie)}{extra}"


async def remove_and_confirm(
    *,
    user: User,
    movie: dict[str, Any],
    status: Message | None,
    source: Message | None,
) -> bool:
    """
    Delete one movie from this user's stash and confirm.

    The delete is scoped by ``tmdb_id``, so only the film the user picked goes -
    the whole point of the disambiguation work.
    """
    tmdb_id = movie.get("tmdb_id")
    if tmdb_id is None:
        # Legacy row picked through the group button: fall back to title scope.
        return await remove_legacy_and_confirm(
            user=user,
            title=movie.get("title") or "",
            status=status,
            source=source,
        )

    try:
        deleted = await asyncio.to_thread(
            db_delete_movies_by_tmdb_id, user.id, int(tmdb_id)
        )
    except ExternalServiceError as exc:
        logger.error("Delete failed for user %s: %s", user.id, exc)
        await safe_edit(
            status,
            "😕 I couldn't update your library right now. Please try again later.",
            fallback=source,
        )
        return False

    if not deleted:
        await safe_edit(
            status,
            f"🔍 {format_movie_title(movie)} was already gone from your stash.",
            fallback=source,
        )
        return False

    logger.info("User %s removed tmdb_id %s.", user.id, tmdb_id)
    await safe_edit(status, _removed_text(movie, len(deleted)), fallback=source)
    return True


async def remove_legacy_and_confirm(
    *,
    user: User,
    title: str,
    status: Message | None,
    source: Message | None,
) -> bool:
    """
    Delete this user's pre-``tmdb_id`` rows for ``title``.

    Only rows with ``tmdb_id IS NULL`` can match, so a legacy cleanup can never
    remove a properly identified movie by accident.
    """
    try:
        deleted = await asyncio.to_thread(
            db_delete_untracked_movies_by_title, user.id, title
        )
    except ExternalServiceError as exc:
        logger.error("Legacy delete failed for user %s: %s", user.id, exc)
        await safe_edit(
            status,
            "😕 I couldn't update your library right now. Please try again later.",
            fallback=source,
        )
        return False

    if not deleted:
        await safe_edit(
            status,
            f"🔍 No entries without a movie id were left for "
            f"<b>{escape(title)}</b>.",
            fallback=source,
        )
        return False

    count = len(deleted)
    extra = f" <i>({count} entries)</i>" if count > 1 else ""
    logger.info("User %s removed %s legacy rows for %r.", user.id, count, title)
    await safe_edit(
        status,
        f"🗑️ <b>Removed from your stash</b>\n\n"
        f"<b>{escape(title)}</b> — entries without a movie id{extra}",
        fallback=source,
    )
    return True
