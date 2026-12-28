import logging
import os

import telebot
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response
from telebot.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import anki_bot
import quick_translate
from mochi_ import MochiConnect

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

load_dotenv()

app = FastAPI()
bot = telebot.TeleBot(os.environ["TOKEN"])
app.state.bot = bot
app.include_router(anki_bot.router)

# Хранилище для временных данных карточек
user_cards = {}

def start_bot(message: Message) -> None:
    logger.info(f"start_bot called by {message.from_user.first_name}")
    welcome_text = (
        f"Привет, {message.from_user.first_name}! 👋\n\n"
        "Я бот-переводчик. Отправь мне слово или фразу:\n"
        "• Русский → Английский\n"
        "• Английский → Русский\n\n"
        "Я автоматически определю язык и покажу быстрый перевод.\n\n"
        "Просто напиши слово и отправь мне!"
    )
    if anki_bot.is_owner(message.from_user, message.chat):
        welcome_text += (
            "\n\nК переводу я подберу фото и озвучу слово. Нажми «Показать примеры» для двух предложений или «Добавить в My English» для карточки. "
            "Примеры появятся после обработки на ноутбуке. Можно задать свой перевод через тире, например «whisk — венчик». Для Mochi отправь /mochi и слово."
        )
    bot.send_message(message.chat.id, welcome_text)
    logger.info("start message sent")


def translate_word(message: Message) -> None:
    text = message.text.strip()
    bot.send_chat_action(message.chat.id, "typing")
    translated = quick_translate.translate(text)
    user_cards[message.chat.id, message.message_id] = {
        "word": text, "translation": translated, "image_url": None, "user_id":message.from_user.id
    }
    bot.reply_to(message, translated, reply_markup=anki_bot.keyboard(
        "📚 Добавить в Mochi", f"add_mochi_{message.message_id}"))


def handle_add_to_mochi(call: CallbackQuery):
    logger.info(f"handle_add_to_mochi called for: {call.data}")
    try:
        # Извлекаем message_id из callback_data
        message_id = int(call.data.split('_')[2])

        key = (call.message.chat.id, message_id)
        if key not in user_cards or user_cards[key]['user_id'] != call.from_user.id:
            bot.answer_callback_query(call.id, "❌ Данные карточки не найдены", show_alert=True)
            return

        card_data = user_cards[key]

        # Получаем API ключ из переменных окружения
        mochi_api_key = os.getenv("MOCHI_API_KEY")
        if not mochi_api_key:
            bot.answer_callback_query(
                call.id,
                "❌ MOCHI_API_KEY не найден в .env файле",
                show_alert=True
            )
            return

        # Создаем подключение к Mochi
        mochi = MochiConnect(mochi_api_key)

        # Проверяем подключение
        if not mochi.check_connection():
            bot.answer_callback_query(
                call.id,
                "❌ Не удалось подключиться к Mochi.\nПроверьте API ключ.",
                show_alert=True
            )
            return

        # Создаем уникальное имя колоды для пользователя
        user_id = card_data['user_id']
        user_name = call.from_user.first_name or f"User{user_id}"
        deck_name = f"Vocabulary Bot - {user_name}"

        # Получаем или создаем колоду
        deck_id = mochi.get_or_create_deck(deck_name)

        front_text = f"# {card_data['word']}"
        back_text = f"## {card_data['translation']}"

        # Проверяем, существует ли уже такая карточка
        if mochi.card_exists(deck_id, front_text):
            logger.info(f"Карточка уже существует: {front_text}")
            bot.answer_callback_query(call.id, "⚠️ Такая карточка уже существует в Mochi!", show_alert=True)

            # Обновляем кнопку на статус "уже существует"
            exists_keyboard = InlineKeyboardMarkup()
            exists_btn = InlineKeyboardButton("⚠️ Карточка уже существует", callback_data="done")
            exists_keyboard.add(exists_btn)
            try:
                bot.edit_message_reply_markup(
                    call.message.chat.id,
                    call.message.message_id,
                    reply_markup=exists_keyboard
                )
            except Exception as e:
                logger.error(f"Ошибка обновления кнопки: {e}")

            # Удаляем данные карточки
            del user_cards[key]
            return

        # Добавляем карточку в Mochi
        mochi.add_card(
            deck_id=deck_id,
            front_text=front_text,
            back_text=back_text,
            image_url=card_data['image_url']
        )

        logger.info(f"Карточка добавлена в Mochi: {front_text}")
        bot.answer_callback_query(call.id, "✅ Карточка добавлена в Mochi!", show_alert=False)

        # Обновляем кнопку на успешное сообщение
        success_keyboard = InlineKeyboardMarkup()
        success_btn = InlineKeyboardButton("✅ Добавлено в Mochi", callback_data="done")
        success_keyboard.add(success_btn)

        try:
            bot.edit_message_reply_markup(
                call.message.chat.id,
                call.message.message_id,
                reply_markup=success_keyboard
            )
        except Exception as e:
            logger.error(f"Ошибка обновления кнопки: {e}")

        # Удаляем данные карточки
        del user_cards[key]

    except Exception as e:
        error_msg = str(e)
        logger.error(f"Ошибка добавления в Mochi: {error_msg}")
        bot.answer_callback_query(call.id, "Ошибка добавления в Mochi", show_alert=True)


# FastAPI endpoints
@app.get("/")
async def root():
    return {"status": "Bot is running", "my_english": bool(anki_bot.owner_id())}


@app.post("/webhook")
def webhook(request: Request, update: dict):
    if os.getenv("BOT_MODE") == "polling":
        return Response(status_code=404)
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    if (secret or os.getenv("ANKI_OWNER_ID")) and not anki_bot.authorized(
        secret, request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    ):
        return Response(status_code=403)

    process_update(telebot.types.Update.de_json({"update_id": 0, **update}))
    return Response(status_code=200)


def process_update(update):
    if update.message:
        message = update.message
        if not message.text or not message.text.strip():
            return
        command = message.text.split()[0].split("@")[0]
        if command == "/pair":
            anki_bot.pair(bot, message)
        elif command == "/id" and message.chat.type == "private":
            bot.reply_to(message, f"Твой Telegram ID — {message.from_user.id}")
        elif command == "/start":
            start_bot(message)
        elif command == "/mochi":
            message.text = message.text.partition(" ")[2].strip()
            if message.text:
                translate_word(message)
            else:
                bot.reply_to(message, "Пример — /mochi bestow")
        elif anki_bot.is_owner(message.from_user, message.chat) and len(message.text) <= 100:
            try:
                anki_bot.show_preview(bot, message)
            except Exception as exc:  # noqa: BLE001 - keep provider errors private
                logger.warning("My English preview failed (%s)", type(exc).__name__)
                bot.reply_to(message, "Не удалось подготовить карточку. Попробуй ещё раз.")
        else:
            translate_word(message)
    elif update.callback_query:
        call = update.callback_query
        data = call.data or ""
        if data.startswith(("anki:", "examples:")):
            anki_bot.handle_click(bot, call)
        elif data.startswith("add_mochi_") and call.message:
            handle_add_to_mochi(call)
        else:
            bot.answer_callback_query(call.id)
