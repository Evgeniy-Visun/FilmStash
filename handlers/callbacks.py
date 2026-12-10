"""
FilmStash Bot - inline keyboard callbacks and pagination.

Handles ``CallbackQuery`` updates produced by inline buttons. The callback data
format is ``<action>:<arg>`` (e.g. ``list:2``), which keeps the payload short
enough for Telegram's 64-byte limit while remaining easy to extend.

Supported actions
-----------------
``list:<page>``
    Show page ``<page>`` of the user's stash.
``pick:<tmdb_id>``
    Save the movie the user picked from an /add disambiguation menu.
``del:<tmdb_id>`` / ``del:legacy``
    Delete the movie the user picked from a /remove menu, or their
    pre-``tmdb_id`` entries for that title.
"""

from __future__ import annotations

import asyncio
import logging

from telegram import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config import LIST_LIMIT
from handlers.movie_flow import (
    LEGACY_CHOICE,
    PENDING_ADD_KEY,
    PENDING_EXPIRED_TEXT,
    PENDING_REMOVE_KEY,
    PICK_ADD,
    PICK_REMOVE,
    remove_and_confirm,
    remove_legacy_and_confirm,
    store_and_confirm,
    take_pending,
)
from services.supabase_client import db_find_movies, db_list_movies
from services.tmdb_client import (
    ExternalServiceError,
    MovieNotFoundError,
    fetch_movie_by_id,
)
from utils.formatters import format_stash_line

logger = logging.getLogger("filmstash.handlers.callbacks")

# Callback actions. ``list`` is pagination; the other two come from the
# disambiguation pickers owned by ``handlers.movie_flow``.
ACTION_LIST = "list"

# How many movies to show per page in the paginated list view.
PAGE_SIZE = 5


def _build_page(rows: list[dict], page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    """
    Render one page of the user's stash plus its navigation keyboard.

    Returns a ``(text, keyboard)`` tuple; ``keyboard`` is None when there is
    only a single page.
    """
    total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))

    start = (page - 1) * PAGE_SIZE
    chunk = rows[start : start + PAGE_SIZE]

    lines = [f"🍿 <b>Your stash</b> — page {page}/{total_pages}\n"]
    for index, row in enumerate(chunk, start=start + 1):
        lines.append(format_stash_line(index, row))

    if total_pages == 1:
        return "\n".join(lines), None

    nav: list[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"list:{page - 1}"))
    if page < total_pages:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"list:{page + 1}"))

    return "\n".join(lines), InlineKeyboardMarkup([nav])


async def _say(query: CallbackQuery, text: str) -> None:
    """
    Replace the message that carries the keyboard with ``text``.

    Editing can fail - the message may have been deleted, or be too old to
    edit - and that must never abort a flow whose database work already
    succeeded.
    """
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML)
    except Exception:  # message gone / not editable
        logger.debug("Could not edit the callback message.", exc_info=True)


async def _status_message(
    query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, user: User
) -> Message | None:
    """
    Return a message the flow may edit or reply to.

    Normally that is the picker itself (``query.message``). Telegram hands back
    an ``InaccessibleMessage`` - which supports neither ``edit_text`` nor
    ``reply_photo`` - for messages it will no longer let the bot touch, so a
    fresh "working…" message is sent and used instead. The menus expire after ten
    minutes, which makes this a rare path, but it must not lose the user's work.
    """
    message = query.message
    if isinstance(message, Message):
        return message
    try:
        return await context.bot.send_message(chat_id=user.id, text="⏳ Working…")
    except Exception:  # bot blocked / chat gone
        logger.debug("Could not send a fallback message.", exc_info=True)
        return None


async def _handle_list(query: CallbackQuery, user: User, arg: str) -> None:
    """Show one page of the user's stash (action ``list:<page>``)."""
    try:
        page = int(arg) if arg else 1
    except ValueError:
        page = 1

    try:
        rows = await asyncio.to_thread(db_list_movies, user.id, LIST_LIMIT * 10)
    except ExternalServiceError:
        await _say(
            query,
            "😕 I couldn't read your library right now. Please try again later.",
        )
        return

    if not rows:
        await _say(query, "📭 Your stash is empty. Add a movie with /add first.")
        return

    text, keyboard = _build_page(rows, page)
    try:
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=keyboard
        )
    except Exception:  # message gone / not editable
        logger.debug("Could not render page %s.", page, exc_info=True)


async def _handle_pick(
    query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, user: User, arg: str
) -> None:
    """
    Save the /add candidate whose button was pressed (action ``pick:<tmdb_id>``).

    The pending state is consumed on read, so a second tap on the same keyboard
    cannot insert the movie twice. The movie is re-fetched from TMDB by id: the
    id in the callback data is the identity, the picker text is only a label.
    """
    pending = take_pending(context, PENDING_ADD_KEY)
    if pending is None:
        await _say(query, PENDING_EXPIRED_TEXT)
        return

    rating = pending.get("rating")
    if not isinstance(rating, int) or not 1 <= rating <= 10:
        # Defensive: /add validates the rating before storing the pending state,
        # so this only fires on a corrupted entry. Never insert a 0 - the
        # database CHECK (1..10) would reject it with a confusing error.
        logger.warning("Discarding pending add with invalid rating: %r", rating)
        await _say(query, PENDING_EXPIRED_TEXT)
        return

    try:
        tmdb_id = int(arg)
    except ValueError:
        logger.warning("Malformed pick callback data: %r", arg)
        await _say(query, "😕 That choice looks broken. Please run /add again.")
        return

    try:
        movie = await asyncio.to_thread(fetch_movie_by_id, tmdb_id)
    except (MovieNotFoundError, ExternalServiceError) as exc:
        logger.warning("Could not load tmdb_id %s: %s", tmdb_id, exc)
        await _say(query, "😕 I couldn't load that movie. Please run /add again.")
        return

    # The picker message turns into the confirmation card (or, when there is a
    # poster, becomes the message the photo replies to and is then removed).
    target = await _status_message(query, context, user)
    await store_and_confirm(
        user=user,
        movie=movie,
        personal_rating=rating,
        status=target,
        source=target,
    )


async def _handle_remove(
    query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, user: User, arg: str
) -> None:
    """
    Delete the /remove candidate whose button was pressed.

    ``del:<tmdb_id>`` removes exactly that film. ``del:legacy`` removes this
    user's rows for the remembered title that have no ``tmdb_id`` - and only
    those, so a cleanup can never delete an identified movie.
    """
    pending = take_pending(context, PENDING_REMOVE_KEY)
    if pending is None:
        await _say(query, PENDING_EXPIRED_TEXT)
        return

    title = str(pending.get("title") or "")

    target = await _status_message(query, context, user)

    if arg == LEGACY_CHOICE:
        await remove_legacy_and_confirm(
            user=user,
            title=title,
            status=target,
            source=target,
        )
        return

    try:
        tmdb_id = int(arg)
    except ValueError:
        logger.warning("Malformed del callback data: %r", arg)
        await _say(query, "😕 That choice looks broken. Please run /remove again.")
        return

    # Re-read the stash instead of trusting the button: it names the film
    # exactly as stored and covers a row that disappeared since the render.
    try:
        rows = await asyncio.to_thread(db_find_movies, user.id, title)
    except ExternalServiceError:
        await _say(
            query,
            "😕 I couldn't read your library right now. Please try again later.",
        )
        return

    movie = next(
        (
            row
            for row in rows
            if row.get("tmdb_id") is not None
            and int(row["tmdb_id"]) == tmdb_id
        ),
        None,
    )
    if movie is None:
        await _say(query, "🔍 That movie is no longer in your stash.")
        return

    await remove_and_confirm(
        user=user,
        movie=movie,
        status=target,
        source=target,
    )


async def on_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Route an inline button press.

    See the module docstring for the supported actions.
    """
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return

    # Always acknowledge, otherwise the client shows a spinner for ~30s.
    await query.answer()

    action, _, arg = (query.data or "").partition(":")

    if action == ACTION_LIST:
        await _handle_list(query, user, arg)
    elif action == PICK_ADD:
        await _handle_pick(query, context, user, arg)
    elif action == PICK_REMOVE:
        await _handle_remove(query, context, user, arg)
    else:
        logger.debug("Unhandled callback action: %r", query.data)
