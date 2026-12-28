"""GitHub Actions CD only. Send an allowlisted build context and private settings via SSH."""

import hashlib
import io
import os
import re
import subprocess
import tarfile
from pathlib import Path

from dotenv import dotenv_values

HOME = Path.home()
CONFIG = HOME / ".config/translatorbot"
FILES = (
    "Dockerfile .dockerignore requirements.txt compose.yaml anki_bot.py cards.py "
    "configure.py jobs.py main.py mochi_.py poller.py schema.sql deploy/server.sh"
).split()


def settings():
    values = {
        **dotenv_values(HOME / "PycharmWork/TranslatorBot/.env"),
        **dotenv_values(CONFIG / "server.env"),
        **dotenv_values(CONFIG / "production.env"),
    }
    names = (
        "TOKEN",
        "OPENAI_API_KEY",
        "UNSPLASH_ACCESS_KEY",
        "MOCHI_API_KEY",
        "ANKI_WORKER_TOKEN",
        "TELEGRAM_WEBHOOK_SECRET",
        "WEBHOOK_URL",
    )
    app = {k: values[k] for k in names}
    password = values["PG_PASSWORD"]
    code = (CONFIG / "pair.txt").read_text().strip().removeprefix("/pair ")
    if len(code) < 24 or not re.fullmatch("[a-f0-9]{64}", password):
        raise SystemExit("Incorrect release configuration")
    app.update(
        BOT_MODE="polling",
        PAIR_SHA256=hashlib.sha256(code.encode()).hexdigest(),
        DATABASE_URL=f"postgresql://translator:{password}@db:5432/translator",
    )
    if any(not v or not re.fullmatch(r"[a-zA-Z0-9_:@./-]+", v) for v in app.values()):
        raise SystemExit("Unexpected release setting")
    return {
        "app.env": "".join(f"{k}={v}\n" for k, v in app.items()),
        "db.env": f"POSTGRES_USER=translator\nPOSTGRES_DB=translator\nPOSTGRES_PASSWORD={password}\n",
    }


def main():
    sha = os.environ["GITHUB_SHA"]
    if (
        os.getenv("GITHUB_ACTIONS") != "true"
        or not re.fullmatch("[a-f0-9]{40}", sha)
        or not os.environ["GITHUB_REF"].startswith("refs/tags/release-")
    ):
        raise SystemExit("Expected release workflow")
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        for name in FILES:
            archive.add(name)
        for name, value in settings().items():
            file = tarfile.TarInfo(name)
            file.size = len(value.encode())
            file.mode = 0o600
            archive.addfile(file, io.BytesIO(value.encode()))
    ssh = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=15",
        "-i",
        str(HOME / ".ssh/laptop-to-server-a"),
        (CONFIG / "target").read_text().strip(),
    ]
    subprocess.run(
        ssh
        + [
            f"set -eu; umask 077; mkdir -p /opt/translatorbot/{sha}; "
            f"cd /opt/translatorbot/{sha}; tar -xf -; RELEASE={sha} bash deploy/server.sh"
        ],
        input=payload.getvalue(),
        check=True,
    )


if __name__ == "__main__":
    main()
