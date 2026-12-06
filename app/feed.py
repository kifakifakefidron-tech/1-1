"""Импорт объектов «Стрелы» со сверкой с опубликованным каталогом."""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from collections import Counter
from urllib.parse import urlsplit

from . import config, cxnorm, db, geo, geocode, learning, offers as offer_groups, parser, rules, tilda_catalog
from .ingest import _price_m2, _reindex, make_search_text, make_title
from .rules import rooms_mask

log = logging.getLogger(__name__)
_SNAPSHOT = "strely_catalog_snapshot"
_FEED_ROWS = "source='feed' AND ext_id LIKE 'feed:%'"
_FIELDS = ("type", "deal", "rooms", "area", "land", "floor", "floors", "price", "price_m2", "district",
           "complex", "settlement", "street", "house", "title", "description", "fragment", "search_text",
           "photos", "url", "lat", "lon", "geo_status", "room_kind", "rooms_mask", "article", "ext_id", "is_active")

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


def _yml_offers(content: bytes) -> list[ET.Element]:
    return ET.fromstring(content).findall("./shop/offers/offer")


def _live_offers() -> tuple[list[ET.Element], bool, dict]:
    if urlsplit(config.FEED_URL).hostname not in tilda_catalog.HOSTS:
        return _yml_offers(tilda_catalog.get(config.FEED_URL)), False, {}
    products = tilda_catalog.published_products()
    yml = []
    stats = {"catalog": len(products)}
    try:
        yml = _yml_offers(tilda_catalog.get(config.FEED_URL))
    except (OSError, ET.ParseError, ValueError) as error:
        stats["yml_error"] = type(error).__name__
        log.warning("YML «Стрелы» недоступен, используем опубликованный каталог: %s", type(error).__name__)
    ids = {element.get("id") for element in yml}
    stats.update(yml=len(yml), site_only=len(products.keys() - ids), yml_only=len(ids - products.keys()))
    return tilda_catalog.reconcile(products, yml), True, stats


def _fingerprint(elements: list[ET.Element]) -> str:
    digest = hashlib.sha256()
    for element in sorted(elements, key=lambda item: item.get("id") or ""):
        digest.update(ET.tostring(element, encoding="utf-8"))
    return digest.hexdigest()


def _active_ids(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(f"SELECT ext_id FROM listings WHERE {_FEED_ROWS} AND is_active=1 ORDER BY ext_id")]


def _same_article(old, new) -> bool:
    if offer_groups.identity_conflict(old, new, allow_partial=True):
        return False
    street_a, house_a, _ = offer_groups.review_address(old)
    street_b, house_b, _ = offer_groups.review_address(new)
    area_matches = offer_groups.review_area_close(old["area"], new["area"]) is True
    return (bool(old["fragment"] and old["fragment"] == new["fragment"])
            or bool(street_a and street_a == street_b and house_a and house_a == house_b
                    and (area_matches or (old["land"] and old["land"] == new["land"])))
            or (area_matches and old["floor"] is not None and old["floor"] == new["floor"]
                and bool(geo.complex_key(old["complex"]))
                and geo.complex_key(old["complex"]) == geo.complex_key(new["complex"])))


def _restore_published(conn: sqlite3.Connection, seen: set[str], now: int) -> int:
    """Восстановить отдельные публикации, скрытые старой обратимой автосклейкой."""
    from . import dupreview

    rows = conn.execute("""SELECT p.*, a.ext_id AS kept_key, b.ext_id AS dropped_key
        FROM dup_pairs p JOIN listings a ON a.id=p.keep_id JOIN listings b ON b.id=p.drop_id
        WHERE p.status='repeat' AND COALESCE(p.user_id,0)=0 AND json_valid(p.undo)
          AND a.source='feed' AND b.source='feed' AND a.is_active=1
          AND b.is_active=0 AND b.hidden_reason=? AND b.merged_into=a.id
          AND NOT EXISTS (SELECT 1 FROM banned WHERE kind='feed' AND key IN (a.ext_id,b.ext_id))
        ORDER BY json_array_length(p.undo,'$.previous') DESC, p.decided_at DESC, p.id DESC""",
                        (offer_groups.MERGED_REPEAT,)).fetchall()
    restored = 0
    for pair in rows:
        if pair["kept_key"] not in seen or pair["dropped_key"] not in seen:
            continue
        undo = json.loads(pair["undo"])
        if not isinstance(undo, dict) or not {"photos", "events"} <= undo.keys():
            continue
        if error := dupreview._reopen_repeat(conn, pair):
            log.warning("Не удалось восстановить автосклейку каталога %d: %s", pair["id"], error["error"])
            continue
        conn.execute("""UPDATE dup_pairs SET status='split', kind='feed_catalog', decided_at=?,
                        returned_decision_at=NULL, keep_id=NULL, drop_id=NULL, undo=NULL, ai=NULL, why=?
                        WHERE id=?""",
                     (now, json.dumps(["Обе карточки опубликованы в каталоге «Стрелы»"], ensure_ascii=False), pair["id"]))
        restored += 1
    return restored


def _save_offer(conn: sqlite3.Connection, item: dict, row, now: int) -> str | None:
    if row is not None:
        if row["price_fixed"] and item["price"] == row["price_wrong"]:
            item["price"] = row["price"]
        if row["deal_fixed"]:
            item["deal"] = row["deal"]
            item["title"] = make_title(item)
        if row["geo_status"] == "manual" or (not item["lat"] and row["lat"] is not None
                and row["geo_status"] in ("learned", "ok", "approx")):
            item.update(lat=row["lat"], lon=row["lon"], geo_status=row["geo_status"])
    item.update(search_text=make_search_text(item), price_m2=_price_m2(item["price"], item["area"]),
                rooms_mask=rooms_mask(item["room_kind"], item["rooms"]), is_active=1,
                photos=json.dumps(item["photos"], ensure_ascii=False))
    values = tuple(item[k] for k in _FIELDS)
    if row is None:
        lid = conn.execute(f"""INSERT INTO listings ({', '.join(_FIELDS)}, phones, first_seen, last_seen, seen_count, source)
            VALUES ({','.join('?' for _ in _FIELDS)},'[]',?,?,1,'feed')""", (*values, now, now)).lastrowid
    else:
        lid = row["id"]
        if values == tuple(row[k] for k in _FIELDS):
            return None
        last_seen = now if item["price"] != row["price"] else row["last_seen"]
        conn.execute(f"UPDATE listings SET {', '.join(k + '=?' for k in _FIELDS)}, last_seen=? WHERE id=?",
                     (*values, last_seen, lid))
    if row is None or item["search_text"] != row["search_text"]:
        _reindex(conn, lid, item["search_text"])
    return "added" if row is None else "updated"


def sync(conn: sqlite3.Connection, xml_bytes: bytes | None = None, now: int | None = None) -> dict:
    """Получить полный снимок источника, затем применить его в одной транзакции."""
    now = int(time.time()) if now is None else now
    db.flush(conn)
    elements, verified, source_stats = _live_offers() if xml_bytes is None else (_yml_offers(xml_bytes), False, {})
    seen = {f"feed:{uid}" for element in elements if (uid := element.get("id"))}
    result = {"offers": len(elements), **source_stats, "added": 0, "updated": 0, "hidden": 0}
    if issue := check_snapshot(conn, "feed:", seen, now):
        log.warning("Импорт «Стрелы» отложен: %s, %d из %d", issue["reason"], issue["incoming"], issue["previous"])
        return {**result, "deferred": issue}
    signature = _fingerprint(elements) if verified else None
    state = json.loads(db.get_state(conn, _SNAPSHOT) or "{}") if verified else {}
    if (verified and state.get("fingerprint") == signature and now - state.get("applied", 0) < 6 * 3600
            and state.get("active") == _active_ids(conn)):
        db.set_state(conn, "feed_synced", str(now))
        return {**result, "unchanged": True}

    from .ingest import banned_photos
    skip = placeholder_pictures(elements) | banned_photos(conn)
    parsed = [d for element in elements if element.get("id") and (d := parse_offer(element, skip))]
    names = cxnorm.canonical_names(conn) if any(d.get("complex") for d in parsed) else {}
    for d in parsed:
        d["complex"] = names.get(geo.complex_key(d["complex"]), d["complex"])
        learning.apply(conn, d)
        d["geo_status"] = "feed" if d["lat"] else "pending"
    articles = Counter(d["article"] for d in parsed if d["article"])
    if len(parsed) != len(elements):
        result["skipped"] = len(elements) - len(parsed)
        log.warning("Импорт «Стрелы»: не распознаны %d из %d опубликованных карточек", result["skipped"], len(elements))

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if verified:
            result["restored"] = _restore_published(conn, {d["ext_id"] for d in parsed}, now)
        existing = {r["ext_id"]: r for r in conn.execute(f"SELECT * FROM listings WHERE {_FEED_ROWS}")}
        by_article = {}
        for row in existing.values():
            by_article.setdefault(row["article"], []).append(row)
        banned = {r[0] for r in conn.execute("SELECT key FROM banned WHERE kind='feed'")}
        transferred = offer_groups.transferred_photos(conn)
        for d in parsed:
            if d["ext_id"] in banned:
                continue
            row = existing.get(d["ext_id"])
            if row is None and articles[d["article"]] == 1:
                previous = by_article.get(d["article"], ())
                if len(previous) == 1 and previous[0]["ext_id"] not in seen and _same_article(previous[0], d):
                    row = previous[0]
            if row is not None and (row["ext_id"] in banned or row["hidden_reason"] in
                                    ("admin", "phone", offer_groups.MERGED_REPEAT)):
                continue
            if row is not None and (extra := transferred.get(row["id"])):
                d["photos"] = list(dict.fromkeys(d["photos"] + [u for u in offer_groups._tokens(row["photos"]) if u in extra]))
            if changed := _save_offer(conn, d, row, now):
                result[changed] += 1

        result["hidden"] = conn.execute(f"""UPDATE listings SET is_active=0
            WHERE {_FEED_ROWS} AND is_active=1 AND ext_id NOT IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(seen)),)).rowcount
        result["chat_offers_linked"] = 0
        if config.FEED_PHONE:
            phones = json.dumps([config.FEED_PHONE])
            conn.execute(f"UPDATE listings SET phones=? WHERE {_FEED_ROWS} AND phones IS NOT ?", (phones, phones))
            result["chat_offers_linked"] = conn.execute("""INSERT OR IGNORE INTO dup_pairs(a,b,kind,status,created_at)
                SELECT MIN(l.id,f.id), MAX(l.id,f.id), 'feed_article', 'market', ?
                FROM listings l JOIN listings f ON f.article=l.article AND f.deal=l.deal
                WHERE l.source='chat' AND l.is_active=1 AND l.phones=?
                  AND f.source='feed' AND f.ext_id LIKE 'feed:%' AND f.is_active=1
                  AND f.article IN (SELECT article FROM listings WHERE source='feed' AND ext_id LIKE 'feed:%'
                                    AND is_active=1 GROUP BY article HAVING COUNT(*)=1)""", (now, phones)).rowcount
        conn.execute("DELETE FROM state WHERE key='feed_snapshot_guard:feed:'")
        changed = any(result.get(k) for k in ("added", "updated", "hidden", "restored", "chat_offers_linked"))
        values = [("feed_synced", str(now))]
        if verified:
            snapshot = {"fingerprint": signature, "applied": now, "active": _active_ids(conn)}
            values.append((_SNAPSHOT, json.dumps(snapshot, separators=(",", ":"))))
        if changed:
            values.append(("cache_ver", str(time.time())))
        conn.executemany("""INSERT INTO state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                         values)
    return result


def maybe_sync(conn: sqlite3.Connection) -> dict | None:
    """Сверить каталог по расписанию. После ошибки повторить через две минуты."""
    if not config.FEED_URL:
        return None
    now = int(time.time())
    last = int(db.get_state(conn, "feed_synced") or 0)
    initialized = urlsplit(config.FEED_URL).hostname not in tilda_catalog.HOSTS or db.get_state(conn, _SNAPSHOT)
    if initialized and now - last < max(1, config.FEED_MINUTES) * 60:
        return None
    attempt = int(db.get_state(conn, "feed_attempt_at") or 0)
    if now - attempt < 120:
        return None
    db.set_state(conn, "feed_attempt_at", str(now))
    try:
        return sync(conn, now=now)
    except Exception as error:  # сбой партнёра не должен останавливать приём новых сообщений
        conn.rollback()
        log.exception("Импорт «Стрелы» не прошёл")
        return {"error": type(error).__name__}
