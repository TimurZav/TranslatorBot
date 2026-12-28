"""Owner-only Telegram UI and the authenticated desktop queue API."""

import hashlib
import html
import io
import logging
import os
import re
import secrets
import subprocess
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
import preview_media

logger = logging.getLogger(__name__)
router = APIRouter()
ADD = "📚 Добавить в My English"
LABELS = {
    "examples": "⏳ Примеры в очереди на компьютере",
    "shown": "Примеры уже готовы",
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


def credit(photo):
    if not photo:
        return ""
    profile = html.escape(photo["profile"] + "?utm_source=translatorbot&utm_medium=referral")
    return f'\n\n📷 <a href="{profile}">{html.escape(photo["author"])}</a> · Unsplash'


def track(photo):
    try:
        cards.track_download(photo["download"])
    except (RequestException, ValueError, KeyError):
        logger.warning("Unsplash download tracking failed")


def attachment(blob, name):
    file = io.BytesIO(blob)
    file.name = name
    return file


def show_preview(bot, message):
    text = message.text.strip()
    bot.send_chat_action(message.chat.id, "typing")
    draft, label = quick_translate.draft(text)
    word = draft["Word"]
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9 ’'.,!?/()-]{0,99}", word):
        bot.reply_to(message, "Уточни английское слово или отправь пару «слово — перевод».")
        return
    translation = draft["Russian"] or quick_translate.translate(word)
    photo, media = preview_media.preview(word)
    payload = {"draft": draft}
    if photo:
        payload.update(photo=photo, preview_photo=True)
    job_id = jobs.preview(message.from_user.id, message.message_id, payload, media)
    if not job_id:
        return
    buttons = keyboard(ADD, "anki:" + job_id)
    buttons.add(InlineKeyboardButton("💡 Показать примеры", callback_data="examples:" + job_id))
    text = f"<b>{html.escape(word)}</b> — {html.escape(translation)}\n<i>{label}</i>" + credit(
        photo
    )
    send_preview(bot, message, text, buttons, word, media)
    if photo:
        track(photo)


def send_preview(bot, message, text, buttons, word, media):
    chat_id = message.chat.id
    options = dict(
        caption=text,
        parse_mode="HTML",
        reply_to_message_id=message.message_id,
        reply_markup=buttons,
    )
    if "Image" in media and "Sound" in media:
        try:
            clip = preview_media.video(media["Image"], media["Sound"])
            bot.send_video(
                chat_id,
                attachment(clip, "pronunciation.mp4"),
                supports_streaming=True,
                width=1024,
                height=576,
                **options,
            )
            return
        except (
            OSError,
            subprocess.SubprocessError,
            RuntimeError,
            ValueError,
            ApiException,
            RequestException,
        ) as exc:
            logger.warning("Video unavailable (%s)", type(exc).__name__)
    if "Sound" in media:
        try:
            bot.send_audio(
                chat_id,
                attachment(media["Sound"], "pronunciation.mp3"),
                title=word,
                performer="Kokoro · American English",
                **options,
            )
            return
        except (ApiException, RequestException):
            logger.warning("Could not send pronunciation")
    if "Image" in media:
        try:
            bot.send_photo(chat_id, attachment(media["Image"], "photo.jpg"), **options)
            return
        except (ApiException, RequestException):
            logger.warning("Could not send preview photo")
    bot.reply_to(
        message, text, parse_mode="HTML", reply_markup=buttons, disable_web_page_preview=True
    )


def update_status(bot, owner, message_id, status, key=None):
    if status == "shown":
        return
    markup = keyboard(LABELS[status], "done")
    if status == "examples":
        markup.add(InlineKeyboardButton(ADD, callback_data="anki:" + key))
    try:
        bot.edit_message_reply_markup(owner, message_id, reply_markup=markup)
    except (ApiException, RequestException):
        logger.warning("Could not update Telegram keyboard")


def handle_click(bot, call):
    if not call.message or not is_owner(call.from_user, call.message.chat):
        bot.answer_callback_query(call.id, "Доступ закрыт", show_alert=True)
        return
    action, _, key = call.data.partition(":")
    status = None
    if re.fullmatch("[0-9a-f]{32}", key):
        status = jobs.enqueue(
            call.from_user.id,
            key,
            call.message.message_id,
            examples_only=action == "examples",
            caption=bool(call.message.video or call.message.audio or call.message.photo),
        )
    if not status:
        bot.answer_callback_query(call.id, "Отправь слово заново", show_alert=True)
        return
    bot.answer_callback_query(call.id, LABELS[status])
    update_status(bot, call.from_user.id, call.message.message_id, status, key)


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
    examples_only: bool = False


@router.post("/anki/prepare")
def prepare(request: Request, data: Preparation):
    owner = worker_owner(request)
    card = data.card
    # Persist the generated text before the external call, including on photo errors.
    row = jobs.save_generated(owner, data.id, data.lease, card.model_dump())
    if not row:
        raise HTTPException(409)
    if data.examples_only or row["payload"].get("examples_only"):
        return row["payload"]
    try:
        photo = (
            row["payload"].get("photo") or cards.photo(card.photo_query) or cards.photo(card.Word)
        )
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
    result: Literal["added", "duplicate", "retry", "failed", "examples"]


def show_card(bot, owner, row, key):
    payload = row["payload"]
    card = cards.Card.model_validate(payload["generated"])
    status = row["status"]
    markup = (
        keyboard(ADD, "anki:" + key) if status == "preview" else keyboard(LABELS[status], "done")
    )
    text = html.escape(card.preview()) + credit(payload.get("photo"))
    message_id = row["message_id"]
    try:
        if not payload.get("caption"):
            bot.edit_message_text(
                text,
                parse_mode="HTML",
                chat_id=owner,
                message_id=message_id,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        elif len(text.encode("utf-16-le")) <= 2048:
            bot.edit_message_caption(
                text, chat_id=owner, message_id=message_id, reply_markup=markup, parse_mode="HTML"
            )
        else:
            # Keep the original buttons linked to the original message, even on overflow.
            if status != "added" or not payload.get("examples_shown"):
                bot.send_message(
                    owner,
                    text,
                    parse_mode="HTML",
                    reply_to_message_id=message_id,
                    disable_web_page_preview=True,
                )
            bot.edit_message_reply_markup(owner, message_id, reply_markup=markup)
    except (ApiException, RequestException):
        logger.warning("Could not update card")
        if status != "preview":
            update_status(bot, owner, message_id, status)
        else:
            try:
                bot.send_message(owner, card.preview(), reply_to_message_id=message_id)
                bot.edit_message_reply_markup(owner, message_id, reply_markup=markup)
            except (ApiException, RequestException):
                logger.warning("Could not deliver examples")


@router.post("/anki/complete")
def complete(request: Request, result: Result):
    owner = worker_owner(request)
    row = jobs.complete(owner, result.id, result.lease, result.result)
    if not row:
        raise HTTPException(409)
    bot = request.app.state.bot
    payload = row["payload"]
    if result.result == "examples" or (row["status"] == "added" and payload.get("generated")):
        show_card(bot, owner, row, result.id.hex)
    elif row["status"] != "queued":
        update_status(bot, owner, row["message_id"], row["status"])
    if row["status"] == "added" and not payload.get("preview_photo") and payload.get("photo"):
        track(payload["photo"])
    return {"status": row["status"]}
