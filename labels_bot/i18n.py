"""Per-user locale without modifying orders, tickets or announcement preferences."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from translations import EN

CURRENT_LANGUAGE = ContextVar("labels_language", default="es")
TABLE = "label_announcement_users"
CACHE = {}
BACKOFF_UNTIL = 0
UNAVAILABLE = object()


def tr(text, *args):
    if not isinstance(text, str):
        return text
    result = EN.get(text, text) if CURRENT_LANGUAGE.get() == "en" else text
    return result.format(*args) if args else result


class LocalizedDict(dict):
    def __getitem__(self, key):
        return tr(super().__getitem__(key))

    def get(self, key, default=None):
        return tr(super().get(key, default))

    def items(self):
        return ((key, tr(value)) for key, value in super().items())


@contextmanager
def use_language(language):
    token = CURRENT_LANGUAGE.set(language if language in ("es", "en") else "es")
    try:
        yield
    finally:
        CURRENT_LANGUAGE.reset(token)


def read_language(user_id):
    import bot as core
    rows = core.storage._request(
        "GET", TABLE,
        params={"select": "language", "telegram_user_id": f"eq.{user_id}", "limit": "1"},
    ) or []
    return rows[0].get("language") if rows else None


def persist_language(user_id, language):
    import bot as core
    # Insert only if absent; never reset an existing announcement opt-out.
    core.storage._request(
        "POST", TABLE, params={"on_conflict": "telegram_user_id"},
        json={"telegram_user_id": user_id},
        prefer="resolution=ignore-duplicates,return=minimal",
    )
    rows = core.storage._request(
        "PATCH", TABLE, params={"telegram_user_id": f"eq.{user_id}"},
        json={"language": language}, prefer="return=representation",
    )
    if not rows or rows[0].get("language") != language:
        raise RuntimeError("Language update not confirmed")


async def language_for(user_id):
    global BACKOFF_UNTIL
    if user_id in CACHE:
        return CACHE[user_id]
    if monotonic() < BACKOFF_UNTIL:
        return UNAVAILABLE
    import bot as core
    try:
        language = await asyncio.wait_for(core.db(read_language, user_id), timeout=5)
    except Exception:
        # A migration or database outage must not block the original bot.
        BACKOFF_UNTIL = monotonic() + 30
        return UNAVAILABLE
    if language in ("es", "en"):
        CACHE[user_id] = language
        return language
    return None


def private_user(update):
    user, chat = update.effective_user, update.effective_chat
    if user and chat and chat.type == "private" and chat.id == user.id and not user.is_bot:
        return user
    return None


async def prompt_language(update):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    query = update.callback_query
    if query:
        await query.answer()
    await update.effective_message.reply_text(
        "🌐 Elige tu idioma / Choose your language",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🇪🇸 Español", callback_data="language:es")],
            [InlineKeyboardButton("🇺🇸 English", callback_data="language:en")],
        ]),
    )


def command_list(language):
    from telegram import BotCommand
    with use_language(language):
        return [
            BotCommand("start", tr("Abrir el menú principal")),
            BotCommand("order" if language == "en" else "pedido", tr("Ver el estado de tus etiquetas")),
            BotCommand("ticket", tr("Abrir ayuda y preguntas")),
            BotCommand("clear", tr("Limpiar mensajes recientes")),
            BotCommand("commands" if language == "en" else "comandos", tr("Ver todos los comandos")),
            BotCommand("language" if language == "en" else "idioma", tr("Cambiar idioma")),
        ]


async def initialize(update, context):
    from telegram.ext import ApplicationHandlerStop
    CURRENT_LANGUAGE.set("es")
    user = private_user(update)
    if not user or not update.effective_message:
        return
    query = update.callback_query
    # Ignore noninteractive updates (e.g. messages edited by a user).
    if not query and not update.message:
        return
    command = (getattr(update.effective_message, "text", None) or "").split()
    command = command[0].split("@")[0].lower() if command else ""
    action = query.data if query and isinstance(query.data, str) else ""
    language = await language_for(user.id)
    # None indicates a confirmed missing preference; tr() still defaults to Spanish.
    CURRENT_LANGUAGE.set(language if language in ("en", "es") or language is None else "es")
    if action in ("language:es", "language:en"):
        from telegram import BotCommandScopeChat
        import bot as core
        selected = action.split(":")[1]
        try:
            await asyncio.wait_for(core.db(persist_language, user.id, selected), timeout=10)
        except Exception:
            await query.answer(
                "No se pudo guardar. Try again.", show_alert=True
            )
            raise ApplicationHandlerStop
        CACHE[user.id] = selected
        CURRENT_LANGUAGE.set(selected)
        await query.answer(tr("✅ Idioma guardado."))
        try:
            await context.bot.set_my_commands(command_list(selected), scope=BotCommandScopeChat(user.id))
        except Exception:
            pass
        # Keep an unfinished upload or ticket draft. The next input continues it.
        if context.user_data.get("mode"):
            await update.effective_message.reply_text(tr("✅ Idioma guardado."))
        else:
            await core.start(update, context)
        raise ApplicationHandlerStop
    if action == "language_menu" or command in ("/language", "/idioma"):
        await prompt_language(update)
        raise ApplicationHandlerStop
    # Clear must reach the bounded chat-cleanup handler even before language selection.
    if command in ("/clear", "/anuncios_on", "/anuncios_off", "/announcements_on", "/announcements_off"):
        return
    if language is None:
        await prompt_language(update)
        raise ApplicationHandlerStop


def install(app):
    from telegram import Update
    from telegram.ext import TypeHandler
    app.add_handler(TypeHandler(Update, initialize), group=-20)
