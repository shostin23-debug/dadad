"""Private announcement delivery reports and recipient identity lookup."""
from i18n import tr, LocalizedDict, language_for, use_language

import logging
from collections import OrderedDict
from datetime import datetime, timezone

import bot as core
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

TABLE = "label_announcement_reports"
USER_TABLE = "label_announcement_users"
PAGE_SIZE = 12
CACHE = OrderedDict()
logger = logging.getLogger("labels_bot.announcement_reports")

TITLES = LocalizedDict({
    "sent": "✅ Entregados",
    "failed": "❌ No entregados / sin confirmar",
    "skipped": "⏭ Omitidos",
})


def identity_from(user):
    if user is None:
        return {}
    return {
        "username": str(getattr(user, "username", None) or "")[:100],
        "name": " ".join(
            str(value) for value in (
                getattr(user, "first_name", None),
                getattr(user, "last_name", None),
            ) if value
        )[:150],
    }


def update_identity(user_id, identity):
    core.storage._request(
        "PATCH", USER_TABLE,
        params={"telegram_user_id": f"eq.{user_id}"},
        json={"telegram_username": identity.get("username") or None,
              "display_name": identity.get("name") or None},
        prefer="return=minimal",
    )


def lookup_identity(user_id):
    try:
        rows = core.storage._request(
            "GET", USER_TABLE,
            params={"select": "telegram_username,display_name",
                    "telegram_user_id": f"eq.{user_id}", "limit": "1"},
        ) or []
        if rows:
            row = rows[0]
            if row.get("telegram_username") or row.get("display_name"):
                return {"username": row.get("telegram_username") or "", "name": row.get("display_name") or ""}
    except Exception:
        pass
    for table in ("label_orders", "label_tickets"):
        try:
            rows = core.storage._request(
                "GET", table,
                params={"select": "telegram_username,customer_name",
                        "telegram_user_id": f"eq.{user_id}",
                        "order": "created_at.desc", "limit": "1"},
            ) or []
            if rows:
                row = rows[0]
                if row.get("telegram_username") or row.get("customer_name"):
                    return {"username": row.get("telegram_username") or "", "name": row.get("customer_name") or ""}
        except Exception:
            continue
    return {}


def create_report(report_id, results, complete=True):
    return {
        "id": report_id, "results": results, "complete": complete,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def remember(report):
    CACHE[report["id"]] = report
    CACHE.move_to_end(report["id"])
    while len(CACHE) > 10:
        CACHE.popitem(last=False)


def save_report(report):
    core.storage._request(
        "POST", TABLE,
        params={"on_conflict": "id"}, json=report,
        prefer="resolution=merge-duplicates,return=minimal",
    )


def get_report(report_id):
    if report_id in CACHE:
        return CACHE[report_id]
    rows = core.storage._request(
        "GET", TABLE,
        params={"select": "id,results,complete,created_at",
                "id": f"eq.{report_id}", "limit": "1"},
    ) or []
    return rows[0] if rows else None


def latest_report():
    local = next(reversed(CACHE.values())) if CACHE else None
    try:
        rows = core.storage._request(
            "GET", TABLE,
            params={"select": "id,results,complete,created_at",
                    "order": "created_at.desc,id.desc", "limit": "1"},
        ) or []
        remote = rows[0] if rows else None
    except Exception:
        remote = None
        if not local:
            raise
    if remote and local:
        return max((remote, local), key=lambda report: datetime.fromisoformat(
            report["created_at"].replace("Z", "+00:00")
        ))
    return remote or local


def counts(report):
    return {status: sum(row["status"] == status for row in report["results"]) for status in TITLES}


def summary_text(report):
    totals = counts(report)
    header = tr('📢 Envío de anuncio finalizado') if report.get("complete") else tr('⚠️ Informe de envío incompleto')
    return (
        tr('{0}\n\n✅ Entregados: {1}\n❌ No entregados / sin confirmar: {2}\n⏭ Omitidos: {3}\n\nEntregado significa que Telegram aceptó el mensaje; no confirma su lectura.', header, totals['sent'], totals['failed'], totals['skipped'])
    )


def callback(report_id, status, page=0):
    return f"announce_report:{report_id}:{status}:{page}"


def report_keyboard(report, with_admin_menu=True):
    totals = counts(report)
    rows = [
        [InlineKeyboardButton(f"{title} ({totals[status]})", callback_data=callback(report["id"], status))]
        for status, title in TITLES.items()
    ]
    if with_admin_menu:
        rows += [list(row) for row in core.admin_menu().inline_keyboard]
    return InlineKeyboardMarkup(rows)


def entry_line(row, index):
    uid = row["user_id"]
    username = str(row.get("username") or "").strip().lstrip("@").replace("\n", " ")[:100]
    name = str(row.get("name") or "").strip().replace("\n", " ")[:150]
    person = f"@{username}" if username else (name or tr('Usuario sin nombre registrado'))
    detail = f"{index}. {person} · ID: {uid}"
    if row.get("reason"):
        detail += tr('\n   Motivo: {0}', tr(row['reason']))
    return detail


def report_page(report, status, page):
    if status not in TITLES:
        raise ValueError("Invalid delivery status")
    entries = [row for row in report["results"] if row["status"] == status]
    page_count = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
    if not 0 <= page < page_count:
        raise ValueError("Invalid report page")
    start = page * PAGE_SIZE
    lines = [f"{TITLES[status]} ({len(entries)})", tr('Página {0}/{1}', page + 1, page_count), ""]
    lines.extend(entry_line(row, start + index + 1) for index, row in enumerate(entries[start:start + PAGE_SIZE]))
    if not entries:
        lines.append(tr('No hay usuarios en esta lista.'))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(tr('⬅️ Anterior'), callback_data=callback(report["id"], status, page - 1)))
    if page + 1 < page_count:
        nav.append(InlineKeyboardButton(tr('Siguiente ➡️'), callback_data=callback(report["id"], status, page + 1)))
    rows = [nav] if nav else []
    totals = counts(report)
    rows += [
        [InlineKeyboardButton(f"{title} ({totals[key]})", callback_data=callback(report["id"], key))]
        for key, title in TITLES.items() if key != status
    ]
    rows.append([InlineKeyboardButton(tr('⬅️ Panel'), callback_data="admin_panel")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)

