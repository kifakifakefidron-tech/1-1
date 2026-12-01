"""Какие чаты не берём.

1) Автоматически — чаты других городов (Сочи, Адлер, Сириус, Туапсе…): BLOCKED_PLACES в .env,
   по названию чата и по населённому пункту объекта.
2) Вручную — админка → «Чаты»: любой чат можно отключить («не брать») и включить обратно.

Сообщения из отключённых чатов не разбираются, а объекты, которые присылали ТОЛЬКО туда,
скрываются (hidden_reason='chat'). Если чат включить обратно — такие объекты возвращаются.
Название чата WhatsApp Wappi в сообщениях не присылает — берём из списка чатов (wappi.refresh_chat_names)."""
from __future__ import annotations

import re
import sqlite3
import time
from functools import lru_cache

from . import config
from .textnorm import words


@lru_cache(maxsize=1)
def _rx() -> re.Pattern | None:
    places = [words(p) for p in config.BLOCKED_PLACES if words(p)]
    if not places:
        return None
    return re.compile(r"(?:^|\s)(?:" + "|".join(re.escape(p) for p in places) + r")([а-яa-z]*)")


# 24.10: «Ставропольская», «Ростовское шоссе», «Новороссийская», «Анапская», «Крымская», «Сочинская» — улицы и районы
# Краснодара, а не другой город: прилагательное («-ская/-ское…») чат и объект не отсекает (чат «ЮМР Ставропольская аренда»)
_ADJ = re.compile(r"(?:с|ск|ьск|инск|овск|ийск)?(?:ая|ой|ое|ого|ую|ий|им|их|ие|ом|ей|ую)$")


def is_foreign(name: str | None) -> bool:
    """Название чата или населённого пункта относится к другому городу/побережью."""
    rx = _rx()
    if not (name and rx):
        return False
    for m in rx.finditer(words(name)):
        rest = m.group(1)
        word = m.group(0).strip()
        if rest and _ADJ.search(word) and re.search(r"ск(?:ая|ой|ое|ого|ую|ий|им|их|ие|ом)$", word):
            continue   # прилагательное — улица/шоссе Краснодара
        return True
    return False


_blocked: dict = {"t": 0.0, "set": set()}


def blocked_set(conn: sqlite3.Connection, fresh: bool = False) -> set[tuple[str, str]]:
    """Чаты, отключённые вручную (кэш на минуту)."""
    if fresh or time.time() - _blocked["t"] > 60:
        _blocked.update(t=time.time(), set={(r[0], r[1]) for r in conn.execute(
            "SELECT source, chat_id FROM chats WHERE blocked = 1")})
    return _blocked["set"]


def is_excluded(conn: sqlite3.Connection, source: str, chat_id: str | None, name: str | None) -> bool:
    return is_foreign(name) or (source, chat_id or "") in blocked_set(conn)


def chat_name(conn: sqlite3.Connection, source: str, chat_id: str | None) -> str | None:
    if not chat_id:
        return None
    row = conn.execute("SELECT name FROM chats WHERE source = ? AND chat_id = ?", (source, chat_id)).fetchone()
    return row[0] if row else None


def save_chat(conn: sqlite3.Connection, source: str, chat_id: str, name: str | None, link: str | None = None) -> None:
    if not chat_id or not name:
        return
    foreign = int(is_foreign(name))
    previous = conn.execute("SELECT name,foreign_place,link FROM chats WHERE source=? AND chat_id=?",
                            (source, chat_id)).fetchone()
    if previous and previous[0] == name and previous[1] == foreign and (link is None or previous[2] == link):
        return
    conn.execute("""INSERT INTO chats (source, chat_id, name, foreign_place, link) VALUES (?,?,?,?,?)
                    ON CONFLICT(source, chat_id) DO UPDATE SET name = excluded.name,
                    foreign_place = excluded.foreign_place, link = COALESCE(excluded.link, chats.link)""",
                 (source, chat_id, name, foreign, link))


def hide_foreign(conn: sqlite3.Connection) -> dict:
    """Проставить названия чатов в старые сообщения, не разбирать сообщения из отключённых чатов,
    скрыть объекты, которые присылали только туда (или с населённым пунктом из списка)."""
    conn.execute("""INSERT OR IGNORE INTO chats (source, chat_id, name, foreign_place)
                    SELECT source, chat_id, MAX(chat_name), 0 FROM messages
                    WHERE chat_id IS NOT NULL AND chat_id != '' AND source IN ('wa', 'tg', 'max') GROUP BY 1, 2""")
    conn.execute("""UPDATE chats SET name = (SELECT MAX(m.chat_name) FROM messages m
                        WHERE m.source = chats.source AND m.chat_id = chats.chat_id)
                    WHERE name IS NULL OR name = ''""")
    conn.execute("""UPDATE messages SET chat_name = (SELECT c.name FROM chats c
                        WHERE c.source = messages.source AND c.chat_id = messages.chat_id)
                    WHERE (chat_name IS NULL OR chat_name = '') AND EXISTS (SELECT 1 FROM chats c
                        WHERE c.source = messages.source AND c.chat_id = messages.chat_id AND c.name IS NOT NULL)""")
    blocked = blocked_set(conn, fresh=True)
    conn.create_function("excluded_chat", 3, lambda s, cid, n: int(is_foreign(n) or (s, cid or "") in blocked),
                         deterministic=True)
    bad_msgs = "SELECT id FROM messages WHERE excluded_chat(source, chat_id, chat_name) = 1"
    skipped = conn.execute(f"UPDATE messages SET status = 'skipped', error = 'чат исключён' "
                           f"WHERE status = 'new' AND id IN ({bad_msgs})").rowcount
    hidden = conn.execute(f"""UPDATE listings SET is_active = 0, hidden_reason = 'chat'
        WHERE is_active = 1 AND source = 'chat'
        AND EXISTS (SELECT 1 FROM listing_events e WHERE e.listing_id = listings.id AND e.message_id IN ({bad_msgs}))
        AND NOT EXISTS (SELECT 1 FROM listing_events e JOIN messages m ON m.id = e.message_id
                        WHERE e.listing_id = listings.id AND excluded_chat(m.source, m.chat_id, m.chat_name) = 0)""").rowcount
    for r in conn.execute("SELECT id, settlement FROM listings WHERE is_active = 1 AND source = 'chat' "
                          "AND settlement IS NOT NULL").fetchall():
        if is_foreign(r["settlement"]):   # 10.11: не снимаем — район «Не Краснодар» (фильтр районов)
            conn.execute("""UPDATE listings SET district = ?, district_src = 'foreign', extra_districts = '[]' WHERE id = ?
                            AND COALESCE(admin_fixed, 0) = 0 AND COALESCE(district, '') != ?""", (NOT_KRD, r["id"], NOT_KRD))
    conn.commit()
    return {"skipped": skipped, "hidden": hidden}


def _retry(fn, tries: int = 4):
    """База может быть на секунду занята фоновой работой — пробуем ещё раз, а не падаем с ошибкой."""
    for i in range(tries):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or i == tries - 1:
                raise
            time.sleep(1.5)


def set_blocked(conn: sqlite3.Connection, source: str, chat_id: str, blocked: bool) -> dict:
    """Админ отключил/включил чат. Пересчитываются только объекты этого чата — быстро."""
    def work() -> dict:
        try:
            now = int(time.time())
            conn.execute("""INSERT INTO chats (source, chat_id, blocked, blocked_at) VALUES (?,?,?,?)
                            ON CONFLICT(source, chat_id) DO UPDATE SET blocked = excluded.blocked,
                            blocked_at = excluded.blocked_at, purged_at = NULL""",
                         (source, chat_id, int(blocked), now if blocked else None))
            bl = blocked_set(conn, fresh=True)
            # Объекты, которые хоть раз приходили из этого чата
            ids = [r[0] for r in conn.execute(
                """SELECT DISTINCT e.listing_id FROM listing_events e JOIN messages m ON m.id = e.message_id
                   WHERE m.source = ? AND m.chat_id = ?""", (source, chat_id))]
            changed = 0
            for lid in ids:
                srcs = conn.execute("""SELECT m.source, m.chat_id, m.chat_name FROM listing_events e
                                       JOIN messages m ON m.id = e.message_id WHERE e.listing_id = ?""", (lid,)).fetchall()
                only_bad = all(is_foreign(r[2]) or (r[0], r[1] or "") in bl for r in srcs)
                if blocked and only_bad:
                    changed += conn.execute("UPDATE listings SET is_active = 0, hidden_reason = 'chat' "
                                            "WHERE id = ? AND is_active = 1 AND source = 'chat'", (lid,)).rowcount
                elif not blocked and not only_bad:
                    changed += conn.execute(
                        "UPDATE listings SET is_active = 1, hidden_reason = NULL WHERE id = ? AND hidden_reason = 'chat' "
                        "AND last_seen >= ?", (lid, int(time.time()) - config.STALE_DAYS * 86400)).rowcount
            if blocked:
                conn.execute("UPDATE messages SET status = 'skipped', error = 'чат исключён' "
                             "WHERE source = ? AND chat_id = ? AND status = 'new'", (source, chat_id))
            else:
                conn.execute("UPDATE messages SET status = 'new', error = NULL WHERE source = ? AND chat_id = ? "
                             "AND status = 'skipped' AND error = 'чат исключён'", (source, chat_id))
            conn.commit()
            return {"hidden" if blocked else "returned": changed}
        except Exception:
            conn.rollback()
            raise
    return _retry(work)


def _link(source: str, chat_id: str, link: str | None) -> str | None:
    if link:
        return link
    if source == "tg" and chat_id and not chat_id.lstrip("-").isdigit():
        return f"https://t.me/{chat_id.lstrip('@')}"
    return None


def chats_for_admin(conn: sqlite3.Connection) -> list[dict]:
    """Все чаты: сколько сообщений, сколько объектов на сайте, когда было последнее, ссылка (если есть)."""
    stats = {(r[0], r[1]): (r[2], r[3], r[4]) for r in conn.execute(
        "SELECT source, chat_id, COUNT(*), MAX(ts), MAX(chat_name) FROM messages GROUP BY 1, 2")}
    objs = {(r[0], r[1]): r[2] for r in conn.execute(
        """SELECT m.source, m.chat_id, COUNT(DISTINCT e.listing_id) FROM listing_events e
           JOIN messages m ON m.id = e.message_id JOIN listings l ON l.id = e.listing_id AND l.is_active = 1
           GROUP BY 1, 2""")}
    out = []
    registry = {(r["source"], r["chat_id"]): dict(r) for r in conn.execute("SELECT * FROM chats")}
    known = registry.keys() | {k for k in stats if k[0] in ("wa", "tg", "max") and k[1]}
    for key in known:
        r = registry.get(key, {})
        source, chat_id = key
        n, last, msg_name = stats.get(key, (0, None, None))
        name = r.get("name") or msg_name
        out.append({"source": source, "chat_id": chat_id, "name": name, "blocked": r.get("blocked", 0),
                    "purged": bool(r.get("purged_at")),
                    "foreign": is_foreign(name), "messages": n, "last_ts": last, "listings": objs.get(key, 0),
                    "link": _link(source, chat_id, r.get("link"))})
    out.sort(key=lambda c: (-c["listings"], -c["messages"], c["name"] or "я"))
    return out


def chat_preview(conn: sqlite3.Connection, source: str, chat_id: str) -> dict:
    """Последние сообщения и объекты чата — чтобы решить, нужен ли он, не заходя в мессенджер."""
    msgs = [dict(r) for r in conn.execute(
        """SELECT ts, sender_name, substr(text, 1, 600) AS text, status FROM messages
           WHERE source = ? AND chat_id = ? ORDER BY ts DESC LIMIT 8""", (source, chat_id))]
    objs = [dict(r) for r in conn.execute(
        """SELECT DISTINCT l.id, l.title, l.price, l.deal, l.is_active, l.complex, l.district, l.street FROM listing_events e
           JOIN messages m ON m.id = e.message_id JOIN listings l ON l.id = e.listing_id
           WHERE m.source = ? AND m.chat_id = ? ORDER BY l.last_seen DESC LIMIT 20""", (source, chat_id))]
    return {"messages": msgs, "listings": objs}


PURGE_AFTER_S = 600   # 10 минут на «Отменить», потом сообщения отключённого чата удаляются


def purge_blocked(conn: sqlite3.Connection, now: int | None = None) -> dict:
    """Чистка отключённых чатов (из фонового цикла).

    Удаляем сообщения отключённого чата, которые НЕ повторялись в других (включённых) чатах.
    Объекты, которые присылали и в другие чаты, остаются — их сообщения из других чатов не трогаем.
    Объекты, которые были ТОЛЬКО в отключённых чатах, удаляются вместе с историей."""
    now = int(now or time.time())
    bl = blocked_set(conn, fresh=True)
    done = {"chats": 0, "messages": 0, "listings": 0}
    for ch in conn.execute("""SELECT source, chat_id FROM chats WHERE blocked = 1 AND purged_at IS NULL
                              AND COALESCE(blocked_at, 0) < ?""", (now - PURGE_AFTER_S,)).fetchall():
        src, cid = ch["source"], ch["chat_id"]
        # Объекты, которые были только в отключённых чатах — удаляем совсем
        for (lid,) in conn.execute("""SELECT DISTINCT e.listing_id FROM listing_events e JOIN messages m ON m.id = e.message_id
                                       WHERE m.source = ? AND m.chat_id = ?""", (src, cid)).fetchall():
            srcs = conn.execute("""SELECT m.source, m.chat_id, m.chat_name FROM listing_events e
                                   JOIN messages m ON m.id = e.message_id WHERE e.listing_id = ?""", (lid,)).fetchall()
            row = conn.execute("SELECT source, owner_user_id FROM listings WHERE id = ?", (lid,)).fetchone()
            if row is None or row["source"] != "chat" or row["owner_user_id"]:
                continue   # фид партнёра и объекты, которыми управляет агент, не трогаем
            if all(is_foreign(r[2]) or (r[0], r[1] or "") in bl for r in srcs):
                conn.execute("DELETE FROM listings_fts WHERE rowid = ?", (lid,))
                conn.execute("DELETE FROM listing_events WHERE listing_id = ?", (lid,))
                conn.execute("DELETE FROM favorites WHERE listing_id = ?", (lid,))
                conn.execute("DELETE FROM listings WHERE id = ?", (lid,))
                done["listings"] += 1
        # Сообщения этого чата, текст которых не встречался в других включённых чатах
        ids = [r[0] for r in conn.execute(
            """SELECT m.id FROM messages m WHERE m.source = ? AND m.chat_id = ?
               AND NOT EXISTS (SELECT 1 FROM messages o WHERE o.text_hash = m.text_hash AND o.id != m.id
                               AND NOT (o.source = m.source AND o.chat_id = m.chat_id))""", (src, cid))]
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            q = ",".join("?" * len(part))
            conn.execute(f"UPDATE listing_events SET message_id = NULL WHERE message_id IN ({q})", part)
            conn.execute(f"DELETE FROM messages WHERE id IN ({q})", part)
        done["messages"] += len(ids)
        conn.execute("UPDATE chats SET purged_at = ? WHERE source = ? AND chat_id = ?", (now, src, cid))
        done["chats"] += 1
    conn.commit()
    return done


def unhide_streets(conn: sqlite3.Connection) -> dict:
    """24.10, один раз: чаты/посёлки с названием-улицей Краснодара («Ставропольская», «Ростовское шоссе») раньше считались
    чужим городом. Вернуть такие чаты, их пропущенные сообщения (на разбор) и объекты, скрытые только из-за них."""
    blocked = blocked_set(conn, fresh=True)
    conn.create_function("excluded_chat", 3, lambda s, cid, n: int(is_foreign(n) or (s, cid or "") in blocked),
                         deterministic=True)
    chats = conn.execute("UPDATE chats SET foreign_place = 0 WHERE foreign_place = 1 AND excluded_chat(source, chat_id, name) = 0").rowcount
    msgs = conn.execute("""UPDATE messages SET status = 'new', error = NULL
                           WHERE status = 'skipped' AND error = 'чат исключён' AND excluded_chat(source, chat_id, chat_name) = 0""").rowcount
    back = 0
    for r in conn.execute("SELECT id, settlement FROM listings WHERE is_active = 0 AND hidden_reason = 'chat' AND source = 'chat'").fetchall():
        if r["settlement"] and is_foreign(r["settlement"]):
            continue
        bad = conn.execute("""SELECT 1 FROM listing_events e JOIN messages m ON m.id = e.message_id
                              WHERE e.listing_id = ? AND excluded_chat(m.source, m.chat_id, m.chat_name) = 0 LIMIT 1""", (r["id"],)).fetchone()
        if bad:   # есть сообщение из «своего» чата — объект возвращается
            conn.execute("UPDATE listings SET is_active = 1, hidden_reason = NULL WHERE id = ?", (r["id"],))
            back += 1
    conn.commit()
    return {"chats": chats, "messages": msgs, "listings": back}


# 10.11 (отчёт проверки): объекты других городов, присланные в краснодарские чаты, — по ТЕКСТУ объявления (раньше смотрели
# только название чата и посёлок): «Адлер», «Сочи», «Москва», «вид на море», «до моря 300 м», «МКАД», «метро».
# Улицы-прилагательные Краснодара («Севастопольская», «Анапская», «Московская», «Сочинская») не считаются — как в is_foreign.
# «Переезжаю в Москву», «собственник из Сочи» — тоже не считаются (это про человека, а не про объект).
_SEA = re.compile(r"вид\w*\s+на\s+(?:море|морск)|видом\s+на\s+море|(?:до|у|к|от|возле|рядом с)\s+мор(?:я|ю|ем)\b|"
                  r"\bморе\s+(?:в\s+)?\d+\s*(?:м\b|мин|метр)|\bнабережн\w*\s+мор|первая\s+береговая|\bморск\w*\s+вид")
_MOSCOW = re.compile(r"\bмкад\b|\bметро\b|таганск\w*\s+район|\bм\.\s*таганск|новая\s+москва|подмосков")
_ABOUT_PERSON = re.compile(r"(?:(?:переезд\w*|переезжа\w*|уезжа\w*|переед\w*|из|родом|прописк\w*)\s+(?:в\s+|на\s+)?|"
                           r"(?:жк|ул|улица|пер|переулок|проезд|кп|мкр|кафе|ресторан|тц|трц)\s+)$")   # «ЖК Питер», «ТЦ Москва» — названия в Краснодаре


def foreign_text(text: str | None) -> str | None:
    """Почему объявление не про Краснодар (короткая причина) — или None."""
    if not text:
        return None
    t = words(text)
    raw = (text or "").lower().replace("ё", "е")
    rx = _rx()   # сначала город (он пойдёт в «населённый пункт»), потом «у моря» и Москва по МКАД/метро
    for m in (rx.finditer(t) if rx is not None else ()):
        word = m.group(0).strip()
        if m.group(1) and re.search(r"ск(?:ая|ой|ое|ого|ую|ий|им|их|ие|ом)$", word):
            continue   # прилагательное — улица/шоссе Краснодара
        if _ABOUT_PERSON.search(t[max(0, m.start() - 25): m.start() + 1]):
            continue
        stem = word[: len(word) - len(m.group(1) or "")]
        return _NICE.get(stem, word.capitalize())
    if _SEA.search(raw):
        return "у моря"
    if _MOSCOW.search(raw):
        return "Москва"
    return None


# основа из BLOCKED_PLACES → как писать населённый пункт
_NICE = {"сочи": "Сочи", "адлер": "Адлер", "сириус": "Сириус", "туапсе": "Туапсе", "анап": "Анапа", "геленджик": "Геленджик",
         "новороссийск": "Новороссийск", "лазаревск": "Лазаревское", "хоста": "Хоста", "дагомыс": "Дагомыс",
         "красная поляна": "Красная Поляна", "абхаз": "Абхазия", "крым": "Крым", "ялт": "Ялта", "севастопол": "Севастополь",
         "джубг": "Джубга", "архипо": "Архипо-Осиповка", "кабардинк": "Кабардинка", "витязев": "Витязево", "ейск": "Ейск",
         "темрюк": "Темрюк", "тамань": "Тамань", "ростов": "Ростов-на-Дону", "москв": "Москва", "питер": "Санкт-Петербург",
         "санкт-петербург": "Санкт-Петербург", "ставропол": "Ставрополь"}
NOT_KRD = "Не Краснодар"


def foreign_place(text: str | None) -> tuple[str, str | None] | None:
    """10.11 (Артём: «не снимать, а фильтровать как не Краснодар в районах»): (район «Не Краснодар», населённый пункт или None)."""
    why = foreign_text(text)
    if not why:
        return None
    return NOT_KRD, (None if why == "у моря" else why)


def mark_foreign(conn: sqlite3.Connection, lid: int, text: str | None) -> bool:
    """Объявление про другой город: район «Не Краснодар», город — в населённый пункт, точку ищем заново по городу.
    Объект остаётся на сайте. Правленное админом, фид и свои объекты агентов не трогаем."""
    fp = foreign_place(text)
    if not fp:
        return False
    cur = conn.execute("""UPDATE listings SET district = ?, district_src = 'foreign', extra_districts = '[]',
                          settlement = COALESCE(settlement, ?),
                          lat = CASE WHEN geo_status IN ('manual', 'feed') THEN lat ELSE NULL END,
                          lon = CASE WHEN geo_status IN ('manual', 'feed') THEN lon ELSE NULL END,
                          geo_src = CASE WHEN geo_status IN ('manual', 'feed') THEN geo_src ELSE 'foreign' END,
                          geo_status = CASE WHEN geo_status IN ('manual', 'feed') THEN geo_status ELSE 'manual' END,
                          hidden_reason = CASE WHEN hidden_reason = 'foreign' THEN NULL ELSE hidden_reason END,
                          is_active = CASE WHEN hidden_reason = 'foreign' THEN 1 ELSE is_active END
                          WHERE id = ? AND source = 'chat' AND COALESCE(admin_fixed, 0) = 0 AND COALESCE(owner_user_id, 0) = 0
                          AND COALESCE(district, '') != ?""", (fp[0], fp[1], lid, fp[0]))
    return cur.rowcount > 0


def clear_foreign_points(conn: sqlite3.Connection) -> int:
    """10.11 (Артём): «Не Краснодар» — без метки на карте (геокодер ставил их в центр Краснодара). Ручные точки админа и фид не трогаем."""
    cur = conn.execute("""UPDATE listings SET lat = NULL, lon = NULL, geo_status = 'manual', geo_src = 'foreign'
                          WHERE district = ? AND geo_status NOT IN ('manual', 'feed') AND source != 'feed'""", (NOT_KRD,))
    conn.commit()
    return cur.rowcount
