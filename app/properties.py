"""Устойчивые идентификаторы объектов поверх проверенных связей предложений."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import time

from . import db, offers


def ids_for(conn, listing_ids):
    if not listing_ids:
        return {}
    return dict(conn.execute("""SELECT listing_id,property_id FROM property_members
        WHERE listing_id IN (SELECT value FROM json_each(?))""", (json.dumps(list(listing_ids)),)))


def listing_ids(conn, property_id):
    """Возвращает объявления объекта, в том числе по номеру до объединения."""
    current = conn.execute("""WITH RECURSIVE chain(id, merged_into) AS (
        SELECT id,merged_into FROM properties WHERE id=?
        UNION
        SELECT p.id,p.merged_into FROM properties p JOIN chain c ON p.id=c.merged_into
    ) SELECT id FROM chain WHERE merged_into IS NULL""", (property_id,)).fetchone()
    if current is None:
        return None
    return tuple(row[0] for row in conn.execute(
        "SELECT listing_id FROM property_members WHERE property_id=?", (current[0],)))


def refresh(conn, *, now=None, force=False):
    """Сохраняет идентификатор при добавлении агента или смене актуальной версии."""
    now = int(time.time()) if now is None else now
    if not force and now - int(db.get_state(conn, "properties_synced") or 0) < 60:
        return None
    db.flush(conn)
    with conn:
        conn.execute("BEGIN")
        grouped = offers.groups(conn)
        active = {r[0] for r in conn.execute("SELECT id FROM listings WHERE is_active=1")}
        previous = dict(conn.execute("SELECT listing_id,property_id FROM property_members"))
        properties = {r["id"]: r for r in conn.execute("SELECT * FROM properties")}
        aliases = dict(conn.execute("SELECT id,merged_into FROM listings WHERE hidden_reason=? AND merged_into IS NOT NULL",
                                    (offers.MERGED_REPEAT,)))

    def current(lid):
        seen = set()
        while lid in aliases and lid not in seen:
            seen.add(lid)
            lid = aliases[lid]
        return lid

    component = {}
    for lid in sorted(active):
        if lid in component:
            continue
        members = tuple(sorted(row["id"] for row in grouped[lid] if row["id"] in active)) if lid in grouped else (lid,)
        component.update(dict.fromkeys(members, members[0]))
    overlap = defaultdict(Counter)
    for lid, pid in previous.items():
        key = component.get(current(lid))
        if key is not None:
            overlap[key][pid] += 1
    anchors = {}
    for pid, prop in properties.items():
        if (lid := component.get(current(prop["anchor_listing_id"]))) is not None:
            anchors[pid] = lid
            overlap[lid].setdefault(pid, 0)

    candidates = sorted((-int(anchors.get(lid) == key), -count, lid, key)
                        for key, matches in overlap.items() for lid, count in matches.items())
    assigned, used = {}, set()
    for _, _, pid, key in candidates:
        if key not in assigned and pid not in used:
            assigned[key] = pid
            used.add(pid)

    new = changed = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for key in sorted(set(component.values()) - assigned.keys()):
            created = conn.execute("""INSERT INTO properties(anchor_listing_id,created_at)
                SELECT id,? FROM listings WHERE id=? AND is_active=1 RETURNING id""", (now, key)).fetchone()
            if created:
                assigned[key] = created[0]
                new += 1
        for key, pid in assigned.items():
            if pid in properties and properties[pid]["merged_into"] is not None:
                conn.execute("UPDATE properties SET merged_into=NULL WHERE id=?", (pid,))
        # Старые ссылки следуют за квартирой. При разъединении исходный идентификатор можно восстановить по якорю.
        for pid, key in anchors.items():
            if pid not in used and key in assigned and properties[pid]["merged_into"] != assigned[key]:
                conn.execute("UPDATE properties SET merged_into=? WHERE id=?", (assigned[key], pid))
        for lid, key in component.items():
            pid = assigned.get(key)
            if pid is None or previous.get(lid) == pid:
                continue
            changed += conn.execute("""INSERT INTO property_members(listing_id,property_id)
                SELECT id,? FROM listings WHERE id=? AND is_active=1
                ON CONFLICT(listing_id) DO UPDATE SET property_id=excluded.property_id""", (pid, lid)).rowcount
        conn.execute("INSERT OR REPLACE INTO state(key,value) VALUES ('properties_synced',?)", (str(now),))
    return {"active": len(assigned), "created": new, "changed": changed}
