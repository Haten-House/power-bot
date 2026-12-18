"""Telegram-бот: сповіщення про відключення світла за графіком Тернопільобленерго.

Запуск:  python bot.py   (токен бота — у файлі .env, див. README)

Код розкладено по файлах:
  common.py   — налаштування, база, API сайту, кнопки, надсилання повідомлень;
  views.py    — графік для адреси, екрани «Адреси» й «Налаштування», планові/аварійні відключення;
  jobs.py     — фонові завдання: перевірка сайту, розсилка змін, нагадування, ранкове зведення;
  handlers.py — відповіді на повідомлення й кнопки: введення адреси, меню, оголошення, групи;
  bot.py      — збирає все разом (build_app) і запускає бота.
"""
import os

from telegram import Update
from telegram.ext import (Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ConversationHandler,
                          MessageHandler, filters)

from common import (BOT_TOKEN, BTN_ADDRESS, BTN_BROADCAST, BTN_MUTE, BTN_SCHEDULE, BTN_UNMUTE,
                    CHECK_INTERVAL_MIN, CITY, DB_PATH, HOUSE, OLD_ADDRESS, OLD_MUTE, OLD_UNMUTE,
                    REMIND_BEFORE_MIN, SETTINGS_TEXTS, STREET, api, log)
from jobs import poll_job, remind_job
from handlers import (BC_CONFIRM, BC_WAIT, bc_cancel, bc_confirm, bc_got, bc_start, cancel, cancel_to_menu,
                      back_to_address, got_city, got_house, got_street, group_add, group_button, group_menu, help_cmd, mute,
                      on_button, on_error, on_migrate, on_my_member, pick_group, picked_city, picked_group,
                      picked_house, picked_street,
                      settings_cmd, share_cmd, show_addresses, show_schedule, start, start_new, stats_cmd,
                      unmute)

# Усе з модулів доступне і як bot.<ім'я> — на це розраховують run_once.py і тести.
from common import *  # noqa: E402,F401,F403
from views import *  # noqa: E402,F401,F403
from jobs import *  # noqa: E402,F401,F403
from handlers import *  # noqa: E402,F401,F403
from common import _SEND_GAP  # noqa: E402,F401
from jobs import _BACKLOG, _MORNING, _URGENT_ACTIVE  # noqa: E402,F401


async def post_shutdown(app: Application) -> None:
    await api.close()


def build_app(persistence=None) -> Application:
    """Створює бота з усіма обробниками (без фонових завдань)."""
    if not BOT_TOKEN:
        raise SystemExit("Вкажіть BOT_TOKEN у файлі .env або в GitHub Secrets (див. README).")
    builder = Application.builder().token(BOT_TOKEN).post_shutdown(post_shutdown)
    if persistence is not None:
        builder = builder.persistence(persistence)
    app = builder.build()

    text = filters.TEXT & ~filters.COMMAND
    menu = filters.Text([BTN_SCHEDULE, BTN_ADDRESS, BTN_MUTE, BTN_UNMUTE, BTN_BROADCAST, *SETTINGS_TEXTS,
                         OLD_ADDRESS, OLD_MUTE, OLD_UNMUTE])
    bc_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Text([BTN_BROADCAST]), bc_start)],
        states={
            BC_WAIT: [MessageHandler(~filters.COMMAND & ~menu, bc_got)],
            BC_CONFIRM: [CallbackQueryHandler(bc_confirm, pattern=r"^bc:(yes|no)$")],
        },
        fallbacks=[CommandHandler("cancel", bc_cancel), MessageHandler(menu, bc_cancel)],
        allow_reentry=True,
        name="broadcast",
        persistent=persistence is not None,
    )
    app.add_handler(bc_conv)
    # у групах і каналах: бота додали/видалили; команди налаштування ведуть у приватний чат
    app.add_handler(ChatMemberHandler(on_my_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_migrate))
    app.add_handler(CommandHandler(["start", "address", "settings", "night", "stop", "resume", "help"],
                                   group_menu, filters=filters.ChatType.GROUPS))
    app.add_handler(CallbackQueryHandler(group_button, pattern=r"^g(del|on|off|panel):-?\d+(:\d+)?$"))
    # «⚡ Знаю свою чергу» — на будь-якому кроці введення адреси (напр. коли адресу не знайдено)
    by_group_handlers = [CallbackQueryHandler(pick_group, pattern=r"^bygrp$"),
                         CallbackQueryHandler(back_to_address, pattern=r"^byaddr$"),
                         CallbackQueryHandler(picked_group, pattern=r"^grp:\d{1,2}(\.\d{1,2})?$")]
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start),
                      CallbackQueryHandler(start_new, pattern=r"^add$"),
                      CallbackQueryHandler(group_add, pattern=r"^gadd:-?\d+$"),
                      # кнопки «обрати чергу» зі старого повідомлення, коли діалог уже завершився
                      CallbackQueryHandler(pick_group, pattern=r"^bygrp$"),
                      CallbackQueryHandler(picked_group, pattern=r"^grp:\d{1,2}(\.\d{1,2})?$")],
        states={
            CITY: [MessageHandler(text & ~menu, got_city),
                   CallbackQueryHandler(picked_city, pattern=r"^city:\d+$"),
                   *by_group_handlers],
            STREET: [MessageHandler(text & ~menu, got_street),
                     CallbackQueryHandler(picked_street, pattern=r"^street:\d+$"),
                     *by_group_handlers],
            HOUSE: [MessageHandler(text & ~menu, got_house),
                    CallbackQueryHandler(picked_house, pattern=r"^house:\d+$"),
                    *by_group_handlers],
        },
        fallbacks=[CommandHandler("cancel", cancel),
                   MessageHandler(menu, cancel_to_menu)],
        allow_reentry=True,
        name="address",
        persistent=persistence is not None,
    )
    app.add_handler(conv)
    app.add_handler(CommandHandler("grafik", show_schedule))
    app.add_handler(MessageHandler(filters.Text([BTN_SCHEDULE]), show_schedule))
    app.add_handler(CommandHandler("address", show_addresses))
    app.add_handler(MessageHandler(filters.Text([BTN_ADDRESS, OLD_ADDRESS]), show_addresses))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(show:(\d+|all)|del:\d+|delok:\d+|delno|night|set(:[a-z]+(:\d+)?)?)$"))
    app.add_handler(CommandHandler("stop", mute))
    app.add_handler(MessageHandler(filters.Text([BTN_MUTE, OLD_MUTE]), mute))
    app.add_handler(CommandHandler("resume", unmute))
    app.add_handler(MessageHandler(filters.Text([BTN_UNMUTE, OLD_UNMUTE]), unmute))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("share", share_cmd))
    app.add_handler(CommandHandler("night", settings_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))
    app.add_handler(MessageHandler(filters.Text(SETTINGS_TEXTS), settings_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    """Звичайний режим: бот працює постійно (на ПК або сервері).

    Незавершені діалоги (введення адреси) зберігаються поруч із базою, щоб пережити перезапуск —
    так само, як на GitHub (state/conversations.pickle)."""
    from telegram.ext import PicklePersistence
    state_dir = os.path.dirname(os.path.abspath(DB_PATH))
    app = build_app(PicklePersistence(os.path.join(state_dir, "conversations.pickle")))
    app.job_queue.run_repeating(poll_job, interval=CHECK_INTERVAL_MIN * 60, first=15)
    app.job_queue.run_repeating(remind_job, interval=60, first=30)
    log.info("Бот запущено: перевірка графіка кожні %s хв, нагадування за %s хв",
             CHECK_INTERVAL_MIN, REMIND_BEFORE_MIN)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
