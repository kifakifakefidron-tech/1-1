"""Нормализация названий ЖК (ТЗ v2, P1.7): одно название на один ЖК — в карточках, фильтрах и подборе.

«Самолет 2» = «Самолёт 2» = «ЖК САМОЛЕТ-2» (ключ geo.complex_key: ё/е, регистр, «ЖК», кавычки, тире); «Самолет 1» =
«Самолет» (первая очередь — основное название), если основное есть в базе. Какое написание оставить: из справочника ЖК,
иначе то, что поправил админ, иначе самое частое (при равенстве — с «ё»). Разовый прогон (worker, state cx_norm_v2: + разрядка «О Т Р А Ж Е Н И Е», «3 очередь» = «3», адрес в скобках; ключи правил и точек ЖК — заново) пишет
отчёт в state cx_norm_report (админка «Обзор»); новые объявления получают принятое написание в ingest.save_object.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import defaultdict

from . import geo
from .textnorm import words

_FIRST = re.compile(r"\s+1$")


def _key(name: str | None, known: set[str] | None = None) -> str | None:
    # акт 14.10, С1: «Самолёт 1» — отдельный ЖК (раньше «X 1» склеивался с «X» и номер очереди терялся)
    return geo.complex_key(name)


def _pick(variants: dict[str, tuple[int, int]]) -> str:
    """variants: написание → (сколько объектов, сколько поправлено админом)."""
    for name in variants:
        rec = geo.resolve_complex(name)
        if rec and geo.complex_key(rec.name) == geo.complex_key(name):
            return rec.name
    # 24.10g: «Самолёт» / «Самолёт 1» / «Самолёты» — основным берём написание без номера и без множественного числа
    plain = [n for n in variants if geo._cx_words(n).replace(" ", "") == geo.complex_key(n)]
    if plain and len(plain) < len(variants):
        variants = {n: variants[n] for n in plain}
    return max(variants, key=lambda n: (variants[n][1] > 0, variants[n][0], "ё" in n.lower(), -len(n)))


def run(conn: sqlite3.Connection, apply: bool = False) -> dict:
    rows = conn.execute("""SELECT complex, COUNT(*) AS n, SUM(admin_fixed) AS fx FROM listings
                           WHERE complex IS NOT NULL AND complex != '' GROUP BY complex""").fetchall()
    keys = {geo.complex_key(r["complex"]) for r in rows}
    groups: dict[str, dict[str, tuple[int, int]]] = defaultdict(dict)
    for r in rows:
        k = _key(r["complex"], keys)
        if k:
            groups[k][r["complex"]] = (r["n"], r["fx"] or 0)
    merged, changed = [], 0
    for k, variants in groups.items():
        canon = geo.pretty_name(_pick(variants))   # разрядка и адрес в скобках — убираем
        if len(variants) < 2 and canon in variants:
            continue
        others = {n: v[0] for n, v in variants.items() if n != canon}
        merged.append({"name": canon, "variants": others})
        if apply:
            for n in others:
                changed += conn.execute("UPDATE listings SET complex = ? WHERE complex = ?", (canon, n)).rowcount
    if apply:
        conn.commit()
    merged.sort(key=lambda m: -sum(m["variants"].values()))
    return {"groups": len(merged), "listings": changed if apply else sum(sum(m["variants"].values()) for m in merged),
            "examples": merged[:40], "applied": apply}


_UNIT_AFTER = re.compile(r"^(?:к|ком\w*|кв\w*|эт\w*|м|м2|мин\w*|млн|тыс|т|р|руб\w*|год\w*|г|сот\w*|сек\w*|лит\w*|корп\w*|дом\w*|х|я|й)$")


def with_number(name: str | None, text: str | None) -> str | None:
    """«Самолёт» + в тексте «ЖК Самолёт-1» / «Самолет 1» → «Самолёт 1» (номер очереди не теряем; акт 14.10, С1).
    Номер — только если он идёт сразу за названием и это не «2 комн», «5 эт», «3 млн»; разных номеров — не гадаем."""
    if not name or not text or re.search(r"\d\s*$", name):
        return name
    base = words(re.sub(r"\([^()]*\)", " ", name))
    if not base:
        return name
    toks = words(text).split()
    bt = base.split()
    found = set()
    for i in range(len(toks) - len(bt)):
        if toks[i:i + len(bt)] != bt:
            continue
        j = i + len(bt)
        if j < len(toks) and re.fullmatch(r"\d{1,2}", toks[j]) and 0 < int(toks[j]) < 30:
            nxt = toks[j + 1] if j + 1 < len(toks) else ""
            if not _UNIT_AFTER.match(nxt) and not nxt.isdigit():   # «Достояние 15/22 этаж» — это этаж
                found.add(int(toks[j]))
    return f"{name} {found.pop()}" if len(found) == 1 else name


def restore_numbers(conn: sqlite3.Connection, examples: int = 20) -> dict:
    """Один раз: ЖК, у которых номер очереди потерялся («Самолёт 1» → «Самолет»), — по тексту объявления (журнал, откат)."""
    now = int(time.time())
    n, shown = 0, []
    from .ingest import _reindex, make_search_text, make_title
    for r in conn.execute("""SELECT * FROM listings WHERE complex IS NOT NULL AND admin_fixed = 0
                             AND source NOT IN ('own', 'feed')""").fetchall():
        new = with_number(r["complex"], r["fragment"] or r["description"])
        if new == r["complex"]:
            continue
        d = {**dict(r), "complex": new}
        d["title"] = make_title(d)
        d["search_text"] = make_search_text(d)
        conn.execute("UPDATE listings SET complex = ?, title = ?, search_text = ? WHERE id = ?",
                     (new, d["title"], d["search_text"], r["id"]))
        _reindex(conn, r["id"], d["search_text"])
        conn.execute("INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new, src) VALUES (?,?,?,?,?,?,?)",
                     (r["id"], 0, now, "complex", json.dumps(r["complex"], ensure_ascii=False),
                      json.dumps(new, ensure_ascii=False), "ЖК: номер очереди"))
        n += 1
        if len(shown) < examples:
            shown.append({"id": r["id"], "before": r["complex"], "after": new})
    conn.commit()
    return {"listings": n, "examples": shown}


def canonical(conn: sqlite3.Connection, name: str | None) -> str | None:
    """Новое объявление: если такой ЖК уже есть в базе под другим написанием — берём принятое."""
    if not name:
        return name
    k = _key(name)
    if not k:
        return name
    return canonical_names(conn).get(k, name)


def canonical_names(conn: sqlite3.Connection) -> dict[str, str]:
    """Принятые названия ЖК одним запросом, в том числе для пакетного импорта."""
    names = {}
    for row in conn.execute("""SELECT complex, COUNT(*) AS n FROM listings
                               WHERE complex IS NOT NULL AND complex != ''
                               GROUP BY complex ORDER BY n DESC, complex"""):
        if key := _key(row["complex"]):
            names.setdefault(key, row["complex"])
    return names


def _rekey(conn: sqlite3.Connection) -> int:
    """Ключи ЖК в правилах и выученных точках — по новому ключу (разрядка, «3 очередь» = «3»)."""
    n = 0
    for table, cols in (("learned_rules", "kind = 'cx_alias' OR kind = 'cx_district'"), ("geo_learned", "key LIKE 'cx:%'")):
        idcol = "id" if table == "learned_rules" else "rowid"
        for r in conn.execute(f"SELECT {idcol} AS i, key FROM {table} WHERE {cols}").fetchall():
            new = geo.complex_key(r["key"].removeprefix("cx:"))
            if not new or f"cx:{new}" == r["key"]:
                continue
            try:
                conn.execute(f"UPDATE {table} SET key = ? WHERE {idcol} = ?", (f"cx:{new}", r["i"]))
                n += 1
            except sqlite3.IntegrityError:   # такой ключ уже есть — старый дубль убираем
                conn.execute(f"DELETE FROM {table} WHERE {idcol} = ?", (r["i"],))
    return n


def maybe_run(conn: sqlite3.Connection) -> dict | None:
    if conn.execute("SELECT 1 FROM state WHERE key = 'cx_norm_v3'").fetchone():
        if conn.execute("SELECT 1 FROM state WHERE key = 'cx_norm_v4'").fetchone():
            return None
        # v4 (24.10g): «Самолёт 1» и «Самолёты» = «Самолёт» (geo.CX_SAME) — склеить написания и ключи правил/точек
        res = run(conn, apply=True)
        res["rekeyed"] = _rekey(conn)
        conn.execute("INSERT OR REPLACE INTO state(key, value) VALUES ('cx_norm_report', ?)",
                     (json.dumps({**res, "ts": int(time.time())}, ensure_ascii=False),))
        conn.execute("INSERT OR REPLACE INTO state(key, value) VALUES ('cx_norm_v4', '1')")
        conn.commit()
        return res
    # v3 (акт 14.10): ключ без пробелов и латиницы, «Самолёт 1» ≠ «Самолёт» — сначала вернуть потерянные номера очередей
    numbers = restore_numbers(conn)
    res = run(conn, apply=True)
    res["rekeyed"] = _rekey(conn)
    res["numbers"] = numbers
    conn.execute("INSERT OR REPLACE INTO state(key, value) VALUES ('cx_norm_report', ?)",
                 (json.dumps({**res, "ts": int(time.time())}, ensure_ascii=False),))
    conn.execute("INSERT OR REPLACE INTO state(key, value) VALUES ('cx_norm_v3', '1')")
    conn.execute("INSERT OR REPLACE INTO state(key, value) VALUES ('cx_norm_v4', '1')")
    conn.commit()
    return res
