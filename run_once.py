"""Режим для GitHub Actions: бот працює RUN_MINUTES хвилин і завершується.

GitHub запускає його за розкладом (див. .github/workflows/bot.yml).
За один запуск бот:
  • відповідає на повідомлення, що прийшли, поки він «спав», і далі слухає чат;
  • перевіряє графік на сайті (на початку і кожні CHECK_INTERVAL_MIN хв);
  • щохвилини перевіряє, чи не час надіслати нагадування.
Стан (користувачі, графіки, незавершені діалоги) лежить у папці state/,
яку workflow зберігає між запусками в кеші GitHub (не в публічному репозиторії).
"""
import asyncio
import logging
import os
import time

os.makedirs("state", exist_ok=True)
os.environ.setdefault("DB_PATH", "state/bot.db")

from telegram import Update  # noqa: E402
from telegram.error import TelegramError  # noqa: E402
from telegram.ext import PicklePersistence  # noqa: E402

import bot  # noqa: E402

log = logging.getLogger("run_once")
RUN_SECONDS = int(float(os.environ.get("RUN_MINUTES", "8")) * 60)


async def guarded(coro, name: str) -> None:
    """Помилка у фоновому завданні не повинна зупиняти бота."""
    try:
        await coro
    except Exception:
        log.exception("Помилка у %s", name)


class JobCtx:
    """Мінімальний контекст для poll_job/remind_job (їм потрібен лише .bot)."""

    def __init__(self, b):
        self.bot = b


async def main() -> None:
    app = bot.build_app(PicklePersistence("state/conversations.pickle"))
    deadline = time.monotonic() + RUN_SECONDS
    offset = None
    async with app:  # initialize: завантажує збережені діалоги
        await app.bot.delete_webhook(drop_pending_updates=False)
        ctx = JobCtx(app.bot)
        next_remind = 0.0
        next_poll = 0.0
        poll_task = remind_task = None
        while time.monotonic() < deadline:
            now = time.monotonic()
            # перевірка сайту й нагадування йдуть у фоні — бот тим часом відповідає на повідомлення
            if now >= next_poll and (poll_task is None or poll_task.done()):
                poll_task = asyncio.create_task(guarded(bot.poll_job(ctx), "poll_job"))
                next_poll = now + bot.CHECK_INTERVAL_MIN * 60
            if now >= next_remind and (remind_task is None or remind_task.done()):
                remind_task = asyncio.create_task(guarded(bot.remind_job(ctx), "remind_job"))
                next_remind = now + 60

            wait = int(min(next_remind, next_poll, deadline) - time.monotonic())
            wait = max(1, min(25, wait))
            try:
                updates = await app.bot.get_updates(
                    offset=offset, timeout=wait, allowed_updates=Update.ALL_TYPES
                )
            except TelegramError as e:
                log.warning("get_updates: %s", e)
                await asyncio.sleep(3)
                continue
            for u in updates:
                offset = u.update_id + 1
                await app.process_update(u)
            if updates:
                await app.update_persistence()

        # даємо фоновим завданням (напр. розсилці) завершитися, перш ніж зберегти стан
        pending = [t for t in (poll_task, remind_task) if t and not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=600)
        if offset is not None:  # підтверджуємо Telegram, що все оброблено
            await app.bot.get_updates(offset=offset, timeout=0)
        await app.update_persistence()
    await bot.api.close()
    log.info("Запуск завершено")


if __name__ == "__main__":
    asyncio.run(main())
