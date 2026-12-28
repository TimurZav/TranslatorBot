"""Explicit setup actions for the deployment pipeline, never run on import."""

import argparse
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from telebot import TeleBot

import jobs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["schema", "webhook", "preflight", "cutover"])
    args = parser.parse_args()
    load_dotenv()
    if args.action == "schema":
        with jobs.connect() as db:
            db.execute(Path(__file__).with_name("schema.sql").read_text())
        return
    secret = os.environ["TELEGRAM_WEBHOOK_SECRET"]
    url = os.environ["WEBHOOK_URL"].rstrip("/")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{32,256}", secret) or not url.startswith("https://"):
        raise ValueError("Check TELEGRAM_WEBHOOK_SECRET and WEBHOOK_URL")
    bot = TeleBot(os.environ["TOKEN"])
    if args.action in ("preflight", "cutover"):
        if bot.get_me().username.lower() != "timurmessagebot":
            raise RuntimeError("Unexpected bot")
        old_url = bot.get_webhook_info(timeout=10).url
        if old_url and old_url != url + "/webhook":
            raise RuntimeError("Unexpected webhook, refusing cutover")
        if args.action == "preflight":
            import quick_translate

            if not quick_translate.translate("bridge") or not quick_translate.translate("мост"):
                raise RuntimeError("Translation unavailable")
            import preview_media

            photo, media = preview_media.preview("bridge")
            if not photo or set(media) != {"Image", "Sound"}:
                raise RuntimeError("Incomplete preview")
            clip = preview_media.video(media["Image"], media["Sound"])
            print(
                "Preview ready: 1024x576 JPEG, Kokoro af MP3 and H.264/AAC MP4",
                len(media["Image"]),
                len(media["Sound"]),
                len(clip),
            )
            return
        if old_url and not bot.delete_webhook(drop_pending_updates=False, timeout=15):
            raise RuntimeError("Telegram rejected cutover")
        print("webhook" if old_url else "polling")
        return
    if not bot.set_webhook(url=url + "/webhook", secret_token=secret):
        raise RuntimeError("Telegram rejected webhook")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never put URLs with credentials into a public Actions log.
        raise SystemExit(f"Configuration failed ({type(exc).__name__})") from None
