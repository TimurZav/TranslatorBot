"""One Telegram consumer. Webhook cutover is explicit, never on a restart."""

import logging
import time
from pathlib import Path

from main import bot, process_update

log = logging.getLogger(__name__)


def poll():
    offset = None
    while True:
        try:
            updates = bot.get_updates(
                offset=offset,
                timeout=30,
                long_polling_timeout=20,
                allowed_updates=["message", "callback_query"],
            )
        except Exception as exc:  # noqa: BLE001 - avoid exposing token-bearing URLs
            log.warning("Polling interrupted (%s)", type(exc).__name__)
            time.sleep(5)
            continue
        Path("/tmp/telegram-ready").touch()
        for update in updates:
            try:
                process_update(update)
            except Exception as exc:  # noqa: BLE001 - one bad update must not block the rest
                log.error("Update %s failed (%s)", update.update_id, type(exc).__name__)
            offset = update.update_id + 1


if __name__ == "__main__":
    poll()
