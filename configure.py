"""Explicit setup actions for the deployment pipeline, never run on import."""

import argparse
import os
import re
from pathlib import Path

import requests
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
            for endpoint, auth in [
                (
                    "https://api.openai.com/v1/models/gpt-4o",
                    "Bearer " + os.environ["OPENAI_API_KEY"],
                ),
                (
                    "https://api.unsplash.com/search/photos?query=bridge&per_page=1",
                    "Client-ID " + os.environ["UNSPLASH_ACCESS_KEY"],
                ),
            ]:
                requests.get(
                    endpoint, headers={"Authorization": auth}, timeout=15
                ).raise_for_status()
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
