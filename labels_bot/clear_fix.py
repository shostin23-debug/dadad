from i18n import tr, LocalizedDict, language_for, use_language, CURRENT_LANGUAGE, prompt_language
import asyncio
import hashlib
import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import admin_fix as base
import bot as core
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, ContextTypes


# Prevent request URLs and exception traces from exposing the Telegram token.
class TokenRedactingFormatter(logging.Formatter):
    def format(self, record):
        message = super().format(record)
        return message.replace(core.BOT_TOKEN, "[REDACTED]") if core.BOT_TOKEN else message


logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
for handler in logging.getLogger().handlers:
    handler.setFormatter(TokenRedactingFormatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
    ))

logger = logging.getLogger("labels_bot")
ACTIVE_CLEARS: set[int] = set()
CLEAR_LIMIT = 100
CLEAR_TIMEOUT = 8
ORDERS_PAGE_SIZE = 20

try:
    ORDER_TZ = ZoneInfo("America/New_York")
    ORDER_TZ_LABEL = "Nueva York"
except ZoneInfoNotFoundError:
    ORDER_TZ = timezone.utc
    ORDER_TZ_LABEL = "UTC"


async def delete_recent_messages(bot, chat_id: int, newest_id: int) -> None:
    """One bounded batch only; never scan the full conversation."""
    chat = await bot.get_chat(chat_id)
    pinned_id = getattr(getattr(chat, "pinned_message", None), "message_id", None)
    ids = [
        message_id
        for message_id in range(max(1, newest_id - CLEAR_LIMIT + 1), newest_id + 1)
        if message_id != pinned_id
    ]
    if ids:
        await bot.delete_messages(chat_id=chat_id, message_ids=ids)


async def run_clear(bot, chat_id: int, newest_id: int) -> None:
    try:
        await asyncio.wait_for(
            delete_recent_messages(bot, chat_id, newest_id),
            timeout=CLEAR_TIMEOUT,
        )
    except (TelegramError, TimeoutError):
        # Old or inaccessible messages can be rejected by Telegram.
        # Do not retry individually or block the update queue.
        logger.info(tr('No se pudieron borrar todos los mensajes recientes.'))
    finally:
        ACTIVE_CLEARS.discard(chat_id)


async def patched_clear_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    message = update.effective_message
    if not chat or not message:
        return
    if chat.type != "private":
        await message.reply_text(tr('El comando /clear solamente funciona en el chat privado con el bot.'))
        return

    # Open the menu immediately. The cleanup cannot delete newer messages.
    if CURRENT_LANGUAGE.get() is None:
        context.user_data.clear()
        await prompt_language(update)
    else:
        await core.start(update, context)
    if chat.id in ACTIVE_CLEARS:
        return
    ACTIVE_CLEARS.add(chat.id)
    context.application.create_task(
        run_clear(context.bot, chat.id, message.message_id),
        update=update,
    )


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def current_monday() -> date:
    return monday_of(datetime.now(ORDER_TZ).date())


def week_bounds_utc(start: date) -> tuple[str, str]:
    """Inclusive Monday midnight, exclusive next Monday midnight, local time."""
    beginning = datetime.combine(start, time.min, tzinfo=ORDER_TZ)
    ending = datetime.combine(start + timedelta(days=7), time.min, tzinfo=ORDER_TZ)
    return tuple(
        value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        for value in (beginning, ending)
    )


def read_order_page(start: date | None, page: int) -> list[dict]:
    params = {
        "select": "id,status,quantity,created_at",
        "order": "created_at.desc,id.desc",
        "limit": str(ORDERS_PAGE_SIZE + 1),
        "offset": str(page * ORDERS_PAGE_SIZE),
    }
    if start is not None:
        lower, upper = week_bounds_utc(start)
        params["and"] = f"(created_at.gte.{lower},created_at.lt.{upper})"

    # Reuse existing authenticated read-only Supabase client and schema.
    return core.storage._request("GET", "label_orders", params=params) or []


def read_order_totals(start: date | None) -> tuple[int, int]:
    """Count every matching order and label, not only the displayed page."""
    params = {
        "select": "id,quantity",
        "order": "id.asc",
        "limit": "500",
    }
    if start is not None:
        lower, upper = week_bounds_utc(start)
        params["and"] = f"(created_at.gte.{lower},created_at.lt.{upper})"

    order_count = 0
    label_count = 0
    last_id = None
    while True:
        if last_id is not None:
            params["id"] = f"gt.{last_id}"
        batch = core.storage._request("GET", "label_orders", params=dict(params)) or []
        if not batch:
            return order_count, label_count
        next_id = batch[-1]["id"]
        if next_id == last_id:
            raise RuntimeError("Order totals pagination did not advance")
        order_count += len(batch)
        label_count += sum(int(order["quantity"]) for order in batch)
        last_id = next_id


def order_page_callback(start: date | None, page: int = 0) -> str:
    return f"admin_week:{start.isoformat() if start else 'all'}:{page}"


def parse_order_page(data: str, this_week: date) -> tuple[date | None, int]:
    if data == "admin_orders":
        return this_week, 0
    prefix, selected, page_text = data.split(":")
    if prefix != "admin_week":
        raise ValueError("Invalid callback")
    page = int(page_text)
    if not 0 <= page <= 100_000:
        raise ValueError("Invalid page")
    if selected == "all":
        return None, page
    start = date.fromisoformat(selected)
    if start.weekday() != 0 or start > this_week:
        raise ValueError("Invalid week")
    return start, page


def local_order_date(value) -> str:
    if not value:
        return ""
    try:
        timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return timestamp.astimezone(ORDER_TZ).strftime("%m/%d" if tr("Nueva York") == "New York" else "%d/%m")
    except (TypeError, ValueError, OverflowError):
        return ""


async def weekly_admin_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not core.is_admin(query.from_user):
        await query.answer(tr('No autorizado.'), show_alert=True)
        raise ApplicationHandlerStop

    this_week = current_monday()
    try:
        selection = query.data
        if selection == "admin_orders":
            selection = context.user_data.get("admin_order_page", selection)
        start, page = parse_order_page(selection, this_week)
    except (ValueError, TypeError):
        await query.answer(tr('Semana no válida.'), show_alert=True)
        raise ApplicationHandlerStop

    context.user_data["admin_order_page"] = order_page_callback(start, page)
    await query.answer()
    try:
        orders = await core.db(read_order_page, start, page)
    except Exception:
        logger.exception("Error al consultar la lista de pedidos")
        await query.message.reply_text(
            tr('No pude consultar los pedidos. Inténtalo de nuevo.'),
            reply_markup=core.admin_menu(),
        )
        raise ApplicationHandlerStop

    # The first page can provide exact totals if it contains all matching rows.
    # Otherwise count the full period using a separate lightweight read.
    if page == 0 and len(orders) <= ORDERS_PAGE_SIZE:
        totals = (len(orders), sum(int(order["quantity"]) for order in orders))
    else:
        try:
            totals = await asyncio.wait_for(
                core.db(read_order_totals, start),
                timeout=12,
            )
        except Exception:
            logger.warning("No se pudieron consultar los totales de pedidos.", exc_info=True)
            totals = None

    previous_week = this_week - timedelta(days=7)
    rows = [
        [
            InlineKeyboardButton(tr('Esta semana'), callback_data=order_page_callback(this_week)),
            InlineKeyboardButton(tr('Semana pasada'), callback_data=order_page_callback(previous_week)),
        ],
        [InlineKeyboardButton(tr('Todos los pedidos'), callback_data=order_page_callback(None))],
    ]

    if start is None:
        heading = tr('📦 <b>Todos los pedidos</b>')
    else:
        end = start + timedelta(days=6)
        heading = (
            tr('📦 <b>Pedidos por semana</b>\n{0:%d/%m/%Y} al {1:%d/%m/%Y}\nHora de {2} · lunes a domingo', start, end, tr(ORDER_TZ_LABEL))
        )
        week_navigation = [
            InlineKeyboardButton(
                tr('⬅️ Semana anterior'),
                callback_data=order_page_callback(start - timedelta(days=7)),
            ),
        ]
        if start < this_week:
            week_navigation.append(
                InlineKeyboardButton(
                    tr('Semana siguiente ➡️'),
                    callback_data=order_page_callback(start + timedelta(days=7)),
                )
            )
        rows.append(week_navigation)

    for order in orders[:ORDERS_PAGE_SIZE]:
        status = core.STATUS_LABELS.get(order.get("status"), order.get("status", tr('Sin estado')))
        order_date = local_order_date(order.get("created_at"))
        label = tr('{0} · {1} · {2} · {3} etiqueta(s)', order.get('id'), order_date, status, order.get('quantity'))
        rows.append([InlineKeyboardButton(label[:64], callback_data=f"order:{order['id']}")])

    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(tr('⬅️ Página anterior'), callback_data=order_page_callback(start, page - 1)))
    if len(orders) > ORDERS_PAGE_SIZE:
        navigation.append(InlineKeyboardButton(tr('Página siguiente ➡️'), callback_data=order_page_callback(start, page + 1)))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(tr('⬅️ Panel'), callback_data="admin_panel")])

    if not orders:
        result = tr('No hay pedidos en esta página.')
    else:
        first = page * ORDERS_PAGE_SIZE + 1
        last = first + min(len(orders), ORDERS_PAGE_SIZE) - 1
        result = tr('Mostrando pedidos {0}–{1} · Página {2}', first, last, page + 1)

    if totals is None:
        summary = tr('Totales no disponibles temporalmente.')
    else:
        count, labels = totals
        summary = tr('Pedidos totales: <b>{0}</b>\nLabels totales: <b>{1}</b>', count, labels)

    await query.message.reply_text(
        f"{heading}\n\n{summary}\n\n{result}",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode=ParseMode.HTML,
    )
    raise ApplicationHandlerStop


def build_application():
    core.clear_chat = patched_clear_chat
    app = base.build_application()
    from announcements import install
    from i18n import install as install_language
    install(app)
    install_language(app)
    app.add_handler(
        CallbackQueryHandler(weekly_admin_orders, pattern=r"^(?:admin_orders$|admin_week:)"),
        group=-4,
    )
    return app


def run() -> None:
    app = build_application()
    hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME")
    if hostname:
        webhook_path = hashlib.sha256(core.BOT_TOKEN.encode("utf-8")).hexdigest()[:32]
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.getenv("PORT", "10000")),
            url_path=webhook_path,
            webhook_url=f"https://{hostname}/{webhook_path}",
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    run()

