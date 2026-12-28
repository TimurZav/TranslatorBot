"""No Telegram, model, or Anki traffic. DB tests require a disposable local database."""

import base64
import copy
import hashlib
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient

import cards
import anki_bot
import jobs
import quick_translate
import preview_media

# CI never needs tokens or a real .env.
with patch.dict(os.environ, {"TOKEN": "12345:dummy"}):
    import main

OWNER = 16123
ENV = {
    "ANKI_OWNER_ID": str(OWNER),
    "ANKI_WORKER_TOKEN": "b" * 40,
    "DATABASE_URL": "postgresql://test.invalid/db",
    "TELEGRAM_WEBHOOK_SECRET": "a" * 40,
}
SECRET = {"X-Telegram-Bot-Api-Secret-Token": ENV["TELEGRAM_WEBHOOK_SECRET"]}
AUTH = {"Authorization": "Bearer " + ENV["ANKI_WORKER_TOKEN"]}
PHOTO = {
    "url": "https://images.unsplash.com/photo-example",
    "author": "Artist",
    "profile": "https://unsplash.com/@artist",
    "download": "https://api.unsplash.com/photos/xyz/download",
}
CARD = cards.Card(
    Word="bridge",
    Russian="мост",
    POS="noun",
    IPA="/brɪdʒ/",
    Meaning="A structure connecting two sides of a gap.",
    Example1="We walked across the **bridge** just before sunset.",
    Translation1="Мы перешли мост перед самым закатом.",
    Example2="The new service acts as a **bridge** between two systems.",
    Translation2="Новый сервис служит мостом между двумя системами.",
    Phrases=[
        {"english": x, "russian": y}
        for x, y in [
            ("cross a bridge", "перейти мост"),
            ("stone bridge", "каменный мост"),
            ("build a bridge", "построить мост"),
            ("railway bridge", "железнодорожный мост"),
        ]
    ],
    Color="provider",
    photo_query="stone bridge",
)
USER = {"id": OWNER, "is_bot": False, "first_name": "Test"}
MESSAGE = {
    "message_id": 11,
    "chat": {"id": OWNER, "type": "private"},
    "date": 12345,
    "from": USER,
    "text": "bridge",
}


def click(data, user=USER, photo=False):
    message = dict(MESSAGE, message_id=15)
    if photo:
        message["photo"] = [{"file_id": "f", "file_unique_id": "u", "width": 1024, "height": 576}]
        message.pop("text")

    return {
        "callback_query": {
            "id": "42",
            "from": user,
            "chat_instance": "50",
            "data": data,
            "message": message,
        }
    }


class BotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))
        self.bot = self.enterContext(patch.object(main, "bot"))
        self.enterContext(patch.object(main.app.state, "bot", self.bot))
        self.client = TestClient(main.app)

    def test_denies_forged_webhooks_and_unauthenticated_workers(self):
        self.assertEqual(
            self.client.post("/webhook", json=click("anki:" + "a" * 32)).status_code, 403
        )
        self.assertEqual(self.client.post("/anki/claim").status_code, 403)
        self.assertEqual(self.client.post("/anki/claim", headers=SECRET).status_code, 403)
        self.assertEqual(self.client.get("/set-webhook").status_code, 404)

    def test_id_before_enabling_queue(self):
        os.environ["ANKI_OWNER_ID"] = ""
        self.assertFalse(self.client.get("/").json()["my_english"])
        self.client.post("/webhook", headers=SECRET, json={"message": dict(MESSAGE, text="/id")})
        self.assertIn(str(OWNER), self.bot.reply_to.call_args.args[1])

    @patch.object(jobs, "enqueue")
    def test_reject_other_user_or_chat(self, enqueue):
        foreign = click("anki:" + "1" * 32, dict(USER, id=199))
        group = click("anki:" + "1" * 32)
        group["callback_query"]["message"]["chat"] = {"id": -111, "type": "group"}
        for update in (foreign, group, click("anki:invalid")):
            self.client.post("/webhook", headers=SECRET, json=update)
        enqueue.assert_not_called()

    def test_long_caption_keeps_examples_and_add_button(self):
        card = CARD.model_dump()
        card.update(
            Translation1="да" * 130,
            Translation2="нет" * 90,
            Meaning="M" * 230,
            Example1="**bridge** " + "a" * 180,
            Example2="**bridge** " + "b" * 180,
        )
        row = {
            "payload": {"generated": card, "caption": True},
            "message_id": 15,
            "status": "preview",
        }
        anki_bot.show_card(self.bot, OWNER, row, "a" * 32)
        self.bot.edit_message_caption.assert_not_called()
        self.assertIn(card["Translation2"], self.bot.send_message.call_args.args[1])
        button = self.bot.edit_message_reply_markup.call_args.kwargs["reply_markup"].keyboard[0][0]
        self.assertEqual(button.callback_data, "anki:" + "a" * 32)

    def test_explicit_translation(self):
        draft, _ = quick_translate.draft("whisk — венчик")
        self.assertEqual(draft, {"Word": "whisk", "Russian": "венчик"})

    @patch.object(cards, "photo", side_effect=TimeoutError)
    @patch.object(preview_media, "pronounce", return_value=b"sound")
    def test_photo_error_preserves_sound(self, *_):
        self.assertEqual(preview_media.preview("bridge"), (None, {"Sound": b"sound"}))

    @patch.object(cards, "photo", return_value=PHOTO)
    @patch.object(preview_media, "jpeg", return_value=b"image")
    @patch.object(preview_media, "pronounce", side_effect=ValueError)
    def test_audio_error_preserves_image(self, *_):
        self.assertEqual(preview_media.preview("bridge"), (PHOTO, {"Image": b"image"}))

    def test_bad_card(self):
        with self.assertRaises(ValueError):
            cards.Card(**{**CARD.model_dump(), "Example2": "No target here."})


DB = os.getenv("TEST_DATABASE_URL", "")


@unittest.skipUnless(DB, "Requires local TEST_DATABASE_URL")
class Integration(unittest.TestCase):
    def setUp(self):
        self.assertIn(urlsplit(DB).hostname, ("localhost", "127.0.0.1"))
        schema = "test_" + uuid4().hex
        self.enterContext(
            patch.dict(
                os.environ, {**ENV, "DATABASE_URL": DB, "PGOPTIONS": f"-c search_path={schema}"}
            )
        )
        with jobs.connect() as db:
            db.execute(f"CREATE SCHEMA {schema}")
            db.execute(Path(__file__).with_name("schema.sql").read_text())
        self.addCleanup(self.drop, schema)

    def drop(self, schema):
        with jobs.connect() as db:
            db.execute(f"DROP SCHEMA {schema} CASCADE")

    def test_single_owner_polling(self):
        env = {
            "BOT_MODE": "polling",
            "ANKI_OWNER_ID": "",
            "PAIR_SHA256": hashlib.sha256(b"example-code").hexdigest(),
        }
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch.object(main, "bot"))
        client = TestClient(main.app)

        def pair(user, code):
            msg = dict(MESSAGE, text="/pair " + code, chat={"id": user, "type": "private"})
            msg["from"] = dict(USER, id=user)
            main.process_update(
                main.telebot.types.Update.de_json({"message": msg, "update_id": 100})
            )

        self.assertEqual(client.post("/webhook", headers=SECRET, json={}).status_code, 404)
        pair(OWNER, "bad")
        self.assertIsNone(jobs.linked_owner())
        pair(OWNER, "example-code")
        pair(OWNER + 1, "example-code")
        self.assertEqual(jobs.linked_owner(), OWNER)
        self.assertTrue(client.get("/").json()["my_english"])

    def test_delivery(self):
        self.enterContext(patch.object(preview_media, "preview", return_value=(None, {})))
        bot = self.enterContext(patch.object(main, "bot"))
        self.enterContext(patch.object(main.app.state, "bot", bot))
        self.enterContext(patch.object(quick_translate, "translate", return_value="мост"))
        self.enterContext(patch.object(cards, "photo", return_value=PHOTO))
        track = self.enterContext(patch.object(cards, "track_download"))
        client = TestClient(main.app)

        def post(data):
            self.assertEqual(client.post("/webhook", headers=SECRET, json=data).status_code, 200)

        post({"message": copy.deepcopy(MESSAGE)})
        data = bot.reply_to.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data
        self.assertLessEqual(len(data.encode()), 64)
        self.assertIsNone(jobs.claim(OWNER))
        for _ in range(2):
            post(click(data))
        job = client.post("/anki/claim", headers=AUTH).json()["job"]
        self.assertEqual(job["payload"]["draft"], {"Word": "bridge", "Russian": ""})
        self.assertFalse(cards.photo.called)
        request = {"id": job["id"], "lease": job["lease"], "card": CARD.model_dump()}
        invalid = {**request, "lease": str(uuid4())}
        self.assertEqual(client.post("/anki/prepare", headers=AUTH, json=invalid).status_code, 409)
        self.assertFalse(cards.photo.called)
        prepared = client.post("/anki/prepare", headers=AUTH, json=request).json()
        self.assertEqual(prepared["fields"], CARD.fields())
        self.assertIsNone(jobs.claim(OWNER))
        ack = {"id": job["id"], "lease": job["lease"], "result": "added"}
        self.assertEqual(
            client.post("/anki/complete", headers=AUTH, json=ack).json()["status"], "added"
        )
        self.assertEqual(client.post("/anki/complete", headers=AUTH, json=ack).status_code, 409)
        track.assert_called_once()
        bot.edit_message_text.assert_called_once()
        post(click(data))
        self.assertIsNone(jobs.claim(OWNER))

    def test_media_examples_then_add(self):
        bot = self.enterContext(patch.object(main, "bot"))
        self.enterContext(patch.object(main.app.state, "bot", bot))
        self.enterContext(patch.object(quick_translate, "translate", return_value="мост"))
        photo = self.enterContext(patch.object(cards, "photo", return_value=PHOTO))
        track = self.enterContext(patch.object(cards, "track_download"))
        self.enterContext(patch.object(preview_media, "jpeg", return_value=b"previewJPEG"))
        self.enterContext(patch.object(preview_media, "pronounce", return_value=b"previewMP3"))
        client = TestClient(main.app)

        def post(data):
            self.assertEqual(client.post("/webhook", headers=SECRET, json=data).status_code, 200)

        post({"message": copy.deepcopy(MESSAGE)})
        bot.send_photo.assert_called_once()
        bot.send_audio.assert_called_once()
        buttons = bot.send_photo.call_args.kwargs["reply_markup"].keyboard
        add, examples = buttons[0][0].callback_data, buttons[1][0].callback_data
        self.assertIn("Показать примеры", buttons[1][0].text)
        self.assertIsNone(jobs.claim(OWNER))
        for _ in range(2):
            post(click(examples, photo=True))
        job = client.post("/anki/claim", headers=AUTH).json()["job"]
        self.assertTrue(job["payload"]["examples_only"])
        self.assertNotIn("media", job)
        ticket = {k: job[k] for k in ("id", "lease")}
        data = {**ticket, "card": CARD.model_dump(), "examples_only": True}
        self.assertNotIn("fields", client.post("/anki/prepare", headers=AUTH, json=data).json())
        ack = {**ticket, "result": "examples"}
        self.assertEqual(
            client.post("/anki/complete", headers=AUTH, json=ack).json()["status"], "preview"
        )
        caption = bot.edit_message_caption.call_args
        self.assertIn(CARD.Translation1, caption.args[0])
        self.assertIn(CARD.Translation2, caption.args[0])
        self.assertEqual(caption.kwargs["reply_markup"].keyboard[0][0].callback_data, add)
        post(click(examples, photo=True))
        self.assertIsNone(jobs.claim(OWNER))
        post(click(add, photo=True))
        job = client.post("/anki/claim", headers=AUTH).json()["job"]
        self.assertFalse(job["payload"]["examples_only"])
        self.assertEqual(job["payload"]["generated"], CARD.model_dump())
        for field, send in (("Image", bot.send_photo), ("Sound", bot.send_audio)):
            self.assertEqual(
                base64.b64decode(job["media"][field]), send.call_args.args[1].getvalue()
            )
        ticket = {k: job[k] for k in ("id", "lease")}
        data = {**ticket, "card": job["payload"]["generated"]}
        prepared = client.post("/anki/prepare", headers=AUTH, json=data).json()
        self.assertEqual(prepared["fields"], CARD.fields())
        self.assertEqual(prepared["photo"], PHOTO)
        ack = {**ticket, "result": "added"}
        self.assertEqual(
            client.post("/anki/complete", headers=AUTH, json=ack).json()["status"], "added"
        )
        photo.assert_called_once_with("bridge")
        track.assert_called_once()
        self.assertEqual(bot.edit_message_caption.call_count, 2)

    def test_add_while_examples_in_progress(self):
        j = jobs.preview(OWNER, 11, {"draft": {"Word": "bridge", "Russian": ""}})
        self.assertEqual(jobs.enqueue(OWNER, j, 55, True), "examples")
        job = jobs.claim(OWNER)
        self.assertTrue(job["payload"]["examples_only"])
        self.assertEqual(jobs.enqueue(OWNER, j, 55), "queued")
        self.assertEqual(jobs.enqueue(OWNER, j, 55, True), "queued")
        jobs.save_generated(OWNER, j, job["lease"], CARD.model_dump())
        self.assertEqual(jobs.complete(OWNER, j, job["lease"], "examples")["status"], "queued")
        adding = jobs.claim(OWNER)
        self.assertFalse(adding["payload"].get("examples_only"))
        self.assertEqual(adding["payload"]["generated"], CARD.model_dump())
        self.assertIsNone(jobs.claim(OWNER))

    def test_concurrent_claim_and_recovery(self):
        j = jobs.preview(OWNER, 11, {"fields": CARD.fields(), "photo": PHOTO})
        self.assertIsNone(jobs.preview(OWNER, 11, {"fields": CARD.fields(), "photo": PHOTO}))
        self.assertIsNone(jobs.enqueue(999, j, 12))
        jobs.enqueue(OWNER, j, 12)
        with ThreadPoolExecutor(4) as pool:
            acquired = [x for x in pool.map(jobs.claim, [OWNER] * 4) if x]
        self.assertEqual(len(acquired), 1)
        with jobs.connect() as db:
            db.execute("UPDATE my_english_jobs SET available_at=now()")
        lease = jobs.claim(OWNER)["lease"]
        self.assertIsNone(jobs.complete(OWNER, j, acquired[0]["lease"], "added"))
        self.assertEqual(jobs.complete(OWNER, j, lease, "retry")["status"], "queued")
        self.assertIsNone(jobs.claim(OWNER))


if __name__ == "__main__":
    unittest.main()
