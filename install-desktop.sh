#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")"
if [ "$PWD" != "$HOME/PycharmWork/TranslatorBot" ]; then
    echo "Expected checkout in ~/PycharmWork/TranslatorBot" >&2
    exit 1
fi
/usr/bin/python3 -B -c "import desktop, PIL, dbus, Xlib"
config="$HOME/.config/translatorbot"
units="$HOME/.config/systemd/user"
mkdir -p "$config" "$units"
if [ ! -e "$config/worker.env" ]; then
    /usr/bin/python3 - "$config" <<'PY'
from pathlib import Path
import secrets, sys
config = Path(sys.argv[1])
token = secrets.token_urlsafe(36)
with (config / "server.env").open("x") as f:
    f.write(f"ANKI_WORKER_TOKEN={token}\n")
    f.write(f"TELEGRAM_WEBHOOK_SECRET={secrets.token_urlsafe(36)}\n")
    f.write("WEBHOOK_URL=https://translator-bot-bice.vercel.app\n")
with (config / "worker.env").open("x") as f:
    f.write("TRANSLATOR_URL=https://translator-bot-bice.vercel.app\n")
    f.write(f"ANKI_WORKER_TOKEN={token}\n")
PY
fi
install -m 644 systemd/translatorbot-anki.service systemd/translatorbot-anki.timer "$units/"
systemctl --user daemon-reload
systemctl --user enable --now translatorbot-anki.timer
systemctl --user list-timers translatorbot-anki.timer
