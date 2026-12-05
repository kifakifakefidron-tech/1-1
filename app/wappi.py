"""Забираем новые сообщения из Wappi по API (без переключения webhook —
старая система продолжает получать сообщения как раньше).

Профили в .env: WAPPI_PROFILE_WA / _TG / _MAX (или WAPPI_PROFILES=wa:<id>,tg:<id>,max:<id>).

WhatsApp умеет отдавать сообщения сразу из всех чатов (/api/sync/messages/all/get).
У Telegram и MAX такого запроса нет: берём список чатов (chats/get), оставляем
группы, где были новые сообщения, и забираем сообщения каждой (messages/get).
Сообщения прочитанными НЕ отмечаем (mark_all=false) — в ваших чатах ничего не меняется.
"""
from __future__ import annotations

import gzip
import json
import logging
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from . import agent, config, db, ingest, media, region, rules

log = logging.getLogger(__name__)

BASE = "https://wappi.pro"
PREFIX = {"wa": "/api/sync", "tg": "/tapi/sync", "max": "/maxapi/sync"}
PAGE = 400          # WhatsApp: сообщений за запрос
CHAT_PAGE = 100     # Telegram/MAX: сообщений чата за запрос (максимум API)
CHATS_PAGE = 200    # Telegram/MAX: чатов за запрос
MAX_PAGES = 50
CHAT_RECHECK_SECONDS = 180
_shown_fields: set[str] = set()
errors: dict[str, str] = {}  # профиль → последняя ошибка в этом цикле (для уведомлений)


class WappiError(Exception):
    pass


def _get(path: str, params: dict, token: str) -> dict | list:
    url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
    headers = {"Authorization": token, "Accept": "application/json", "Accept-Encoding": "gzip"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        if resp.headers.get("Content-Encoding", "").strip().lower() == "gzip":
            with gzip.GzipFile(fileobj=resp) as decoded:
                return json.load(decoded)
        return json.load(resp)


# 26.10 («Wappi tg не отвечает 1295 мин: peer not found»): ошибка ОДНОГО чата (номер вышел из группы, группу удалили) —
# не сбой всего номера. Такой чат пропускаем сутки (потом пробуем снова), в письмо о сбое Wappi он не попадает.
DEAD_CHAT_S = 86400
_dead_chats: dict[tuple[str, str], float] = {}
chat_errors: dict[str, str] = {}


def _call(profile: str, path: str, params: dict, token: str, chat: str | None = None) -> dict | list | None:
    """Запрос к Wappi; при ошибке пишет понятную строку в журнал и возвращает None.
    chat — запрос сообщений одного чата: его ошибка не считается сбоем номера (errors), только chat_errors."""
    try:
        return _get(path, params, token)
    except urllib.error.HTTPError as e:
        try:
            if e.headers and e.headers.get("Content-Encoding", "").strip().lower() == "gzip":
                with gzip.GzipFile(fileobj=e) as decoded:
                    body = decoded.read(300)
            else:
                body = e.read(300)
        except (OSError, EOFError):
            body = b""
        hint = ""
        if b"token" in body.lower():
            hint = " — Wappi не принял токен: проверьте WAPPI_TOKEN_* в .env"
        elif e.code == 404:
            hint = " — такого адреса нет в Wappi"
        if chat is not None and e.code in (400, 403, 404):   # чат недоступен номеру — пропустить его на сутки
            _dead_chats[(profile, chat)] = time.time()
            chat_errors[f"{profile}:{chat}"] = f"HTTP {e.code} {body.decode(errors='replace')[:200]}"
            log.warning("Wappi %s: чат %s недоступен (%s) — пропускаю сутки", profile, chat, body[:120])
            return None
        log.error("Wappi %s %s: HTTP %s %s%s", profile, path, e.code, body, hint)
        errors[profile] = f"HTTP {e.code} {body.decode(errors='replace')}{hint}"
    except (OSError, EOFError, ValueError) as e:
        log.error("Wappi %s %s: %s", profile, path, e)
        errors[profile] = str(e)
    return None


def _list(payload, keys: tuple[str, ...]) -> list[dict]:
    if isinstance(payload, list):
        return payload
    for key in keys:
        v = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(v, list):
            return v
    return []


def _ts(v) -> int | None:
    """Время в секундах (MAX отдаёт миллисекунды)."""
    try:
        n = int(float(v))
    except (TypeError, ValueError, OverflowError):
        if not isinstance(v, str):
            return None
        try:
            parsed = datetime.fromisoformat(v)
        except ValueError:
            return None
        return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp())
    return n // 1000 if n > 10**11 else n


def _is_group(source: str, m: dict) -> bool:
    chat = str(m.get("chatId") or m.get("chat_id") or m.get("id") or "")
    if source == "wa":
        return chat.endswith("@g.us")
    if m.get("isGroup") or m.get("is_group"):
        return True
    ctype = str(m.get("chat_type") or m.get("chatType") or m.get("type") or "").lower()
    if ctype in ("group", "supergroup", "channel", "chat"):
        return True
    return chat.startswith("-")


def _text(m: dict) -> str:
    for k in ("body", "text", "caption", "message"):
        v = m.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return media.caption(m)   # фото с подписью: текст объявления — в подписи (у WhatsApp — body.caption)


def _sender_phone(m: dict, source: str = "wa") -> str | None:
    for key in ("sender_phone", "senderPhone", "from_phone", "phone"):
        if phone := rules.contact_phone(str(m.get(key) or "")):
            return phone[1:]
    for key in ("sender", "author", "from"):
        value = m.get(key)
        if isinstance(value, dict):
            value = value.get("phone") or value.get("phone_number")
        elif source != "wa" and not str(value or "").strip().startswith("+"):
            continue   # Telegram и MAX могут передавать числовой ID вместо телефона
        if phone := rules.contact_phone(str(value or "")):
            return phone[1:]
    return None


def _since(cursor: int) -> str:
    return datetime.fromtimestamp(cursor - 300, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _store(conn: sqlite3.Connection, source: str, profile_id: str, m: dict,
           chat_id: str | None = None, chat_name: str | None = None, group: bool | None = None) -> tuple[bool, int | None]:
    """Сохранить одно сообщение. Возвращает (добавлено, время)."""
    ts = _message_time(m)
    if m.get("fromMe") and not config.WAPPI_INCLUDE_FROM_ME:
        return False, ts
    is_group = group if group is not None else _is_group(source, m)
    if not is_group and source in config.VERIFY_CHANNELS and _verify_pending(conn):
        _check_code(conn, profile_id, source, m, chat_id)
    if _verify_only["on"]:   # сбор на паузе — только коды подтверждения, объявления не сохраняем
        return False, ts
    if config.WAPPI_GROUPS_ONLY and not is_group:
        return False, ts
    if m.get("isDeleted"):
        return False, ts
    text = _text(m)
    is_photo = is_group and media.kind(m) == "image"
    if len(text) < 30 and not is_photo:
        return False, ts
    cid = str(chat_id or m.get("chatId") or m.get("chat_id") or "")
    chat_name = (chat_name or m.get("chat_name") or m.get("chatName") or m.get("chat_title")
                 or region.chat_name(conn, source, cid))
    if region.is_excluded(conn, source, cid, chat_name):   # чат другого города или отключён в админке
        return False, ts
    sender = _sender_phone(m, source)
    msg_id = str(m.get("id") or "")
    mid = None
    if len(text) >= 30:
        mid = ingest.add_message(
            conn, source=source, text=text, ts=ts or int(time.time()), profile_id=profile_id, chat_id=cid,
            chat_name=chat_name, msg_id=msg_id, sender=sender, sender_name=m.get("senderName"),
            commit=False, track_edits=bool(ts and msg_id),
        )
    if is_photo:
        media.remember(conn, source, profile_id, cid, sender, msg_id, ts, caption_id=mid)
    return bool(mid), ts


_pending_cache: dict = {"t": 0.0, "v": False}
_verify_only: dict = {"on": False}
_check_lock = threading.Lock()
# Что недавно пришло в личку с цифрами — чтобы кнопка «Я отправил — проверить» могла объяснить, что не так
seen_codes: list[dict] = []


def _verify_pending(conn) -> bool:
    """Есть ли агенты, ждущие подтверждения номера (проверяем не чаще раза в 20 с)."""
    if time.time() - _pending_cache["t"] > 20:
        _pending_cache.update(t=time.time(), v=agent.has_pending(conn))
    return _pending_cache["v"]


def _personal_phone(m: dict, chat_id: str | None) -> str | None:
    """Номер собеседника в личном чате: WhatsApp — «79181234567@c.us», у MAX/Telegram — поле с телефоном."""
    for k in ("phone", "sender_phone", "senderPhone", "from_phone", "_chat_phone"):
        if m.get(k) and _sender_phone({"from": str(m[k])}):
            return str(m[k])
    for k in ("sender", "from", "author", "contact"):
        v = m.get(k)
        if isinstance(v, dict) and (v.get("phone") or v.get("phone_number")):
            return str(v.get("phone") or v.get("phone_number"))
    return _sender_phone(m) or _sender_phone({"from": chat_id or m.get("chatId") or m.get("chat_id") or ""})


def _check_code(conn, profile_id: str, source: str, m: dict, chat_id: str | None) -> None:
    text = _text(m)
    if not text or len(text) > 200 or not any(ch.isdigit() for ch in text):
        return
    _show_fields(f"{source}:{profile_id}", "личное сообщение", m)
    phone = _personal_phone(m, chat_id)
    ok = agent.check_message(conn, phone, text)
    seen_codes.append({"t": time.time(), "source": source, "phone": phone,
                       "codes": re.findall(r"(?<!\d)(\d{6})(?!\d)", text), "ok": ok})
    del seen_codes[:-50]
    if ok:
        log.info("Номер агента подтверждён через %s", source)
        _pending_cache["t"] = 0
    elif phone is None:
        log.warning("Код подтверждения пришёл в %s, но номер отправителя не найден в полях: %s", source, sorted(m))


def _show_fields(profile: str, what: str, obj: dict) -> None:
    key = f"{profile}:{what}"
    if key not in _shown_fields:  # один раз после запуска — для проверки формата
        _shown_fields.add(key)
        log.info("Wappi %s: пример полей (%s): %s", profile, what, sorted(obj.keys()))


def _message_time(message):
    return max((value for k in ("timestamp", "time", "edit_date", "edited_at")
                if (value := _ts(message.get(k))) is not None), default=None)


def _fresh(m: dict, cursor: int) -> bool:
    ts = _message_time(m)
    return ts is None or ts >= cursor - 300


def _poll_messages(conn, profile, source, profile_id, token, cursor, *, chat_id=None, chat_name=None, personal=None):
    """Курсор подтверждается после успешного обхода окна, сохранённые страницы повторять безопасно."""
    size = PAGE if chat_id is None else CHAT_PAGE
    path = f"{PREFIX[source]}/messages/{'all/get' if chat_id is None else 'get'}"
    added = received = 0
    newest = cursor
    for page in range(MAX_PAGES):
        params = {"profile_id": profile_id, "limit": size, "offset": page * size,
                  "date": _since(cursor), "order": "desc"}
        if chat_id is not None:
            params.update(chat_id=chat_id, mark_all="false")
        db.flush(conn)
        payload = _call(profile, path, params, token, chat=chat_id)
        if payload is None:
            return added, received, cursor, False
        if not isinstance(payload, list) and not (
                isinstance(payload, dict) and any(isinstance(payload.get(key), list)
                                                  for key in ("messages", "data", "result"))):
            log.warning("Wappi %s: неожиданный формат списка сообщений, позиция сохранена", profile)
            return added, received, cursor, False
        batch = _list(payload, ("messages", "data", "result"))
        if batch:
            _show_fields(profile, "сообщение", batch[0])
        fresh = [m for m in batch if _fresh(m, cursor)]
        received += len(fresh)
        # Во время HTTP-запросов транзакция закрыта. Пишем пачками по 40, чтобы оставить время вебу.
        for start in range(0, len(fresh), 40):
            with conn:
                for message in fresh[start:start + 40]:
                    if personal is not None and not message.get("_chat_phone"):
                        message = {**message, "_chat_phone": _chat_phone(personal)}
                    ok, ts = _store(conn, source, profile_id, message, chat_id=chat_id, chat_name=chat_name,
                                    group=None if chat_id is None else personal is None)
                    added += ok
                    newest = max(newest, ts or 0)
        if len(batch) < size or chat_id is None and len(fresh) < len(batch):
            return added, received, newest, True
    log.warning("Wappi %s: окно сообщений не дочитано за %d страниц, позиция сохранена", profile, MAX_PAGES)
    return added, received, cursor, False


def _poll_all_messages(conn, profile, source, profile_id, token, cursor) -> tuple[int, int, int]:
    """WhatsApp отдаёт единый хронологический поток всех чатов профиля."""
    added, received, newest, _ = _poll_messages(conn, profile, source, profile_id, token, cursor)
    return added, received, newest


def _poll_by_chats(conn, profile, source, profile_id, token, cursor) -> tuple[int, int, int]:
    """Telegram/MAX: непрочитанный чат сохраняет свою позицию независимо от остальных."""
    verify_only = _verify_only["on"]
    now = int(time.time())
    bootstrap = cursor
    cursors = {}
    if not verify_only:
        key = f"wappi_chat_bootstrap:{profile}"
        value = db.get_state(conn, key)
        if value is None:
            db.set_state(conn, key, str(cursor))
        else:
            bootstrap = max(int(value), now - config.WAPPI_BACKFILL_HOURS * 3600)
        cursors = {r["chat_id"]: (r["cursor"], r["checked_at"]) for r in conn.execute(
            "SELECT chat_id,cursor,checked_at FROM wappi_chat_cursors WHERE profile=?", (profile,))}

    chats = {}
    for page in range(10):
        params = {"profile_id": profile_id, "limit": CHATS_PAGE, "offset": page * CHATS_PAGE,
                  "show_all": "true", "order": "desc"}
        db.flush(conn)
        payload = _call(profile, f"{PREFIX[source]}/chats/get", params, token)
        if payload is None:
            break     # уже найденные чаты всё равно можно безопасно прочитать
        batch = _list(payload, ("dialogs", "chats", "data", "result"))
        if batch:
            _show_fields(profile, "чат", batch[0])
        with conn:
            for chat in batch:
                chat_id = str(chat.get("id") or chat.get("chatId") or chat.get("chat_id") or "")
                if not chat_id:
                    continue
                name = chat.get("name") or chat.get("title") or chat.get("chat_name")
                if not verify_only:
                    region.save_chat(conn, source, chat_id, name, _chat_link(source, chat))
                is_group = _is_group(source, chat)
                last = _ts(chat.get("last_timestamp") or chat.get("last_time") or chat.get("timestamp"))
                if is_group:
                    if verify_only or region.is_excluded(conn, source, chat_id, name):
                        continue
                    since, checked = cursors.get(chat_id, (bootstrap, 0))
                    if last is not None:
                        if last < since - 300:
                            continue
                        if checked and last <= since and (now - checked < CHAT_RECHECK_SECONDS or now - last > 3600):
                            continue
                else:
                    if source not in config.VERIFY_CHANNELS or not _verify_pending(conn):
                        continue
                    since = cursor
                    if last is not None and last < since - 300:
                        continue
                chats[chat_id] = (chat, name, since, is_group)
        if len(batch) < CHATS_PAGE:
            break

    added = received = 0
    newest = cursor
    for chat_id, (chat, name, since, is_group) in chats.items():
        if time.time() - _dead_chats.get((profile, chat_id), 0) < DEAD_CHAT_S:
            continue
        if is_group and chat_id not in cursors:
            with conn:
                conn.execute("INSERT OR IGNORE INTO wappi_chat_cursors VALUES (?,?,?,0)", (profile, chat_id, since))
        got, read, last, complete = _poll_messages(conn, profile, source, profile_id, token, since,
                                                  chat_id=chat_id, chat_name=name, personal=None if is_group else chat)
        added += got
        received += read
        newest = max(newest, last)
        if is_group and complete:
            with conn:
                conn.execute("""UPDATE wappi_chat_cursors SET cursor=MAX(cursor,?),checked_at=?
                                WHERE profile=? AND chat_id=?""", (last, now, profile, chat_id))
        if complete:
            chat_errors.pop(f"{profile}:{chat_id}", None)
        time.sleep(0.2)  # бережно к Wappi
    return added, received, newest


def _chat_phone(c: dict) -> str | None:
    for k in ("phone", "contact_phone", "phone_number"):
        if c.get(k):
            return str(c[k])
    contact = c.get("contact")
    if isinstance(contact, dict):
        return contact.get("phone") or contact.get("phone_number")
    return None


def _chat_link(source: str, c: dict) -> str | None:
    """Ссылка на чат: приглашение (если Wappi отдаёт) или публичный @username в Telegram."""
    for k in ("invite_link", "inviteLink", "link", "url"):
        v = c.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
    code = c.get("inviteCode") or c.get("invite_code")
    if source == "wa" and isinstance(code, str) and code:
        return f"https://chat.whatsapp.com/{code}"
    user = c.get("username") or c.get("userName")
    if source == "tg" and isinstance(user, str) and user:
        return f"https://t.me/{user.lstrip('@')}"
    return None


def _chat_title(c: dict) -> str | None:
    for k in ("name", "title", "subject", "chat_name", "chatName", "formattedTitle"):
        v = c.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    contact = c.get("contact")
    if isinstance(contact, dict):
        return contact.get("name") or contact.get("pushname")
    return None


def refresh_chat_names(conn: sqlite3.Connection, every_h: int = 6) -> int | None:
    """WhatsApp: названия групп из списка чатов (в сообщениях их нет). Раз в every_h часов; None — ещё рано."""
    if time.time() - float(db.get_state(conn, "chat_names_at") or 0) < every_h * 3600:
        return None
    db.set_state(conn, "chat_names_at", str(int(time.time())))
    saved = 0
    for profile in config.WAPPI_PROFILES:
        source, _, profile_id = profile.partition(":")
        token = config.WAPPI_TOKENS.get(source)
        if source != "wa" or not token:
            continue
        for page in range(20):
            db.flush(conn)
            payload = _call(profile, f"{PREFIX[source]}/chats/get",
                            {"profile_id": profile_id, "limit": CHATS_PAGE, "offset": page * CHATS_PAGE, "show_all": "true"},
                            token)
            if payload is None:
                break
            batch = _list(payload, ("dialogs", "chats", "data", "result"))
            if batch:
                _show_fields(profile, "чат", batch[0])
            for c in batch:
                cid = str(c.get("id") or c.get("chatId") or c.get("chat_id") or "")
                name = _chat_title(c)
                if cid and name:
                    region.save_chat(conn, source, cid, name, _chat_link(source, c))
                    saved += 1
            if len(batch) < CHATS_PAGE:
                break
    conn.commit()
    log.info("Wappi: названия чатов обновлены (%d)", saved)
    return saved


def poll_profile(conn: sqlite3.Connection, profile: str) -> int:
    """Забрать новые сообщения одного профиля. Возвращает число новых."""
    source, _, profile_id = profile.partition(":")
    if source not in PREFIX or not profile_id:
        log.error("Неверный профиль Wappi «%s», ожидается wa:<id>, tg:<id> или max:<id>", profile)
        return 0
    token = config.WAPPI_TOKENS.get(source)
    if not token:
        log.error("Нет токена Wappi для «%s»: задайте WAPPI_TOKEN_%s в .env", profile, source.upper())
        return 0
    state_key = f"wappi_{'verify_' if _verify_only['on'] else ''}cursor:{profile}"
    cursor = int(db.get_state(conn, state_key) or 0)
    if not cursor:
        # проверка кодов — только свежая личка (15 мин), сбор — история за WAPPI_BACKFILL_HOURS
        cursor = int(time.time()) - (900 if _verify_only["on"] else config.WAPPI_BACKFILL_HOURS * 3600)

    poll = _poll_all_messages if source == "wa" else _poll_by_chats
    added, received, newest = poll(conn, profile, source, profile_id, token, cursor)
    if newest > cursor:
        db.set_state(conn, state_key, str(newest))
    log.info("Wappi %s: получено %d, новых объявлений-кандидатов %d", profile, received, added)
    return added


def poll_verify_only(conn: sqlite3.Connection) -> int:
    """Сбор из чатов на паузе, но агенты ждут подтверждения номера: читаем только личку с кодами «1+1-XXXXXX»
    (отдельный курсор — когда сбор включат, объявления из групп за это время не потеряются)."""
    if not _verify_pending(conn) or not config.WAPPI_PROFILES or not any(config.WAPPI_TOKENS.values()):
        return 0
    _verify_only["on"] = True
    try:
        for p in config.WAPPI_PROFILES:
            if p.partition(":")[0] in config.VERIFY_CHANNELS:
                poll_profile(conn, p)
    finally:
        _verify_only["on"] = False
    return 1


def check_now(conn: sqlite3.Connection) -> dict:
    """Кнопка «Я отправил — проверить»: сразу читаем личку нашего номера (не ждём фонового цикла)."""
    profiles = [p for p in config.WAPPI_PROFILES
                if p.partition(":")[0] in config.VERIFY_CHANNELS and config.WAPPI_TOKENS.get(p.partition(":")[0])]
    if not profiles:
        return {"configured": False, "errors": []}
    _pending_cache.update(t=time.time(), v=True)
    if not _check_lock.acquire(timeout=30):   # другой агент уже проверяет — его проверка прочтёт и наше сообщение
        return {"configured": True, "errors": []}
    try:
        for p in profiles:
            errors.pop(p, None)
        was, _verify_only["on"] = _verify_only["on"], True
        try:
            for p in profiles:
                poll_profile(conn, p)
        finally:
            _verify_only["on"] = was
        return {"configured": True, "errors": [errors[p] for p in profiles if p in errors]}
    finally:
        _check_lock.release()


def poll_active_profile(conn: sqlite3.Connection, profile: str) -> int:
    errors.pop(profile, None)
    try:
        return poll_profile(conn, profile)
    except sqlite3.OperationalError as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xff
        if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        conn.rollback()
        errors[profile] = "SQLite занята, профиль повторится в следующем цикле."
        log.warning("Сбор %s: SQLite занята, профиль повторится", profile.partition(":")[0])
        return 0


def poll_all(conn: sqlite3.Connection) -> int:
    errors.clear()
    if not config.WAPPI_PROFILES or not any(config.WAPPI_TOKENS.values()):
        return 0
    return sum(poll_active_profile(conn, profile) for profile in config.WAPPI_PROFILES)
