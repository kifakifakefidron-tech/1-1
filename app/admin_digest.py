"""Административные письма 1+1 в 09:00 и 19:00 по Москве."""
from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, mailer

log = logging.getLogger(__name__)
_MSK = timezone(timedelta(hours=3))
_RETRY_AFTER = 300
_STAGES = {
    "main": "Основной цикл",
    "_collect_messages": "Сбор сообщений Wappi",
    "_parse_messages": "Разбор сообщений",
    "_attach_photos": "Фотографии из чатов",
    "_scan_offer_candidates": "Сверка предложений",
    "_review_history": "Проверка старых объявлений",
    "review": "Авторазбор DeepSeek",
}


def recipient() -> str:
    return config.ALERT_EMAIL or next(iter(sorted(config.ADMIN_EMAILS)), "")


def enabled() -> bool:
    return config.DB_PATH != ":memory:" and bool(recipient()) and mailer.available()


def _open():
    # Журнал писем доступен и при занятой основной базе.
    path = Path(config.DB_PATH).parent / "admin-mail.sqlite3"
    conn = sqlite3.connect(path, timeout=3)
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS activation (id INTEGER PRIMARY KEY, at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS event (
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, text TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS delivery (
                slot INTEGER PRIMARY KEY, attempted INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0);
        """)
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def enqueue(kind: str, text: str) -> bool:
    if not enabled():
        return False
    try:
        with closing(_open()) as conn, conn:
            conn.execute("INSERT INTO event(kind,text) VALUES (?,?)", (kind, text[:500]))
        return True
    except sqlite3.Error:
        log.exception("Не удалось записать событие для почтовой сводки")
        return False


def record_lock(stage: str, error: Exception) -> bool:
    if not isinstance(error, sqlite3.OperationalError):
        return False
    if (getattr(error, "sqlite_errorcode", 0) & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return False
    return enqueue("sqlite:" + stage, _STAGES.get(stage, stage) + " — SQLite была занята записью")


def _slot(now: int) -> tuple[datetime, datetime]:
    local = datetime.fromtimestamp(now, _MSK).replace(minute=0, second=0, microsecond=0)
    if local.hour < 9:
        due = (local - timedelta(days=1)).replace(hour=19)
    else:
        due = local.replace(hour=19 if local.hour >= 19 else 9)
    return due, due - timedelta(hours=10 if due.hour == 19 else 14)


def _metrics(start: int) -> list[str]:
    folder = Path(config.DB_PATH).parent
    result = [f"Свободно на диске — {shutil.disk_usage(folder).free / 2**30:.1f} ГиБ"]
    try:
        deadline = time.monotonic() + 3
        uri = Path(config.DB_PATH).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=.5)) as conn:
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            conn.execute("BEGIN")
            for label, sql, args in (
                ("Активных объектов", "SELECT COUNT(*) FROM listings WHERE is_active=1", ()),
                ("Поступило объектов", "SELECT COUNT(*) FROM listings WHERE first_seen>=?", (start,)),
                ("Сообщений из чатов", "SELECT COUNT(*) FROM messages WHERE ts>=? AND source<>'manual'", (start,)),
                ("Сообщений ждут разбора", "SELECT COUNT(*) FROM messages WHERE status='new'", ()),
            ):
                result.append(f"{label} — {conn.execute(sql, args).fetchone()[0]}")
            tick = conn.execute("SELECT value FROM state WHERE key='worker_tick'").fetchone()
            if tick and tick[0].isdigit():
                updated = datetime.fromtimestamp(int(tick[0]), _MSK).strftime("%d.%m в %H:%M")
                result.append(f"Последний завершённый цикл обслуживания — {updated} мск")
    except sqlite3.Error:
        result.append("Часть показателей базы не удалось прочитать во время подготовки письма.")
    return result


def send_due(now: int | None = None) -> bool:
    if not enabled():
        return False
    now = int(time.time()) if now is None else now
    due, start = _slot(now)
    slot = int(due.timestamp())
    with closing(_open()) as state, state:
        activation = state.execute("SELECT at FROM activation WHERE id=1").fetchone()
        if not activation:
            state.execute("INSERT OR IGNORE INTO activation VALUES (1, ?)", (now,))
            activation = state.execute("SELECT at FROM activation WHERE id=1").fetchone()
        if slot < activation[0]:
            return False
        sent = state.execute("SELECT attempted,sent FROM delivery WHERE slot=?", (slot,)).fetchone()
        if sent and (sent[1] or sent[0] + _RETRY_AFTER > now):
            return False
        claimed = state.execute("""INSERT INTO delivery(slot,attempted) VALUES (?,?)
            ON CONFLICT(slot) DO UPDATE SET attempted=excluded.attempted
            WHERE delivery.sent=0 AND delivery.attempted<=?""", (slot, now, now - _RETRY_AFTER)).rowcount
        if not claimed:
            return False
        maximum = state.execute("SELECT COALESCE(MAX(id),0) FROM event").fetchone()[0]
        events = state.execute("""SELECT last.text, grouped.total FROM (
            SELECT MAX(id) AS latest, COUNT(*) AS total FROM event WHERE id<=? GROUP BY kind
        ) grouped JOIN event last ON last.id=grouped.latest ORDER BY grouped.total DESC, grouped.latest DESC""",
                               (maximum,)).fetchall()

    when = f"{due:%d.%m %H:%M} мск"
    body = [f"Сводка 1+1 за {start:%d.%m %H:%M} — {when}", "", *_metrics(int(start.timestamp())), ""]
    if events:
        body.append("События с предыдущей сводки")
        body.extend(f"• {message}" + (f" · {count} раз" if count > 1 else "") for message, count in events[:15])
        if len(events) > 15:
            body.append(f"Других типов событий — {len(events)-15}")
    else:
        body.append("За этот период фоновые задачи не зарегистрировали сбоев.")
    body.extend(("", config.SITE_URL))
    if not mailer.send_text(recipient(), f"1+1 · Сводка за {when}", "\n".join(body), force=True):
        return False
    with closing(_open()) as state, state:
        if not state.execute("UPDATE delivery SET sent=? WHERE slot=? AND attempted=?", (now, slot, now)).rowcount:
            return False
        state.execute("DELETE FROM event WHERE id<=?", (maximum,))
    log.info("Административная сводка отправлена за %s", when)
    return True


def run(stop) -> None:
    while not stop.is_set():
        try:
            send_due()
        except (sqlite3.Error, OSError):
            log.exception("Не удалось подготовить административную сводку")
        stop.wait(30)
