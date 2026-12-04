"""Отдельная сверка предложений разных агентов по квартире и фотографиям."""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from itertools import combinations, zip_longest
import json
import time

from . import db, dedupe, offers, phonegroups, rules
from .textnorm import words


_CURSOR = "offer_identity_scan_v2_id"
_HISTORY_END = "offer_identity_scan_v2_end"
_COLS = """id,is_active,type,deal,street,house,complex,settlement,rooms,room_kind,floor,floors,area,land,
    price,price_doubt,phones,phone_roles,ext_id,owner_user_id,source,fragment,description,photos"""
_FLATS = "is_active=1 AND type IN ('flat','new')"
_PHOTO_NEIGHBORS = 32
_VISUAL_NEIGHBORS = 2
_UNIT = "Совпали полный адрес и номер квартиры"
_FRAMES = "Совпали два отдельных кадра интерьера"
_ONE_FRAME = "Совпал кадр интерьера"
_TEXT = "Совпали подробное описание и характеристики по адресу"
_COMPETING = "Фотографии совпали у предложений с разными данными квартиры"
_VISUAL = "Совпали дом с корпусом, этаж, комнаты и площадь. Сравнить фотографии разных агентов."


def _keys(row):
    complex_key, _ = offers.place_keys(row)
    street, house, conflict = offers.review_address(row)
    keys = {(row["deal"], name, value) for name, value in (("complex", complex_key), ("street", street)) if value}
    if street and house and not conflict:
        keys.add((row["deal"], "building", (street, house)))
    if text := _text_key(row["fragment"] or row["description"] or "", row["deal"], row["price"], row["street"]):
        keys.add((row["deal"], "text", text))
    keys.update((row["deal"], "photo", key) for key in offers._photo_keys(row["photos"]))
    return keys


@lru_cache(maxsize=16_384)
def _text_key(fragment, deal, price, street):
    text = dedupe.strip_price_notices(rules.comparison_notation(rules.remove_phones(fragment), street))
    norm = words(text)
    if len(norm.split()) < 12:
        return None
    return dedupe.price_revision_key(text, deal, price, street) or (norm,)


def _unit_key(row):
    unit = offers.unit_number(row)
    if unit is None:
        return None
    street, house, conflict = offers.review_address(row)
    return (street, house, unit) if street and house and not conflict else None


def _neighbors(row, rows, buckets):
    ids = {lid for key in _keys(row) for lid in buckets[key]}
    ids.discard(row["id"])
    return (rows[lid] for lid in sorted(ids))


def _evidence(row, candidates, agents):
    from . import llm, offer_photos

    own_agent = agents[row["id"]]
    if own_agent[0] == "listing":
        return []
    unit = _unit_key(row)
    own_urls = offers._tokens(row["photos"])
    own_keys = offers._photo_keys(own_urls)
    street, house, conflict = offers.review_address(row)
    text = _text_key(row["fragment"] or row["description"] or "", row["deal"], row["price"], row["street"])
    units, copy, ranked = [], [], []
    for other in candidates:
        agent = agents[other["id"]]
        if agent[0] == "listing" or offers.review_price_gap(row, other):
            continue
        same_agent = agent == own_agent or (own_agent[0] == agent[0] == "phones" and not own_agent[1].isdisjoint(agent[1]))
        if not same_agent and unit is not None and unit == _unit_key(other) and not offers.identity_conflict(row, other):
            units.append((other, _UNIT, False))
            continue
        if (text and street and house and not conflict
                and text == _text_key(other["fragment"] or other["description"] or "", other["deal"], other["price"], other["street"])
                and (street, house, False) == offers.review_address(other)
                and row["floor"] is not None and row["floor"] == other["floor"]
                and offers.review_area_close(row["area"], other["area"]) is True and not offers.group_conflict(row, other)):
            copy.append((other, _TEXT, False))
        if same_agent:
            continue
        if not own_urls or not other["photos"] or offers.review_area_close(row["area"], other["area"]) is False:
            continue
        keys = offers._photo_keys(other["photos"])
        if keys:
            rank = (bool(own_keys & keys), bool(row["house"] and offers.house_key(row["house"]) == offers.house_key(other["house"])),
                    row["floor"] is not None and row["floor"] == other["floor"],
                    -abs((row["area"] or 0) - (other["area"] or 0)), other["id"])
            ranked.append((other, rank))

    photographic = []
    neighbors = sorted(ranked, key=lambda item: item[1], reverse=True)[:_PHOTO_NEIGHBORS]
    if neighbors and (frames := offer_photos.frames(own_urls)):
        for other, _ in neighbors:
            count = offer_photos.shared_frames(frames, offer_photos.frames(offers._tokens(other["photos"])))
            if count:
                photographic.append((other, count))
    corroborated = [row, *(other for other, count in photographic if count >= 2)]
    ambiguity = any(offers.identity_conflict(a, b, allow_partial=True) for a, b in combinations(corroborated, 2))
    photos = [
        (other, _FRAMES if count >= 2 else _ONE_FRAME, ambiguity
         or offers.identity_conflict(row, other, allow_partial=True)
         or not any(a and a == b for a, b in zip(offers.place_keys(row), offers.place_keys(other))))
        for other, count in photographic
    ]
    found = {other["id"] for other, _, _ in units + photos}
    result = units + photos + [item for item in copy[-3:] if item[0]["id"] not in found]
    if llm.vision_available() and street and house and not conflict and offer_photos.has_saved_photo(own_urls):
        found.update(other["id"] for other, _, _ in result)
        visual = [(other, _VISUAL, False) for other, _ in neighbors
                  if other["id"] not in found
                  and offers.review_address(other) == (street, house, False)
                  and row["floor"] is not None and row["floor"] == other["floor"]
                  and row["rooms"] is not None and row["rooms"] == other["rooms"]
                  and offers.review_area_close(row["area"], other["area"]) is True
                  and not offers.identity_conflict(row, other)
                  and offer_photos.has_saved_photo(offers._tokens(other["photos"]))]
        result.extend(visual[:_VISUAL_NEIGHBORS])
    return result


def _save(conn, row, other, evidence, ambiguous, *, historical=False):
    from . import dupreview

    a, b = sorted((row["id"], other["id"]))
    existing = conn.execute(f"SELECT *, {offers.TRUSTED_AI_SQL} AS trusted FROM dup_pairs WHERE a=? AND b=?",
                            (a, b)).fetchone()
    if evidence == _VISUAL and existing:
        return None
    if existing and (existing["user_id"] or existing["trusted"] or existing["status"] in ("same", "repeat", "split", "linked")
                     or existing["status"] == "open"
                     and dupreview._model_hold(dupreview._read_ai(existing["ai"]), offers.review_confidence(existing["kind"])) is None
                     or existing["kind"] == offers.VERIFIED_KIND and existing["status"] == "market"):
        return None
    cards = [dupreview._card(conn, lid) for lid in (a, b)]
    if not all(cards):
        return None
    agents = [offers.agent_key(card) for card in cards]
    shared_phone = dupreview._shared_review_phone(cards)
    same_agent = dupreview._review_same_agent(*agents, shared_phone=shared_phone)
    if same_agent is None or (evidence != _TEXT and (
            same_agent or dupreview._matching_sender_copy(conn, cards, agents))):
        return None
    if existing and existing["status"] == "market":
        group = offers.groups(conn).get(a, ())
        if any(card["id"] == b for card in group):
            return None
    reasons = [evidence]
    if ambiguous:
        reasons.append(_COMPETING)
    score = {_ONE_FRAME: .86, _VISUAL: .80}.get(evidence, .95)
    now = int(time.time())
    kind = offers.VISUAL_KIND if evidence == _VISUAL else offers.AMBIGUOUS_KIND if ambiguous else "offer_review"
    if existing and existing["status"] == "diff" and evidence == _ONE_FRAME:
        return None
    if existing and existing["status"] == "open" and (
        existing["kind"] == kind and existing["why"] == json.dumps(reasons, ensure_ascii=False)
    ):
        # У пары уже есть эти признаки. Открытые пары проверяет DeepSeek.
        return None

    if not ambiguous and evidence in (_UNIT, _FRAMES):
        if dupreview.apply_verified_offer(conn, a, b, reasons, now):
            return "linked"
        reasons.append("Связь требует сверки с уже собранной группой")
        kind = offers.AMBIGUOUS_KIND
    if historical or evidence == _VISUAL:
        # Фоновая сверка каталога применяет только подтверждённые связи.
        saved = conn.execute("""INSERT OR IGNORE INTO dup_pairs(a,b,kind,score,why,status,created_at)
            VALUES (?,?,?,?,?,'history_pending',?)""", (a, b, kind, score, json.dumps(reasons, ensure_ascii=False), now))
        return "history_queued" if saved.rowcount else None
    conn.execute(f"""INSERT INTO dup_pairs AS p(a,b,kind,score,why,created_at)
        VALUES (?,?,?,?,?,?) ON CONFLICT(a,b) DO UPDATE SET kind=excluded.kind,score=excluded.score,why=excluded.why,
            status='open',ai=NULL,learning_slot=NULL,decided_at=NULL
        WHERE COALESCE(p.user_id,0)=0 AND p.status IN ('open','diff','gone','market','unconfirmed','history_pending','history_skipped')
          AND NOT ({offers.TRUSTED_AI_SQL}) AND NOT (p.status='open' AND ({dupreview._CACHED_DECISION}))""",
        (a, b, kind, score, json.dumps(reasons, ensure_ascii=False), now))
    return "queued"


def run(conn, limit=80, budget_s=4.0):
    """Новые и изменённые карточки плюс один проход по уже опубликованному каталогу."""
    cursor = int(db.get_state(conn, _CURSOR, "0"))
    end = db.get_state(conn, _HISTORY_END)
    if end is None:
        end = str(conn.execute("SELECT COALESCE(MAX(id),0) FROM listings").fetchone()[0])
        db.set_state(conn, _HISTORY_END, end)
    pending = dict(conn.execute("""SELECT listing_id,revision FROM offer_changes ORDER BY listing_id DESC LIMIT ?""",
                                (max(1, limit // 2),)))
    history = [lid for (lid,) in conn.execute(f"SELECT id FROM listings WHERE id>? AND id<=? AND {_FLATS} ORDER BY id LIMIT ?",
                                             (cursor, int(end), limit))]
    if not history and cursor < int(end):
        db.set_state(conn, _CURSOR, end)
    if not pending and not history:
        return {}
    targets = list(dict.fromkeys(lid for pair in zip_longest(pending, history) for lid in pair if lid is not None))[:limit]
    historical = set(history)
    completed = set()
    next_history = 0
    if history and history[0] not in targets:
        targets[-1] = history[0]
    db.flush(conn)
    phonegroups.refresh(conn)
    rows = {row["id"]: row for row in conn.execute(f"SELECT {_COLS} FROM listings WHERE {_FLATS}")}
    agents = {lid: offers.agent_key(row) for lid, row in rows.items()}
    buckets = defaultdict(set)
    for lid, row in rows.items():
        for key in _keys(row):
            buckets[key].add(lid)
    stats = {"checked": 0, "linked": 0, "queued": 0, "history_queued": 0}
    deadline = time.monotonic() + budget_s
    for lid in targets:
        row = rows.get(lid)
        evidence = _evidence(row, _neighbors(row, rows, buckets), agents) if row else ()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(f"SELECT {_COLS} FROM listings WHERE id=? AND {_FLATS}", (lid,)).fetchone()
            if current == row:
                for other, signal, ambiguous in evidence:
                    latest = conn.execute(f"SELECT {_COLS} FROM listings WHERE id=? AND {_FLATS}", (other["id"],)).fetchone()
                    if latest == other and (outcome := _save(conn, row, other, signal, ambiguous,
                                                              historical=lid in historical and lid not in pending)):
                        stats[outcome] += 1
                if lid in pending:
                    conn.execute("DELETE FROM offer_changes WHERE listing_id=? AND revision=?", (lid, pending[lid]))
            if lid in historical:
                completed.add(lid)
                while next_history < len(history) and history[next_history] in completed:
                    next_history += 1
                if next_history and history[next_history - 1] != cursor:
                    cursor = history[next_history - 1]
                    conn.execute("""INSERT INTO state(key,value) VALUES (?,?)
                                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (_CURSOR, str(cursor)))
        stats["checked"] += 1
        if time.monotonic() >= deadline and (not history or next_history or not pending):
            break
    return stats
