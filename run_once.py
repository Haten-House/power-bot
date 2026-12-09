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
import html
import logging
import os
import time
from datetime import datetime, timedelta

os.makedirs("state", exist_ok=True)
os.environ.setdefault("DB_PATH", "state/bot.db")

from telegram import Update  # noqa: E402
from telegram.error import TelegramError  # noqa: E402
from telegram.ext import PicklePersistence  # noqa: E402

import bot  # noqa: E402

log = logging.getLogger("run_once")
RUN_SECONDS = int(float(os.environ.get("RUN_MINUTES", "8")) * 60)
MAX_PARALLEL = 20  # скільки людей бот обслуговує одночасно
GAP_ALERT_MIN = 15  # перерва в роботі довша за це — повідомити власника


async def guarded(coro, name: str, tg_bot=None) -> None:
    """Помилка у фоновому завданні не повинна зупиняти бота — лише сповістити власника."""
    try:
        await coro
    except Exception as e:
        log.exception("Помилка у %s", name)
        if tg_bot is not None:
            await bot.alert_admin(tg_bot, f"⚠️ <b>Помилка в боті</b> ({name}):\n"
                                          f"<code>{html.escape(type(e).__name__ + ': ' + str(e))[:300]}</code>",
                                  key=f"err_{name}", every_min=60)


async def startup_checks(tg_bot) -> None:
    """На старті: чи не було довгої перерви і чи не відновлювали базу з резервної копії."""
    now = datetime.now(bot.TZ)
    last = db_meta("heartbeat")
    if last:
        prev = datetime.fromisoformat(last)
        if now - prev > timedelta(minutes=GAP_ALERT_MIN):
            await bot.alert_admin(tg_bot, f"⚠️ <b>Бот не працював</b> з {prev.strftime('%d.%m %H:%M')} "
                                          f"до {now.strftime('%H:%M')} "
                                          f"({bot.fmt_dur(bot.minutes_between(prev, now))}). Зараз знову працює.")
    if os.environ.get("RESTORED") == "1":
        await bot.alert_admin(tg_bot, "♻️ <b>Кеш GitHub зник — базу відновлено з резервної копії.</b>\n"
                                      f"Адрес у базі: {len(bot.db.active_subs())}. Перевірте, чи все на місці.")


def db_meta(key: str) -> str:
    return bot.db.meta_get(key)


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
        await startup_checks(app.bot)
        next_remind = 0.0
        next_poll = 0.0
        poll_task = remind_task = None
        chat_tasks: dict = {}  # останнє завдання кожного чату
        slots = asyncio.Semaphore(MAX_PARALLEL)

        async def handle(u, prev):
            # різні люди обробляються одночасно, а повідомлення однієї людини — строго по черзі
            if prev is not None:
                await asyncio.gather(prev, return_exceptions=True)
            async with slots:
                try:
                    await app.process_update(u)
                except Exception:  # помилка однієї людини не зупиняє інших
                    log.exception("process_update")
        while time.monotonic() < deadline:
            now = time.monotonic()
            # перевірка сайту й нагадування йдуть у фоні — бот тим часом відповідає на повідомлення
            if now >= next_poll and (poll_task is None or poll_task.done()):
                poll_task = asyncio.create_task(guarded(bot.poll_job(ctx), "poll_job", app.bot))
                next_poll = now + bot.CHECK_INTERVAL_MIN * 60
            if now >= next_remind and (remind_task is None or remind_task.done()):
                remind_task = asyncio.create_task(guarded(bot.remind_job(ctx), "remind_job", app.bot))
                next_remind = now + 60
                bot.db.meta_set("heartbeat", datetime.now(bot.TZ).isoformat())  # «бот живий»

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
                chat = getattr(u, "effective_chat", None)
                cid = chat.id if chat else 0
                chat_tasks[cid] = asyncio.create_task(handle(u, chat_tasks.get(cid)))
            for cid in [c for c, t in chat_tasks.items() if t.done()]:
                del chat_tasks[cid]
            if updates:
                await app.update_persistence()

        # даємо фоновим завданням (напр. розсилці) завершитися, перш ніж зберегти стан
        if hasattr(bot, "stop_backlog"):
            bot.stop_backlog()  # фонова розсилка продовжиться в наступному запуску
        if chat_tasks:  # спершу дати відповіді всім, хто встиг написати
            await asyncio.wait(list(chat_tasks.values()), timeout=120)
        pending = [t for t in (poll_task, remind_task, *bot.BG_TASKS) if t and not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=600)
        if offset is not None:  # підтверджуємо Telegram, що все оброблено
            await app.bot.get_updates(offset=offset, timeout=0)
        await app.update_persistence()
    await bot.api.close()
    log.info("Запуск завершено")


if __name__ == "__main__":
    asyncio.run(main())
