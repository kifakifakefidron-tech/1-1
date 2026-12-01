"""Объекты СТРЕЛ из фида сайта arrowsrealty.ru (Тильда, YML): с фото, описанием и ссылкой.

Фид забирается раз в FEED_HOURS часов (worker). Объект, которого больше нет в фиде,
скрывается. Объекты фида не склеиваются с объявлениями из чатов и не устаревают
сами — их актуальность определяет сайт СТРЕЛ.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import sqlite3
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter

from . import config, db, geo, geocode, learning, offers as offer_groups, parser, rules
from .ingest import _price_m2, _reindex, make_search_text, make_title
from .rules import rooms_mask

log = logging.getLogger(__name__)

# «♟Е2 КВ♟» → (тип, комнаты, планировка)
_VENDOR = [
    (r"СТУДИ", ("flat", 0, "studio")), (r"ДОМ", ("house", None, None)), (r"УЧАСТ", ("land", None, None)),
    (r"КОММЕРЦ", ("commercial", None, None)), (r"МИНИ\s*(\d)", ("flat", "n", "mini")),
    (r"(?<![А-ЯЁ])Е\s*(\d)", ("flat", "n", "euro")), (r"(\d)\s*К?\s*КВ", ("flat", "n", "classic")),
]


def _text(desc: str | None) -> str:
    t = re.sub(r"(?i)<br\s*/?>", "\n", desc or "")
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return "\n".join(ln.strip() for ln in t.splitlines() if ln.strip())


def _vendor(v: str | None) -> tuple[str | None, int | None, str | None]:
    v = (v or "").upper()
    for rx, (t, rooms, kind) in _VENDOR:
        m = re.search(rx, v)
        if m:
            return t, (int(m.group(1)) if rooms == "n" else rooms), kind
    return None, None, None


def placeholder_pictures(offers: list[ET.Element]) -> set[str]:
    """Картинки, которые стоят у многих объектов сразу, — заглушки вроде «Фото в пути»."""
    c = Counter(p.text.strip() for o in offers for p in o.findall("picture") if p.text)
    return {url for url, n in c.items() if n >= 3}


def parse_offer(o: ET.Element, skip_pictures: set[str] | frozenset = frozenset()) -> dict | None:
    text = _text(o.findtext("description"))
    if not text:
        return None
    params = {p.get("name"): (p.text or "").strip() for p in o.findall("param")}
    po = parser._build(None, text, text, None)
    otype, rooms, kind = _vendor(o.findtext("vendor"))
    otype = otype or po.type or "flat"
    if otype in ("flat", "new", "room"):
        if rooms is None:
            rooms, kind = po.rooms, po.room_kind
    else:
        rooms = kind = None
    try:
        price = float(o.findtext("price") or 0)
    except ValueError:
        price = 0
    price = int(price * 1000) if 0 < price < 100_000 else int(price) or po.price  # в фиде — тысячи
    cx = params.get("Жилой комплекс") or ""
    cx = re.sub(r"(?i)^\s*(?:жк|ж/к)\s+", "", cx).strip()
    complex_name = (geo.resolve_complex(cx).name if geo.resolve_complex(cx) else geo.pretty_name(cx)) if cx else po.complex
    if complex_name:   # «Краснодар», «Южный» — не ЖК; «Акварели-2» — то же написание, что уже в базе
        from . import geoaudit
        complex_name = None if geoaudit.is_junk_complex(complex_name) else complex_name
    lat = lon = None
    m = re.search(r"(-?\d{2}\.\d+)\s*,\s*(-?\d{2}\.\d+)", params.get("Координаты", ""))
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if 37 < lat < 41 and 43 < lon < 47:   # перепутаны местами долгота и широта
            lat, lon = lon, lat
        if geocode._km(geocode.CENTER, (lat, lon)) > geocode.MAX_KM:   # явно не Краснодар — ищем по адресу сами
            lat = lon = None
    d = po.to_dict()
    d.update(type=otype, rooms=rooms, room_kind=kind, price=price, complex=complex_name, deal="sale",
             article=(o.findtext("vendorCode") or "").strip() or rules.extract_article(text),
             description=parser.strip_phones(text), fragment=text, phones=[])
    if not d["district"] and complex_name:
        rec = geo.resolve_complex(complex_name)
        d["district"] = rec.district if rec else None
    d.update(ext_id=f"feed:{o.get('id')}", url=(o.findtext("url") or "").strip() or None,
             photos=[p.text.strip() for p in o.findall("picture")
                     if p.text and p.text.strip() not in skip_pictures][:12], lat=lat, lon=lon)
    d["title"] = make_title(d)
    return d if d["price"] else None


def check_snapshot(conn, prefix: str, incoming: set[str], now: int) -> dict | None:
    """Большое сокращение подтверждает повторная выгрузка с тем же набором позиций."""
    key = f"feed_snapshot_guard:{prefix}"
    previous = conn.execute("""SELECT COUNT(*) FROM listings
                              WHERE source='feed' AND is_active=1 AND ext_id LIKE ?""", (prefix + "%",)).fetchone()[0]
    count = len(incoming)
    if not previous or count and (previous < 20 or count * 5 >= previous * 3):
        with conn:
            conn.execute("DELETE FROM state WHERE key=?", (key,))
        return None
    fingerprint = hashlib.sha256("\n".join(sorted(incoming)).encode()).hexdigest()
    saved = json.loads(db.get_state(conn, key) or "{}")
    first_seen = saved.get("first_seen", now) if saved.get("fingerprint") == fingerprint else now
    if count and now - first_seen >= 1800:
        return None
    reason = "Выгрузка пуста" if not count else "Резко уменьшилось число позиций"
    status = {"reason": reason, "previous": previous, "incoming": count, "first_seen": first_seen,
              "fingerprint": fingerprint}
    db.set_state(conn, key, json.dumps(status, ensure_ascii=False))
    return {k: v for k, v in status.items() if k != "fingerprint"}


def sync(conn: sqlite3.Connection, xml_bytes: bytes | None = None, now: int | None = None) -> dict:
    """Загрузить фид и обновить объекты СТРЕЛ. Возвращает счётчики."""
    now = int(now or time.time())
    if xml_bytes is None:
        req = urllib.request.Request(config.FEED_URL, headers={"User-Agent": "1plus1-search/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            xml_bytes = resp.read()
    root = ET.fromstring(xml_bytes)
    offers = root.findall("./shop/offers/offer")
    seen: set[str] = set()
    added = updated = 0
    from .ingest import banned_photos
    skip = set(placeholder_pictures(offers)) | banned_photos(conn)   # заглушки и фото, которые админ удалил
    parsed = [d for offer in offers if (d := parse_offer(offer, skip))]
    articles = Counter(d["article"] for d in parsed if d["article"])
    ids = {d["ext_id"] for d in parsed}
    if issue := check_snapshot(conn, "feed:", ids, now):
        log.warning("Снимок YML отложен: %s, %d из %d", issue["reason"], issue["incoming"], issue["previous"])
        return {"offers": len(offers), "added": 0, "updated": 0, "hidden": 0, "deferred": issue}
    columns = "id, ext_id, price, lat, lon, geo_status, deal, deal_fixed, hidden_reason, price_fixed, price_wrong, photos"
    transferred = offer_groups.transferred_photos(conn)
    for d in parsed:
        seen.add(d["ext_id"])
        if conn.execute("SELECT 1 FROM banned WHERE kind = 'feed' AND key = ?", (d["ext_id"],)).fetchone():
            continue
        if d.get("complex"):   # «Акварели-2» — то же написание ЖК, что уже в базе
            from . import cxnorm
            d["complex"] = cxnorm.canonical(conn, d["complex"])
        learning.apply(conn, d)   # правки админа по ЖК/району действуют и на объекты партнёра
        d["search_text"] = make_search_text(d)
        row = conn.execute(f"SELECT {columns} FROM listings WHERE ext_id = ?",
                           (d["ext_id"],)).fetchone()
        if row is None and articles[d["article"]] == 1:
            same_article = conn.execute(f"""SELECT {columns} FROM listings WHERE source='feed'
                                           AND ext_id LIKE 'feed:%' AND article = ? LIMIT 2""", (d["article"],)).fetchall()
            if len(same_article) == 1 and same_article[0]["ext_id"] not in ids:
                row = same_article[0]
                if row["hidden_reason"] in ("admin", "phone") or conn.execute(
                    "SELECT 1 FROM banned WHERE kind='feed' AND key=?", (row["ext_id"],)
                ).fetchone():
                    continue
        if row and row["price_fixed"] and d["price"] == row["price_wrong"]:
            d["price"] = row["price"]
        if row and row["hidden_reason"] == offer_groups.MERGED_REPEAT:
            continue
        if row and (extra := transferred.get(row["id"])):
            d["photos"] = list(dict.fromkeys(d["photos"] + [url for url in offer_groups._tokens(row["photos"]) if url in extra]))
        if row and row["deal_fixed"]:   # админ сам перенёс в аренду/продажу — фид не перебивает
            d["deal"] = row["deal"]
            d["title"] = make_title(d)
            d["search_text"] = make_search_text(d)
        # точка из фида — отметка 'feed': её не перезаписывают ни геокодер, ни правки ЖК/района
        geo_st = "feed" if d["lat"] else "pending"
        if row and not d["lat"] and row["lat"] is not None and row["geo_status"] in ("learned", "ok", "approx"):
            # в фиде координат нет («Загружается»), а точку уже нашли или выучили — оставляем её
            d["lat"], d["lon"], geo_st = row["lat"], row["lon"], row["geo_status"]
        vals = (d["type"], d["deal"], d["rooms"], d["area"], d["land"], d["floor"], d["floors"], d["price"],
                _price_m2(d["price"], d["area"]), d["district"], d["complex"], d["settlement"], d["street"],
                d["house"], d["title"], d["description"], d["fragment"], d["search_text"],
                json.dumps(d["photos"], ensure_ascii=False), d["url"], d["lat"], d["lon"],
                geo_st, d["room_kind"], rooms_mask(d["room_kind"], d["rooms"]), d["article"])
        if row:
            lid = row["id"]
            conn.execute(
                """UPDATE listings SET type=?, deal=?, rooms=?, area=?, land=?, floor=?, floors=?, price=?, price_m2=?,
                       district=?, complex=?, settlement=?, street=?, house=?, title=?, description=?, fragment=?,
                       search_text=?, photos=?, url=?,
                       lat=CASE WHEN geo_status = 'manual' THEN lat ELSE ? END,
                       lon=CASE WHEN geo_status = 'manual' THEN lon ELSE ? END,
                       geo_status=CASE WHEN geo_status = 'manual' THEN 'manual' ELSE ? END, room_kind=?, rooms_mask=?,
                       article=?, ext_id=?, is_active=1,
                       last_seen=CASE WHEN price_changed THEN ? ELSE last_seen END
                   WHERE id=?""".replace("price_changed", "1" if row["price"] != d["price"] else "0"),
                vals + (d["ext_id"], now, lid))
            updated += 1
        else:
            cur = conn.execute(
                """INSERT INTO listings (type, deal, rooms, area, land, floor, floors, price, price_m2, district,
                       complex, settlement, street, house, title, description, fragment, search_text, photos, url,
                       lat, lon, geo_status, room_kind, rooms_mask, article, phones, first_seen, last_seen,
                       seen_count, is_active, source, ext_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'[]',?,?,1,1,'feed',?)""",
                vals + (now, now, d["ext_id"]))
            lid = cur.lastrowid
            added += 1
        _reindex(conn, lid, d["search_text"])
    # Телефон партнёра — как у любого агента: виден только с подпиской
    if config.FEED_PHONE:
        conn.execute("UPDATE listings SET phones = ? WHERE source = 'feed' AND ext_id LIKE 'feed:%'", (json.dumps([config.FEED_PHONE]),))
    # Нет в фиде — продано/снято: скрываем
    gone = 0
    for r in conn.execute("SELECT id, ext_id FROM listings WHERE source='feed' AND ext_id LIKE 'feed:%' AND is_active=1").fetchall():
        if r["ext_id"] not in seen:
            conn.execute("UPDATE listings SET is_active=0 WHERE id=?", (r["id"],))
            gone += 1
    # Уникальный артикул и контакт партнёра подтверждают связь. Записи и их история сохраняются.
    linked = 0
    if config.FEED_PHONE:
        linked = conn.execute("""INSERT OR IGNORE INTO dup_pairs(a,b,kind,status,created_at)
            SELECT MIN(l.id,f.id), MAX(l.id,f.id), 'feed_article', 'market', ?
            FROM listings l JOIN listings f ON f.article=l.article AND f.deal=l.deal
            WHERE l.source='chat' AND l.is_active=1 AND l.phones=?
              AND f.source='feed' AND f.ext_id LIKE 'feed:%' AND f.is_active=1
              AND f.article IN (SELECT article FROM listings WHERE source='feed' AND ext_id LIKE 'feed:%'
                                AND is_active=1 GROUP BY article HAVING COUNT(*)=1)""",
                              (now, json.dumps([config.FEED_PHONE]))).rowcount
    conn.execute("DELETE FROM state WHERE key='feed_snapshot_guard:feed:'")
    conn.commit()
    db.set_state(conn, "feed_synced", str(now))
    return {"offers": len(offers), "added": added, "updated": updated, "hidden": gone, "chat_offers_linked": linked}


def maybe_sync(conn: sqlite3.Connection) -> dict | None:
    """Раз в FEED_HOURS часов (вызывается из worker)."""
    if not config.FEED_URL:
        return None
    last = int(db.get_state(conn, "feed_synced") or 0)
    if not db.get_state(conn, "feed_geo_v2"):   # один раз после обновления: вернуть точки из фида (отметка 'feed')
        db.set_state(conn, "feed_geo_v2", "1")
        last = 0
    if time.time() - last < config.FEED_HOURS * 3600:
        return None
    now = int(time.time())
    if now - int(db.get_state(conn, "feed_attempt_at") or 0) < 1800:
        return None
    db.set_state(conn, "feed_attempt_at", str(now))
    try:
        return sync(conn)
    except Exception as e:  # noqa: BLE001 — сбой фида не должен останавливать разбор чатов
        log.exception("Фид СТРЕЛ не загрузился")
        return {"error": str(e)}
