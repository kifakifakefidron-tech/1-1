"""Похожие объекты для карточки 1+1."""
from __future__ import annotations

import json
import math
import sqlite3
from typing import NamedTuple

from . import db, geocode, offers, osmaddr, properties, search, thumbs
from .branding import partner_text

_LIMIT = 30
_CARD_FIELDS = ("id", "type", "deal", "area", "land", "price", "title", "complex", "district",
                "settlement", "street", "house")
_GEO_FIELDS = ("lat", "lon", "geo_status", "geo_src")


class _Match(NamedTuple):
    row: sqlite3.Row
    same_house: bool
    km: float
    approximate: bool
    difference: float


def _address(row):
    street, house = offers.street_key(row["street"]), osmaddr.house_key(row["house"])
    return (osmaddr._city(row["settlement"]), street, house) if street and house else None


def _point(row):
    lat, lon = row["lat"], row["lon"]
    level = search.geo_level(lat, row["geo_status"], row["geo_src"])
    if (level in ("house", "complex") and isinstance(lat, (float, int)) and isinstance(lon, (float, int))
            and lat and lon and -90 <= lat <= 90 and -180 <= lon <= 180):
        return (lat, lon), level == "complex" or row["geo_src"] == "osm-near"
    return None, False


def _origin_point(conn, origin, address):
    point, approx = _point(origin)
    if address and (not point or approx):
        exact = conn.execute("""SELECT lat,lon FROM osm_addr
            WHERE street_key=? AND house_key=? AND city=? LIMIT 1""",
            (osmaddr.street_key(origin["street"]), address[2], address[0])).fetchone()
        if exact:
            return (exact["lat"], exact["lon"]), False
    return point, approx


def _accepted_peers(conn, origin_id, property_id):
    """Связи, которые админ или авторазбор уже применили для этого объекта."""
    return {row[0] for row in conn.execute(f"""WITH family(id) AS (
        SELECT ? UNION SELECT listing_id FROM property_members WHERE property_id=?
    )
    SELECT CASE WHEN p.a IN family THEN p.b ELSE p.a END
    FROM dup_pairs p JOIN listings a ON a.id=p.a JOIN listings b ON b.id=p.b
    WHERE (p.a IN family OR p.b IN family) AND p.status IN {offers.LINK_TYPES}
      AND (p.user_id>0 OR CASE WHEN json_valid(p.ai) THEN
            json_extract(p.ai,'$.applied') IS 1 AND json_extract(p.ai,'$.trusted') IS 1 END)
      AND (p.user_id>0 OR NOT (a.source='feed' AND b.source='feed'
          AND COALESCE(a.ext_id LIKE 'feed:%',0) AND COALESCE(b.ext_id LIKE 'feed:%',0)
          AND a.ext_id!=b.ext_id))""", (origin_id, property_id))}


def _unique_matches(ranked, excluded_ids, property_ids, live_groups=None):
    def key(lid):
        if live_groups is not None:
            group = live_groups.get(lid)
            return ("group", group[0]["id"]) if group else ("listing", lid)
        pid = property_ids.get(lid)
        return ("property", pid) if pid is not None else ("listing", lid)

    seen = {key(lid) for lid in excluded_ids}
    selected = []
    for match in ranked:
        identity = key(match.row["id"])
        if identity in seen:
            continue
        seen.add(identity)
        selected.append(match)
        if len(selected) == _LIMIT:
            break
    return selected


def _new_group_decision(conn, ids):
    """Учитываем свежую связь до очередного обновления property_members."""
    synced = int(db.get_state(conn, "properties_synced") or 0)
    return conn.execute(f"""WITH shortlist(id) AS (SELECT value FROM json_each(?)),
        relevant(id) AS (
            SELECT id FROM shortlist
            UNION
            SELECT m.listing_id FROM shortlist s
            JOIN property_members pm ON pm.listing_id=s.id
            JOIN property_members m ON m.property_id=pm.property_id
        )
        SELECT 1 FROM dup_pairs p
        LEFT JOIN property_members a ON a.listing_id=p.a
        LEFT JOIN property_members b ON b.listing_id=p.b
        WHERE p.a IN relevant AND p.b IN relevant AND p.status IN {offers.LINK_TYPES}
          AND COALESCE(p.decided_at,p.created_at)>=?
          AND (a.property_id IS NULL OR a.property_id IS NOT b.property_id)
        LIMIT 1""", (json.dumps(ids), synced)).fetchone() is not None


def for_listing(conn: sqlite3.Connection, listing_id: int, hide_user: int | None = None) -> list[dict]:
    origin = conn.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
    if origin is None:
        return []
    origin = offers.merged_listing(conn, origin)
    area_field = "land" if origin["type"] == "land" else "area"
    price, area = offers.known_price(origin), origin[area_field]
    if not origin["is_active"] or not all(
        isinstance(value, (int, float)) and math.isfinite(value) and value > 0 for value in (price, area)
    ):
        return []
    address = _address(origin)
    point, approx = _origin_point(conn, origin, address)
    if not address and not point:
        return []

    types = ("flat", "new") if offers.property_type(origin["type"]) == "flat" else (origin["type"],)
    fields = ", ".join(f"l.{field}" for field in (*_CARD_FIELDS, *_GEO_FIELDS, "source", "ext_id", "last_seen"))
    hidden = offers.hidden_ids(conn, hide_user)
    candidates = conn.execute(f"""SELECT {fields} FROM listings l
        WHERE l.is_active=1 AND l.deal=? AND l.type IN ({','.join('?' for _ in types)})
          AND l.id!=? AND l.price_doubt IS NOT 1 AND l.price BETWEEN ? AND ?
          AND l.{area_field} BETWEEN ? AND ?
          AND (l.district IS NOT NULL OR l.complex IS NOT NULL OR l.street IS NOT NULL OR l.settlement IS NOT NULL)""",
        (origin["deal"], *types, origin["id"], price * 7 / 10, price * 13 / 10,
         round(area * 7 / 10, 8), round(area * 13 / 10, 8)))
    ranked = []
    for row in candidates:
        if row["id"] in hidden:
            continue
        same_house = address is not None and _address(row) == address
        nearby_point, nearby_approx = _point(row)
        if not same_house and (not point or not nearby_point):
            continue
        km = 0.0 if same_house else geocode._km(point, nearby_point)
        difference = abs(row["price"] / price - 1) + abs(row[area_field] / area - 1)
        ranked.append(_Match(row, same_house, km, approx or nearby_approx, difference))
    if not ranked:
        return []
    ranked.sort(key=lambda m: (not m.same_house, m.km, m.difference, -m.row["last_seen"], m.row["id"]))

    lid = origin["id"]
    pid = properties.ids_for(conn, [lid]).get(lid)
    excluded = {lid} | _accepted_peers(conn, lid, pid)
    property_ids = properties.ids_for(conn, [*excluded, *(m.row["id"] for m in ranked)])
    selected = _unique_matches(ranked, excluded, property_ids)
    ids = [lid, *(m.row["id"] for m in selected)]
    if _new_group_decision(conn, ids):
        selected = _unique_matches(ranked, excluded, property_ids, offers.groups(conn))

    # Учитываем фид после отбора по близости, сохраняя порядок остальных.
    first_strely = next((i for i, m in enumerate(selected) if offers.is_site(m.row)), None)
    if first_strely:
        selected.insert(0, selected.pop(first_strely))

    photos = dict(conn.execute("SELECT id,photos FROM listings WHERE id IN (SELECT value FROM json_each(?))",
                               (json.dumps([m.row["id"] for m in selected]),)))
    items = []
    for row, same_house, km, approximate, _ in selected:
        photo = next(iter(offers._tokens(photos.get(row["id"]))), None)
        preview = thumbs.url(photo) if photo else None
        items.append({**{k: row[k] for k in _CARD_FIELDS}, "title": partner_text(row["title"]),
                      "photo": photo, "preview": preview if preview != photo else None,
                      "strely": offers.is_site(row), "same_house": same_house, "distance_m": round(km * 1000),
                      "approximate": approximate and not same_house})
    return items
