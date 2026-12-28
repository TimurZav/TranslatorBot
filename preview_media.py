"""Generate preview files independently. A failed provider must not block translation."""

import io
import logging
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import requests
from imageio_ffmpeg import get_ffmpeg_exe
from PIL import Image, ImageOps

import cards

logger = logging.getLogger(__name__)


def pronounce(word):
    # Bound memory on the small polling host and release the model after each word.
    blob = subprocess.check_output(
        [sys.executable, str(Path(__file__).with_name("speech.py"))],
        input=word.encode(),
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    if not blob.startswith(b"ID3") or not 4000 <= len(blob) <= 1024 * 1024:
        raise ValueError("Invalid MP3")
    return blob


def jpeg(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "images.unsplash.com":
        raise ValueError("Untrusted photo URL")
    source = io.BytesIO()
    with requests.get(url, stream=True, timeout=7, allow_redirects=False) as response:
        if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith(
            "image/"
        ):
            raise ValueError("Invalid photo response")
        for chunk in response.iter_content(chunk_size=65536):
            if source.tell() + len(chunk) > 10 * 1024 * 1024:
                raise ValueError("Image too large")
            source.write(chunk)
    with Image.open(source) as image:
        if image.width < 600 or image.width * image.height > 40000000:
            raise ValueError("Invalid image dimensions")
        cropped = ImageOps.fit(ImageOps.exif_transpose(image).convert("RGB"), (1024, 576))
    output = io.BytesIO()
    cropped.save(output, format="JPEG", quality=87)
    return output.getvalue()


def video(image, sound):
    """Make a temporary, streamable Telegram MP4 without changing the Anki files."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "photo.jpg").write_bytes(image)
        (root / "word.mp3").write_bytes(sound)
        # Lead-in protects the first syllable. Keep short words on screen for two seconds.
        subprocess.run(
            [
                get_ffmpeg_exe(),
                "-nostdin",
                "-v",
                "error",
                "-loop",
                "1",
                "-framerate",
                "10",
                "-i",
                "photo.jpg",
                "-i",
                "word.mp3",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-preset",
                "veryfast",
                "-tune",
                "stillimage",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-af",
                "adelay=300:all=1,apad=pad_dur=0.25,apad=whole_dur=2",
                "-shortest",
                "-movflags",
                "+faststart",
                "preview.mp4",
            ],
            cwd=root,
            check=True,
            timeout=15,
            stderr=subprocess.PIPE,
        )
        clip = (root / "preview.mp4").read_bytes()
        if clip[4:8] != b"ftyp" or b"avc1" not in clip or b"mp4a" not in clip:
            raise ValueError("Invalid preview video")
        return clip


def preview(word):
    media = {}
    photo = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        speech = pool.submit(pronounce, word)
        try:
            candidate = cards.photo(word.removeprefix("to "))
            if candidate:
                media["Image"] = jpeg(candidate["url"])
                photo = candidate
        except (
            requests.RequestException,
            OSError,
            ValueError,
            KeyError,
            Image.DecompressionBombError,
        ) as exc:
            logger.warning("Photo unavailable (%s)", type(exc).__name__)
        try:
            media["Sound"] = speech.result()
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            logger.warning("Speech unavailable (%s)", type(exc).__name__)
    return photo, media
