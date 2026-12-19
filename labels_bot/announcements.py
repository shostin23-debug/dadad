"""Admin-only broadcast of service announcements to registered private bot users."""
from i18n import tr, LocalizedDict, language_for, use_language

import asyncio
import logging
from secrets import token_hex
from time import monotonic

import bot as core
import announcement_reports as reports
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden, RetryAfter, NetworkError, TelegramError
from telegram.ext import (
    ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
    ContextTypes, MessageHandler, TypeHandler, filters,
)


TABLE = "label_announcement_users"
MAX_TEXT_UNITS = 3500
ANNOUNCEMENT_INTERVAL = 0.15
REGISTERED = set()
REGISTERING = set()
OPTED_OUT = set()
REGISTER_BACKOFF_UNTIL = 0.0
IDENTITY_BACKOFF_UNTIL = 0.0
IDENTITY_SYNCED = set()
USER_IDENTITIES = {}
BROADCAST_RUNNING = False
logger = logging.getLogger("labels_bot.announcements")


def private_user(update):
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or chat.type != "private" or chat.id != user.id or user.is_bot:
        return None
    return user


def register_user(user_id):
    core.storage._request(
        "POST", TABLE,
        params={"on_conflict": "telegram_user_id"},
        json={"telegram_user_id": user_id},
        prefer="resolution=ignore-duplicates,return=minimal",
    )


def save_preference(user_id, enabled):
    core.storage._request(
        "POST", TABLE,
        params={"on_conflict": "telegram_user_id"},
        json={"telegram_user_id": user_id, "announcements_enabled": enabled},
        prefer="resolution=merge-duplicates,return=minimal",
    )


async def background_register(user_id, identity):
    global REGISTER_BACKOFF_UNTIL, IDENTITY_BACKOFF_UNTIL
    try:
        if user_id not in REGISTERED:
            await core.db(register_user, user_id)
            REGISTERED.add(user_id)
        if monotonic() >= IDENTITY_BACKOFF_UNTIL:
            try:
                await core.db(reports.update_identity, user_id, identity)
                IDENTITY_SYNCED.add(user_id)
            except Exception:
                IDENTITY_BACKOFF_UNTIL = monotonic() + 60
    except Exception:
        # A not-yet-installed registry must not break orders or tickets.
        if monotonic() >= REGISTER_BACKOFF_UNTIL:
            logger.warning("Announcement user registry unavailable; registration will retry later.")
        REGISTER_BACKOFF_UNTIL = monotonic() + 60
    finally:
        REGISTERING.discard(user_id)


async def track_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = private_user(update)
    if not user:
        return
    identity = reports.identity_from(user)
    USER_IDENTITIES[user.id] = identity
    if user.id in REGISTERING:
        return
    if user.id in REGISTERED and (user.id in IDENTITY_SYNCED or monotonic() < IDENTITY_BACKOFF_UNTIL):
        return
    if monotonic() < REGISTER_BACKOFF_UNTIL:
        return
    REGISTERING.add(user.id)
    context.application.create_task(background_register(user.id, identity), update=update)


def recipient_ids():
    """Read enabled recipients once, deduplicated across every page."""
    result = set()
    last_id = 0
    while True:
        rows = core.storage._request(
            "GET", TABLE,
            params={
                "select": "telegram_user_id",
                "announcements_enabled": "eq.true",
                "telegram_user_id": f"gt.{last_id}",
                "order": "telegram_user_id.asc",
                "limit": "500",
            },
        ) or []
        if not rows:
            return tuple(sorted(result))
        next_id = int(rows[-1]["telegram_user_id"])
        if next_id <= last_id:
            raise RuntimeError("Announcement recipient pagination did not advance")
        for row in rows:
            user_id = int(row["telegram_user_id"])
            if user_id > 0 and user_id != core.ADMIN_CHAT_ID:
                result.add(user_id)
        last_id = next_id


async def announcement_preference(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = private_user(update)
    if not user:
        raise ApplicationHandlerStop
    command = update.effective_message.text.split()[0].split("@")[0].lower()
    enabled = command in ("/anuncios_on", "/announcements_on")
    try:
        await core.db(save_preference, user.id, enabled)
    except Exception:
        await update.effective_message.reply_text(
            tr('No pude guardar tu preferencia de anuncios. Intenta más tarde.')
        )
        raise ApplicationHandlerStop
    REGISTERED.add(user.id)
    if enabled:
        OPTED_OUT.discard(user.id)
        text = tr('✅ Volverás a recibir anuncios del bot.')
    else:
        OPTED_OUT.add(user.id)
        text = tr('✅ Ya no recibirás anuncios generales. Tus avisos de pedidos y tickets siguen activos.')
    await update.effective_message.reply_text(text)
    raise ApplicationHandlerStop


def cancel_keyboard(nonce):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(tr('Cancelar'), callback_data=f"announce_cancel:{nonce}")],
    ])


def reset_draft(context):
    context.user_data.pop("announcement", None)
    if context.user_data.get("mode") in ("announcement_waiting", "announcement_preview"):
        context.user_data.pop("mode", None)


def broadcast_text(text):
    return tr('📢 Anuncio\n\n{0}\n\nPara dejar de recibir anuncios: /anuncios_off', text)


async def capture_announcement(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("mode") != "announcement_waiting":
        return
    user = private_user(update)
    if not user or not core.is_admin(user):
        return
    message = update.effective_message
    text = message.text.strip()
    if not text or len(text.encode("utf-16-le")) // 2 > MAX_TEXT_UNITS:
        await message.reply_text(tr('Escribe un anuncio de texto de hasta 3500 caracteres.'))
        raise ApplicationHandlerStop

    draft = context.user_data.get("announcement")
    if not draft:
        reset_draft(context)
        await message.reply_text(tr('Abre de nuevo el panel de anuncios.'))
        raise ApplicationHandlerStop
    try:
        ids = await asyncio.wait_for(core.db(recipient_ids), timeout=15)
    except Exception:
        await message.reply_text(
            tr('No pude consultar el registro de usuarios. Verifica que la tabla de anuncios esté configurada en Supabase y vuelve a intentar.'),
            reply_markup=cancel_keyboard(draft["nonce"]),
        )
        raise ApplicationHandlerStop
    draft.update(text=text, recipients=ids)
    context.user_data["mode"] = "announcement_preview"
    await message.reply_text(broadcast_text(text))
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(tr('✅ Enviar a {0} usuarios', len(ids)), callback_data=f"announce_confirm:{draft['nonce']}")],
        [InlineKeyboardButton(tr('✏️ Redactar de nuevo'), callback_data="admin_announce")],
        [InlineKeyboardButton(tr('Cancelar'), callback_data=f"announce_cancel:{draft['nonce']}")],
    ])
    await message.reply_text(
        tr('Vista previa lista. Destinatarios registrados: {0}. No se enviará nada hasta que confirmes.', len(ids)),
        reply_markup=keyboard,
    )
    raise ApplicationHandlerStop


async def deliver_one(bot, user_id, text):
    """Record the actual Telegram result, without re-sending ambiguous failures."""
    row = {"user_id": user_id, **USER_IDENTITIES.get(user_id, {})}
    for attempt in range(2):
        if user_id in OPTED_OUT:
            return {**row, "status": "skipped", "reason": "Desactivó los anuncios"}
        try:
            message = await bot.send_message(chat_id=user_id, text=text)
            identity = reports.identity_from(getattr(message, "chat", None))
            row.update({key: value for key, value in identity.items() if value})
            return {**row, "status": "sent"}
        except RetryAfter as exc:
            delay = exc.retry_after
            if hasattr(delay, "total_seconds"):
                delay = delay.total_seconds()
            if attempt or delay > 60:
                return {**row, "status": "failed", "reason": "Límite de envíos de Telegram"}
            await asyncio.sleep(max(0, float(delay)) + 0.25)
        except Forbidden:
            return {**row, "status": "failed", "reason": "Telegram no permite enviar al chat (posible bloqueo)"}
        except BadRequest:
            return {**row, "status": "failed", "reason": "Chat no disponible o petición rechazada por Telegram"}
        except NetworkError:
            return {**row, "status": "failed", "reason": "Conexión interrumpida; entrega no confirmada"}
        except TelegramError:
            return {**row, "status": "failed", "reason": "Telegram rechazó o no confirmó el envío"}
    return {**row, "status": "failed", "reason": "Envío no confirmado"}


async def send_announcement(bot, admin_id, recipients, text):
    global BROADCAST_RUNNING
    report_id = token_hex(8)
    results = []
    interrupted = False
    try:
        for user_id in recipients:
            with use_language(await language_for(user_id)):
                row = await deliver_one(bot, user_id, broadcast_text(text))
            results.append(row)
            await asyncio.sleep(ANNOUNCEMENT_INTERVAL)
        # A rejected chat may not return its username. Use the existing user registry or order/ticket records.
        for row in results:
            if not row.get("username") and not row.get("name"):
                try:
                    identity = await asyncio.wait_for(
                        core.db(reports.lookup_identity, row["user_id"]), timeout=5
                    )
                    row.update({key: value for key, value in identity.items() if value})
                except Exception:
                    pass
    except asyncio.CancelledError:
        interrupted = True
        raise
    except Exception:
        interrupted = True
        logger.warning("Announcement broadcast interrupted.", exc_info=True)
    finally:
        report = reports.create_report(report_id, results, complete=not interrupted)
        reports.remember(report)
        saved = True
        try:
            await asyncio.wait_for(core.db(reports.save_report, report), timeout=10)
        except Exception:
            saved = False
            logger.warning("Delivery report stored temporarily in memory; Supabase report table unavailable.")
        BROADCAST_RUNNING = False
        try:
            suffix = "" if saved else tr('\n\n⚠️ Informe temporal: se perderá al reiniciar el servidor hasta configurar la tabla de informes.')
            await bot.send_message(
                chat_id=admin_id,
                text=reports.summary_text(report) + suffix,
                reply_markup=reports.report_keyboard(report),
            )
        except TelegramError:
            logger.warning("Could not send the announcement delivery report.")
        if interrupted:
            logger.warning("Announcement incomplete; do not automatically resend.")


async def report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = private_user(update)
    if not user or not core.is_admin(user):
        await query.answer(tr('No autorizado.'), show_alert=True)
        raise ApplicationHandlerStop
    await query.answer()
    try:
        if query.data == "announce_last_report":
            report = await asyncio.wait_for(core.db(reports.latest_report), timeout=12)
            if not report:
                await query.message.reply_text(tr('Todavía no hay informes de anuncios detallados.'))
            else:
                await query.message.reply_text(reports.summary_text(report), reply_markup=reports.report_keyboard(report))
        else:
            _, report_id, status, page_text = query.data.split(":")
            report = await asyncio.wait_for(core.db(reports.get_report, report_id), timeout=12)
            if not report:
                await query.message.reply_text(tr('Este informe no está disponible.'))
            else:
                text, keyboard = reports.report_page(report, status, int(page_text))
                await query.message.reply_text(text, reply_markup=keyboard)
    except Exception:
        await query.message.reply_text(tr('No pude consultar este informe. Puedes intentarlo de nuevo.'))
    raise ApplicationHandlerStop


async def announcement_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global BROADCAST_RUNNING
    query = update.callback_query
    user = private_user(update)
    if not user or not core.is_admin(user):
        await query.answer(tr('No autorizado.'), show_alert=True)
        raise ApplicationHandlerStop

    if query.data == "admin_announce":
        if BROADCAST_RUNNING:
            await query.answer(tr('Ya hay un anuncio en proceso de envío.'), show_alert=True)
            raise ApplicationHandlerStop
        nonce = token_hex(8)
        reset_draft(context)
        context.user_data["mode"] = "announcement_waiting"
        context.user_data["announcement"] = {"nonce": nonce}
        await query.answer()
        await query.message.reply_text(
            tr('📢 Escribe el anuncio que deseas enviar a los usuarios registrados. Primero verás una vista previa y podrás confirmar o cancelar.'),
            reply_markup=cancel_keyboard(nonce),
        )
        raise ApplicationHandlerStop

    action, _, nonce = query.data.partition(":")
    draft = context.user_data.get("announcement")
    if not draft or draft.get("nonce") != nonce:
        await query.answer(tr('Este anuncio ya no está activo.'), show_alert=True)
        raise ApplicationHandlerStop
    if action == "announce_cancel":
        reset_draft(context)
        await query.answer(tr('Anuncio cancelado.'))
        await query.message.reply_text(tr('No se envió ningún anuncio.'), reply_markup=core.admin_menu())
        raise ApplicationHandlerStop
    if (
        action != "announce_confirm"
        or context.user_data.get("mode") != "announcement_preview"
        or "text" not in draft
    ):
        await query.answer(tr('Primero redacta el anuncio.'), show_alert=True)
        raise ApplicationHandlerStop
    if BROADCAST_RUNNING:
        await query.answer(tr('Ya hay un anuncio en proceso.'), show_alert=True)
        raise ApplicationHandlerStop

    await query.answer()
    # Never expand the confirmed audience, and honor any new opt-outs.
    try:
        eligible = set(await asyncio.wait_for(core.db(recipient_ids), timeout=15))
    except Exception:
        await query.message.reply_text(tr('No pude verificar los destinatarios. No se ha enviado nada; puedes volver a confirmar.'))
        raise ApplicationHandlerStop
    recipients = tuple(uid for uid in draft["recipients"] if uid in eligible and uid not in OPTED_OUT)
    if not recipients:
        reset_draft(context)
        await query.message.reply_text(tr('No hay destinatarios disponibles. No se envió nada.'), reply_markup=core.admin_menu())
        raise ApplicationHandlerStop

    text = draft["text"]
    # Consume the confirmation before scheduling; a repeated button cannot resend.
    reset_draft(context)
    BROADCAST_RUNNING = True
    context.application.create_task(send_announcement(context.bot, user.id, recipients, text), update=update)
    await query.message.reply_text(tr('📢 Enviando a {0} usuarios. Te avisaré cuando termine.', len(recipients)))
    raise ApplicationHandlerStop


def install(app):
    original_admin_menu = core.admin_menu

    def menu_with_announcement():
        rows = [list(row) for row in original_admin_menu().inline_keyboard]
        rows.insert(max(0, len(rows) - 1), [
            InlineKeyboardButton(tr('📢 Enviar anuncio'), callback_data="admin_announce")
        ])
        rows.insert(max(0, len(rows) - 1), [
            InlineKeyboardButton(tr('📋 Último informe de anuncios'), callback_data="announce_last_report")
        ])
        return InlineKeyboardMarkup(rows)

    core.admin_menu = menu_with_announcement
    app.add_handler(TypeHandler(Update, track_user), group=-30)
    app.add_handler(CommandHandler(["anuncios_on", "anuncios_off", "announcements_on", "announcements_off"], announcement_preference), group=-6)
    app.add_handler(CallbackQueryHandler(
        announcement_callback,
        pattern=r"^(?:admin_announce$|announce_(?:confirm|cancel):[0-9a-f]{16}$)",
    ), group=-5)
    app.add_handler(CallbackQueryHandler(
        report_callback,
        pattern=r"^(?:announce_last_report$|announce_report:[0-9a-f]{16}:(?:sent|failed|skipped):[0-9]+$)",
    ), group=-5)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, capture_announcement), group=-5)

