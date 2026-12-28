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
    parser.add_argument("action", choices=["schema", "webhook"])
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
    if not TeleBot(os.environ["TOKEN"]).set_webhook(url=url + "/webhook", secret_token=secret):
        raise RuntimeError("Telegram rejected webhook")


if __name__ == "__main__":
    main()
