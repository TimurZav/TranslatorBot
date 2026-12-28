"""One local timer tick. Uses system Python and the installed my-english skill."""

import base64
import fcntl
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import requests

import codex_card

sys.path.insert(0, str(Path.home() / ".codex/skills/my-english/scripts"))
import add
import anki_exit
import daily

LOG = logging.getLogger(__name__)
MAX_BATCH = 5


@contextmanager
def connection():
    if not os.getenv("TRANSLATOR_SSH_TARGET"):
        yield Queue()
        return
    with tempfile.TemporaryDirectory() as tmp:
        target = os.environ["TRANSLATOR_SSH_TARGET"]
        ssh = [
            "ssh",
            "-S",
            str(Path(tmp) / "control"),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=12",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=2",
            "-i",
            str(Path.home() / ".ssh/laptop-to-server-a"),
        ]
        subprocess.run(
            ssh + ["-fMN", "-L", "127.0.0.1:28765:127.0.0.1:18765", target], check=True, timeout=25
        )
        try:
            yield Queue(tunnel=True)
        finally:
            subprocess.run(ssh + ["-O", "exit", target], timeout=10, check=False)


class Queue:
    def __init__(self, tunnel=False):
        self.http = requests.Session()
        self.http.trust_env = False
        self.base = "http://127.0.0.1:28765" if tunnel else os.environ["TRANSLATOR_URL"].rstrip("/")
        token = os.environ.pop("ANKI_WORKER_TOKEN")
        if (not tunnel and not self.base.startswith("https://")) or len(token) < 32:
            raise ValueError("Check desktop queue settings")
        self.headers = {"Authorization": "Bearer " + token}

    def ready(self):
        # The existing deployment does not advertise support. Never send it a token.
        r = self.http.get(self.base + "/", timeout=12, allow_redirects=False)
        r.raise_for_status()
        return r.status_code == 200 and r.json().get("my_english") is True

    def post(self, action, data):
        r = self.http.post(
            self.base + "/anki/" + action,
            headers=self.headers,
            json=data,
            timeout=25,
            allow_redirects=False,
        )
        if action == "prepare" and r.status_code == 503:
            raise PhotoUnavailable("Photo pending")
        if r.status_code != 200:
            raise RuntimeError(f"Queue {action}: HTTP {r.status_code}")
        return r.json()

    def claim(self):
        return self.post("claim", {})["job"]

    def prepare(self, job, card):
        data = {"id": job["id"], "lease": job["lease"], "card": card}
        if job["payload"].get("examples_only"):
            data["examples_only"] = True
        return self.post("prepare", data)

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


def cached_media(job):
    from PIL import Image

    blobs = {}
    for key, encoded in job.get("media", {}).items():
        if key not in {"Image", "Sound"} or len(encoded) > 2 * 1024 * 1024:
            raise ValueError("Invalid media")
        blob = base64.b64decode(encoded, validate=True)
        if key == "Image":
            try:
                with Image.open(io.BytesIO(blob), formats=["JPEG"]) as image:
                    if image.size != (1024, 576):
                        raise ValueError("Invalid preview size")
                    image.load()
            except (OSError, Image.DecompressionBombError) as exc:
                raise ValueError("Invalid JPEG") from exc
        elif len(blob) < 4000 or not blob.startswith(b"ID3"):
            raise ValueError("Invalid pronunciation")
        blobs[key] = blob
    return blobs


def prepare_card(job, queue):
    payload = job["payload"]
    source = payload["draft"]
    draft = {"Word": source["Word"], "Russian": source["Russian"]}
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9 ’'.,!?/()-]{0,99}", draft["Word"]):
        raise ValueError("Invalid source word")
    if not isinstance(draft["Russian"], str) or len(draft["Russian"]) > 180:
        raise ValueError("Invalid translation")
    generated = payload.get("generated") or codex_card.generate(draft)
    return queue.prepare(job, generated)


def save(job, queue):
    payload = job["payload"]
    source = payload.get("draft") or payload["fields"]
    word = source["Word"]
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9 ’'.,!?/()-]{0,99}", word):
        raise ValueError("Invalid source word")
    check = add.check(word)
    if check["status"] == "duplicate":
        return "duplicate"
    normalized = add.key(word)
    variant = normalized[3:] if normalized.startswith("to ") else "to " + normalized
    if variant in check["related"]:
        return "duplicate"
    if "fields" not in payload:
        payload = prepare_card(job, queue)
    fields = payload["fields"]
    if fields["Word"] != word or (source.get("Russian") and fields["Russian"] != source["Russian"]):
        raise ValueError("Changed source text")
    validate(fields)
    media = cached_media(job)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "photo.jpg"
        if "Image" in media:
            path = None
        else:
            download(payload["photo"]["url"], path)
        daily.guard()
        if media:
            return add.add(fields, path, cached_media=media)["status"]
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
        started = False
        try:
            for index in range(MAX_BATCH):
                examples_only = job["payload"].get("examples_only")
                if not examples_only:
                    if not started:
                        launched = start()
                        started = True
                    daily.guard()
                marker = add.BASE / (".telegram-" + UUID(job["id"]).hex + ".json")
                try:
                    if examples_only:
                        prepare_card(job, queue)
                        result = "examples"
                    else:
                        result = save(job, queue)
                except (
                    PhotoUnavailable,
                    requests.RequestException,
                    codex_card.GenerationError,
                ) as exc:
                    LOG.warning("Retry job %s (%s)", job["id"], type(exc).__name__)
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
            if started:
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
        with connection() as queue:
            run(queue)
    except Exception as exc:  # noqa: BLE001 - never log API secrets or study material
        LOG.error("Queue check failed (%s). No forced sync or shutdown.", type(exc).__name__)
        sys.exit(1)
