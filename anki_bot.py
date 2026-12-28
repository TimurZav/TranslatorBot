"""Owner-only Telegram UI and the authenticated desktop queue API."""

import hashlib
import logging
import os
import re
import secrets
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from requests import RequestException
from telebot.apihelper import ApiException
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

import cards
import jobs
import quick_translate

logger = logging.getLogger(__name__)
router = APIRouter()
LABELS = {
    "queued": "⏳ В очереди My English",
    "added": "✅ Добавлено в My English",
    "duplicate": "📚 Уже есть в My English",
    "failed": "⚠️ Проверь Anki и отправь слово ещё раз",
}


def authorized(expected, value):
    return bool(expected and value and secrets.compare_digest(expected.encode(), value.encode()))


def owner_id():
    owner = os.getenv("ANKI_OWNER_ID", "")
    if not owner and os.getenv("PAIR_SHA256") and os.getenv("DATABASE_URL"):
        owner = str(jobs.linked_owner() or "")
    if (
        owner.isdecimal()
        and int(owner) > 0
        and os.getenv("DATABASE_URL")
        and len(os.getenv("ANKI_WORKER_TOKEN", "")) >= 32
        and len(os.getenv("TELEGRAM_WEBHOOK_SECRET", "")) >= 32
    ):
        return int(owner)
    return None


def pair(bot, message):
    # Only a Telegram private message received directly by the polling process.
    if message.chat.type != "private" or message.chat.id != message.from_user.id:
        return
    code = message.text.partition(" ")[2].strip()
    expected = os.getenv("PAIR_SHA256")
    if (
        os.getenv("BOT_MODE") == "polling"
        and not os.getenv("ANKI_OWNER_ID")
        and code
        and authorized(expected, hashlib.sha256(code.encode()).hexdigest())
        and jobs.link_once(message.from_user.id)
    ):
        bot.send_message(message.chat.id, "✅ My English подключена. Отправь слово для перевода.")
    else:
        bot.send_message(message.chat.id, "Код неверный или уже использован.")


def is_owner(user, chat):
    return chat.type == "private" and chat.id == user.id == owner_id()


def keyboard(label, data):
    return InlineKeyboardMarkup().add(InlineKeyboardButton(label, callback_data=data))


def show_preview(bot, message):
    text = message.text.strip()
    bot.send_chat_action(message.chat.id, "typing")
    draft, label = quick_translate.draft(text)
    word = draft["Word"]
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9 ’'.,!?/()-]{0,99}", word):
        bot.reply_to(message, "Уточни английское слово или отправь пару «слово — перевод».")
        return
    translation = draft["Russian"] or quick_translate.translate(word)
    job_id = jobs.preview(message.from_user.id, message.message_id, {"draft": draft})
    if job_id:
        bot.reply_to(
            message,
            f"{label}\n{word} — {translation}\n\nПосле добавления здесь появятся примеры.",
            reply_markup=keyboard("📚 Добавить в My English", "anki:" + job_id),
        )


def update_status(bot, owner, message_id, status):
    try:
        bot.edit_message_reply_markup(
            owner, message_id, reply_markup=keyboard(LABELS[status], "done")
        )
    except (ApiException, RequestException):
        logger.warning("Could not update Telegram keyboard")


def handle_click(bot, call):
    if not call.message or not is_owner(call.from_user, call.message.chat):
        bot.answer_callback_query(call.id, "Доступ закрыт", show_alert=True)
        return
    key = call.data.removeprefix("anki:")
    status = None
    if re.fullmatch("[0-9a-f]{32}", key):
        status = jobs.enqueue(call.from_user.id, key, call.message.message_id)
    if not status:
        bot.answer_callback_query(call.id, "Отправь слово заново", show_alert=True)
        return
    bot.answer_callback_query(call.id, LABELS[status])
    update_status(bot, call.from_user.id, call.message.message_id, status)


def worker_owner(request):
    token = os.getenv("ANKI_WORKER_TOKEN", "")
    if not authorized("Bearer " + token, request.headers.get("authorization")) or not token:
        raise HTTPException(403)
    owner = owner_id()
    if not owner:
        raise HTTPException(503)
    return owner


@router.post("/anki/claim")
def claim(request: Request):
    return {"job": jobs.claim(worker_owner(request))}


class Preparation(BaseModel):
    id: UUID
    lease: UUID
    card: cards.Card


@router.post("/anki/prepare")
def prepare(request: Request, data: Preparation):
    owner = worker_owner(request)
    card = data.card
    # Persist the generated text before the external call, including on photo errors.
    row = jobs.save_generated(owner, data.id, data.lease, card.model_dump())
    if not row:
        raise HTTPException(409)
    try:
        photo = cards.photo(card.photo_query) or cards.photo(card.Word)
    except RequestException:
        raise HTTPException(503) from None
    if not photo:
        raise HTTPException(503)
    row = jobs.save_photo(owner, data.id, data.lease, card.fields(), photo)
    if not row:
        raise HTTPException(409)
    return row["payload"]


class Result(BaseModel):
    id: UUID
    lease: UUID
    result: Literal["added", "duplicate", "retry", "failed"]


@router.post("/anki/complete")
def complete(request: Request, result: Result):
    owner = worker_owner(request)
    row = jobs.complete(owner, result.id, result.lease, result.result)
    if not row:
        raise HTTPException(409)
    bot = request.app.state.bot
    if row["status"] == "added" and row["payload"].get("generated"):
        card = cards.Card.model_validate(row["payload"]["generated"])
        photo = row["payload"]["photo"]
        try:
            bot.edit_message_text(
                card.preview()
                + f"\n\n📷 {photo['author']} · Unsplash\n"
                + photo["profile"]
                + "?utm_source=translatorbot&utm_medium=referral",
                chat_id=owner,
                message_id=row["message_id"],
                reply_markup=keyboard(LABELS["added"], "done"),
                disable_web_page_preview=True,
            )
        except (ApiException, RequestException):
            update_status(bot, owner, row["message_id"], "added")
    elif row["status"] != "queued":
        update_status(bot, owner, row["message_id"], row["status"])
    if row["status"] == "added":
        try:
            cards.track_download(row["payload"]["photo"]["download"])
        except (RequestException, ValueError, KeyError):
            logger.warning("Unsplash download tracking failed")
    return {"status": row["status"]}
