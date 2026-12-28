"""One local timer tick. Uses system Python and the installed my-english skill."""

import fcntl
import json
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import requests

sys.path.insert(0, str(Path.home() / ".codex/skills/my-english/scripts"))
import add
import anki_exit
import daily

LOG = logging.getLogger(__name__)
MAX_BATCH = 5


class Queue:
    def __init__(self):
        self.base = os.environ["TRANSLATOR_URL"].rstrip("/")
        token = os.environ.pop("ANKI_WORKER_TOKEN")
        if not self.base.startswith("https://") or len(token) < 32:
            raise ValueError("Check desktop queue settings")
        self.headers = {"Authorization": "Bearer " + token}

    def ready(self):
        # The existing deployment does not advertise support. Never send it a token.
        r = requests.get(self.base + "/", timeout=12, allow_redirects=False)
        r.raise_for_status()
        return r.status_code == 200 and r.json().get("my_english") is True

    def post(self, action, data):
        r = requests.post(
            self.base + "/anki/" + action,
            headers=self.headers,
            json=data,
            timeout=25,
            allow_redirects=False,
        )
        if r.status_code != 200:
            raise RuntimeError(f"Queue {action}: HTTP {r.status_code}")
        return r.json()

    def claim(self):
        return self.post("claim", {})["job"]

    def complete(self, job, result):
        return self.post("complete", {"id": job["id"], "lease": job["lease"], "result": result})


class PhotoUnavailable(Exception):
    """Retry this item independently from other words in the batch."""


def download(url, path):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "images.unsplash.com":
        raise ValueError("Untrusted photo URL")
    with requests.get(url, stream=True, timeout=15, allow_redirects=False) as response:
        if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith(
            "image/"
        ):
            raise PhotoUnavailable("Image unavailable")
        with path.open("wb") as file:
            for chunk in response.iter_content(chunk_size=65536):
                if file.tell() + len(chunk) > 10 * 1024 * 1024:
                    raise ValueError("Image too large")
                file.write(chunk)


def sync():
    daily.guard()
    add.api("sync")
    time.sleep(3)
    daily.guard()


def start():
    launched = daily.ensure_anki()
    daily.guard()
    if launched:
        for attempt in range(10):
            try:
                anki_exit.remember()
                break
            except Exception:  # noqa: BLE001 - optional D-Bus/X11 window detection
                if attempt == 9:
                    LOG.warning("No verified window, leaving Anki open")
                else:
                    time.sleep(1)
    sync()
    return launched


def validate(fields):
    if len(json.dumps(fields, ensure_ascii=False)) > 5000:
        raise ValueError("Oversized card")
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9 ’'.,!?/()-]{0,99}", fields["Word"]):
        raise ValueError("Invalid headword")
    if re.search(r"\[sound:|\[anki:|\[\[tts", json.dumps(fields), re.IGNORECASE):
        raise ValueError("Unexpected embedded media")
    add.prepare(fields)


def save(job):
    payload = job["payload"]
    fields = payload["fields"]
    validate(fields)
    word = fields["Word"]
    check = add.check(word)
    if check["status"] == "duplicate":
        return "duplicate"
    normalized = add.key(word)
    variant = normalized[3:] if normalized.startswith("to ") else "to " + normalized
    if variant in check["related"]:
        return "duplicate"
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "photo.jpg"
        download(payload["photo"]["url"], path)
        daily.guard()
        return add.add(fields, path)["status"]


def run(queue):
    if not queue.ready():
        LOG.info("Queue not enabled on bot yet")
        return
    with (add.BASE / ".my-english.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if anki_exit.STATE.exists():
            # The daily automation may be composing drafts between start and finish.
            age = time.time() - anki_exit.STATE.stat().st_mtime
            if age < 7200:
                return
        job = queue.claim()
        if job is None:
            LOG.info("Queue empty")
            return
        # A standalone process and separate state keep the daily close token intact.
        anki_exit.STATE = add.BASE / ".telegram-anki-owner.json"
        anki_exit.STATE.unlink(missing_ok=True)
        results = []
        launched = False
        try:
            launched = start()
            for index in range(MAX_BATCH):
                daily.guard()
                marker = add.BASE / (".telegram-" + UUID(job["id"]).hex + ".json")
                try:
                    result = save(job)
                except (PhotoUnavailable, requests.RequestException):
                    result = "retry"
                except (ValueError, KeyError, TypeError):
                    result = "failed"
                # If sync or acknowledgement failed, retry only the confirmation.
                if result == "added":
                    marker.write_text("added")
                elif result == "duplicate" and marker.exists():
                    result = "added"
                results.append((job, result, marker))
                job = None
                if index + 1 == MAX_BATCH:
                    break
                job = queue.claim()
                if not job:
                    break
            sync()
        except Exception:
            # Never claim success on uncertain writes. Expired leases recover lost replies.
            for pending in [j for j, _, _ in results] + ([job] if job else []):
                queue.complete(pending, "retry")
            raise
        for saved, status, marker in results:
            queue.complete(saved, status)
            marker.unlink(missing_ok=True)
            LOG.info("Job %s %s", saved["id"], status)
        if launched and anki_exit.STATE.exists():
            try:
                LOG.info("Anki: %s", anki_exit.finish())
            except (ValueError, OSError):
                LOG.info("Window changed, leaving Anki open")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        run(Queue())
    except Exception as exc:  # noqa: BLE001 - never log API secrets or study material
        LOG.error("Queue check failed (%s). No forced sync or shutdown.", type(exc).__name__)
        sys.exit(1)
