"""Приём сообщений: сохранить → разобрать → склеить с существующими объектами."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import shutil
import time
from pathlib import Path

from . import config, db, dedupe, learning, llm, osmaddr, parser, phonegroups, rules, textnorm
from .rules import TYPE_LABELS, rooms_mask
from .textnorm import norm, words

log = logging.getLogger(__name__)


def text_hash(text: str) -> str:
    return hashlib.sha1(words(text).encode()).hexdigest()[:24]


def _fmt_num(x: float | None) -> str:
    if x is None:
        return ""
    return f"{x:.1f}".rstrip("0").rstrip(".").replace(".", ",")


def make_title(o: dict) -> str:
    t = o.get("type")
    rooms = o.get("rooms")
    parts: list[str] = []
    if t in ("flat", "new"):
        kind = o.get("room_kind")
        if rooms == 0 or kind == "studio":
            head = "Студия"
        elif kind == "euro" and rooms:
            head = f"Евро-{rooms}"
        elif kind == "mini" and rooms:
            head = f"Мини-{rooms}"
        else:
            head = f"{rooms}-к квартира" if rooms else "Квартира"
        parts.append(head)
    elif t == "room":
        parts.append("Комната")
    elif t == "house":
        parts.append("Дом")
    elif t == "land":
        parts.append("Участок")
    else:
        parts.append(TYPE_LABELS.get(t or "", "Объект"))
    if o.get("area"):
        parts.append(f"{_fmt_num(o['area'])} м²")
    if o.get("land"):
        parts.append(f"{'участок ' if t == 'house' else ''}{_fmt_num(o['land'])} сот.")
    if o.get("multi_units"):   # «этажи 2 и 6»: в посте несколько квартир — этаж одной из них не выдаём за общий
        parts.append(f"{o['multi_units']} кв. в посте")
    elif o.get("floor"):
        parts.append(f"{o['floor']}/{o['floors']} эт." if o.get("floors") else f"{o['floor']} эт.")
    if o.get("deal") == "rent":
        parts.insert(0, "Аренда:")
    return ", ".join(parts).replace("Аренда:,", "Аренда:")


def make_search_text(o: dict) -> str:
    bits = [o.get("title"), o.get("complex"), o.get("district"), o.get("settlement"),
            o.get("street"), o.get("house"), o.get("description"), o.get("fragment")]
    if o.get("complex"):
        bits.append("жк " + o["complex"])
    return norm(" ".join(str(b) for b in bits if b))


def _learned_repair(conn: sqlite3.Connection, listing_id: int) -> str | None:
    """24.10: этот же текст админ уже разбирал в очереди «Ремонт» — его ответ ('yes' / 'no' / '' = не указано)."""
    r = conn.execute("""SELECT r.value FROM learned_rules r WHERE r.kind = 'frag_repair' AND r.key IN
                        (SELECT fragment_hash FROM listing_events WHERE listing_id = ? AND fragment_hash IS NOT NULL)
                        ORDER BY r.ts DESC LIMIT 1""", (listing_id,)).fetchone()
    if not r:
        return None
    try:
        return str(json.loads(r[0]).get("repair") or "")
    except (TypeError, ValueError):
        return None


# 24.10d (Артём: «чтобы конкретные написания он запоминал»): слова из очереди «Ремонт» — правило для ВСЕХ объявлений.
# learned_rules kind='repair_phrase', key — слова (как в search_text: строчные, ё→е), value {"repair": "yes"|"no"|""}
# ("" — эти слова не про ремонт квартиры: вырезаются из текста перед правилами). Кэш в памяти процесса — минута.
_phrases = {"t": 0.0, "sig": None, "v": {}, "off": {}}
# 31.10 (Артём: «правила, которые я добавил, как будто не действуют»): одно общее слово о состоянии решать не может —
# «ремонт» стоит и в «с ремонтом», и в «без ремонта», «требует ремонта». Такие слова не принимаем, а уже выученные — выключены.
_GENERIC = re.compile(r"(?:ремонт|отделк|состояни)\w*")


def generic_phrase(key: str) -> bool:
    return bool(_GENERIC.fullmatch(key.strip()))


def _phrase_rx(k: str) -> re.Pattern:
    """Слова — только целиком: «рем» не находится в «ремонт», «ремонт» — в «евроремонт» и «ремонта»."""
    return re.compile(r"(?<!\w)" + re.escape(k) + r"(?!\w)")


def repair_phrases(conn: sqlite3.Connection, fresh: bool = False, disabled: bool = False) -> dict[str, str]:
    """Выученные слова {слова: 'yes'|'no'|''}. Перечитываем, как только в базе что-то поменялось (выучили / забыли в любом
    процессе сайта или в worker) — раньше кэш жил минуту, и другой процесс мог пересчитать объект по старым словам.
    disabled=True — выключенные общие слова (для «Как сервис решил»)."""
    sig = tuple(conn.execute("SELECT COUNT(*), COALESCE(MAX(ts), 0) FROM learned_rules WHERE kind = 'repair_phrase'").fetchone())
    if fresh or sig != _phrases["sig"] or time.time() - _phrases["t"] > 600:
        v, off = {}, {}
        for k, val in conn.execute("SELECT key, value FROM learned_rules WHERE kind = 'repair_phrase'"):
            try:
                (off if generic_phrase(k) else v)[k] = str(json.loads(val).get("repair") or "")
            except (TypeError, ValueError):
                continue
        _phrases.update(t=time.time(), sig=sig, v=v, off=off)
    return _phrases["off"] if disabled else _phrases["v"]


def phrase_hits(text: str, phrases: dict[str, str]) -> list[tuple[str, str]]:
    return [(k, v) for k, v in phrases.items() if k in text and _phrase_rx(k).search(text)]


def repair_by_phrases(text: str, phrases: dict[str, str]) -> tuple[str | None, int]:
    """Состояние по тексту с учётом выученных слов: (repair, doubt). Слова решают; правила по остальному тексту
    спорят с ними — объект остаётся в очереди «Ремонт» на проверку."""
    t = textnorm.norm(text)
    found = phrase_hits(t, phrases)
    hits = {v for _, v in found if v}
    for k, _ in sorted(found, key=lambda kv: -len(kv[0])):   # выученные слова (и «не про ремонт») не мешают правилам
        t = _phrase_rx(k).sub(" ", t)
    rule, doubt = rules.detect_repair(t), int(rules.repair_doubt(t))
    if hits:
        val = "no" if "no" in hits else "yes"
        return val, int(len(hits) > 1 or (rule is not None and rule != val))
    return rule, doubt


_REP = {"yes": "с ремонтом", "no": "без ремонта", "": "не про ремонт", None: "не указано"}


def explain_repair(conn: sqlite3.Connection, r: sqlite3.Row) -> dict:
    """31.10 (Артём: «разбор правила по ремонту, чтобы было понятно, что выключено»): цепочка решения для окна разбора —
    в том же порядке, что _reindex: ваша правка → ваш ответ по этому тексту → выученные слова → правила.
    Шаг: {name, state: 'decide' (решило) | 'on' (сработало, но решил шаг выше) | 'off' (нашлось, но выключено) | 'none' (нет), value, note}."""
    steps = []
    decided = None

    def add(name, state, value, note):
        nonlocal decided
        if state == "decide":
            if decided:   # решил шаг выше — этот только «сработал»
                state, note = "on", (note + " — " if note else "") + f"но решает «{decided}» выше"
            else:
                decided = name
        steps.append({"name": name, "state": state, "value": value, "note": note})

    try:
        af = json.loads(r["admin_fields"] or "{}")
    except (TypeError, ValueError):
        af = {}
    if "repair" in af:
        add("Ваша правка", "decide", _REP.get(af["repair"] or None), "вы поставили вручную — правила и слова не трогают")
    else:
        add("Ваша правка", "none", "нет", "вручную не правили")
    fr = _learned_repair(conn, r["id"])
    if fr is not None:
        add("Ваш ответ по этому тексту", "decide", _REP.get(fr or None), "этот же текст вы уже разбирали")
    else:
        add("Ваш ответ по этому тексту", "none", "нет", "этот текст ещё не разбирали")
    text = textnorm.norm(r["search_text"] or "")
    hit = phrase_hits(text, repair_phrases(conn))
    yes_no = [(k, v) for k, v in hit if v]
    if yes_no:
        val = "no" if any(v == "no" for _, v in yes_no) else "yes"
        add("Выученные слова", "decide", _REP[val], ", ".join(f"«{k}» = {_REP[v]}" for k, v in yes_no)
            + (" — «без ремонта» важнее" if len({v for _, v in yes_no}) > 1 else ""))
    else:
        add("Выученные слова", "none", "нет", "ваших слов в тексте нет" if not hit else "")
    off = [k for k, v in hit if not v]
    if off:
        steps.append({"name": "Слова «не про ремонт»", "state": "off", "value": "выключены",
                      "note": ", ".join(f"«{k}»" for k in off) + " — вы отметили, что это не про ремонт квартиры; правила их не видят"})
    gen = phrase_hits(text, repair_phrases(conn, disabled=True))
    if gen:
        steps.append({"name": "Слишком общие слова", "state": "off", "value": "выключены",
                      "note": ", ".join(f"«{k}» = {_REP[v or None] if v else 'не про ремонт'}" for k, v in gen)
                      + " — одно такое слово бывает и в «с ремонтом», и в «без ремонта»; выделите фразу целиком"})
    for k, _ in sorted(hit, key=lambda kv: -len(kv[0])):
        text = _phrase_rx(k).sub(" ", text)
    h = rules.repair_hits(text)
    if h["building"]:
        steps.append({"name": "Про дом, не про квартиру", "state": "off", "value": "выключено",
                      "note": ", ".join(f"«{w}»" for w in h["building"]) + " — капремонт, подъезд, крыша: не считаем"})
    if h["no"]:
        add("Правило «без ремонта»", "decide", "без ремонта", ", ".join(f"«{w}»" for w in h["no"]))
    else:
        add("Правило «без ремонта»", "none", "не нашлось", "ПЧО, черновая, без/под ремонт, требует ремонта, старый ремонт…")
    if h["yes"]:
        if h["no"] and not decided.startswith(("Ваш", "Выуч")):
            steps.append({"name": "Правило «с ремонтом»", "state": "off", "value": "выключено",
                          "note": ", ".join(f"«{w}»" for w in h["yes"]) + " — но «без ремонта» важнее, и объект под вопросом"})
        else:
            add("Правило «с ремонтом»", "decide", "с ремонтом", ", ".join(f"«{w}»" for w in h["yes"]))
    else:
        loose = [w for w in h["talk"] if w.startswith("ремонт")]
        if loose:   # слово есть, но правило его не засчитывает — это «выключено», а не «нет»
            steps.append({"name": "Правило «с ремонтом»", "state": "off", "value": "«ремонт» одним словом",
                          "note": "без «с ремонтом», «свежий», «сделан», «евро»… не считаем — непонятно, есть ремонт или нужен"})
        else:
            add("Правило «с ремонтом»", "none", "не нашлось", "евроремонт, с ремонтом, свежий ремонт, чистовая, въезжай и живи…")
    if not decided:
        steps.append({"name": "Итог", "state": "none", "value": "не указано",
                      "note": "ни один шаг не решил" + (" — но слова о состоянии есть, поэтому объект в очереди"
                                                        if r["repair_doubt"] else "")})
    why = None
    if r["repair_doubt"]:
        why = ("найдены и «с ремонтом», и «без ремонта»" if h["no"] and h["yes"]
               else "выученные слова спорят между собой или с правилами" if yes_no
               else "в тексте есть " + ", ".join(f"«{w}»" for w in h["talk"][:3]) + ", но ни одна фраза правила не подошла"
               if h["talk"] else "в тексте говорят о состоянии, но ни одна фраза правила не подошла")
    # 31.10: записанное в базе расходится с тем, что решают правила и слова сейчас (объект считали по старым словам) —
    # пересчитываем этот объект сразу и говорим об этом
    fixed = None
    if "repair" not in af:
        now = repair_now(conn, r["id"], r["search_text"] or "")
        if now != (r["repair"], r["repair_doubt"]):
            fixed = f"было записано «{_REP.get(r['repair'])}» по старым словам — пересчитано: «{_REP.get(now[0])}»"
            _reindex(conn, r["id"], r["search_text"] or "")
            conn.commit()
            if not now[1]:
                why = None
    return {"steps": steps, "result": _REP.get(repair_now(conn, r["id"], r["search_text"] or "")[0] if "repair" not in af
                                                else (af["repair"] or None)), "doubt": why, "fixed": fixed}


def learn_repair_phrase(conn: sqlite3.Connection, phrase: str, value: str) -> dict:
    """Запомнить слова и сразу пересчитать все объявления, где они есть (поправленные админом — как есть)."""
    key = textnorm.norm(phrase).strip(" .,;:!?«»\"'()-")
    if not 3 <= len(key) <= 80:
        return {"error": "Выделите слова о состоянии: от 3 до 80 знаков."}
    if generic_phrase(key):
        return {"error": f"«{key}» одно слово решать не может — оно бывает и в «с ремонтом», и в «без ремонта». "
                         "Выделите фразу целиком: «отделка ремонт мебель», «требует ремонта», «свежий ремонт»."}
    val = {"yes": "yes", "no": "no", "none": ""}.get(value)
    if val is None:
        return {"error": "Не понял, что значат эти слова."}
    label = f"«{key}» — {({'yes': 'с ремонтом', 'no': 'без ремонта'}).get(val, 'не про ремонт квартиры')}"
    conn.execute("""INSERT INTO learned_rules (kind, key, value, label, n, ts) VALUES ('repair_phrase', ?, ?, ?, 1, ?)
                    ON CONFLICT(kind, key) DO UPDATE SET value = excluded.value, label = excluded.label, n = n + 1, ts = excluded.ts""",
                 (key, json.dumps({"repair": val}, ensure_ascii=False), label, int(time.time())))
    repair_phrases(conn, fresh=True)
    return {"ok": True, "phrase": key, "label": label, "changed": recheck_phrase(conn, key)}


def repair_now(conn: sqlite3.Connection, listing_id: int, text: str) -> tuple[str | None, int]:
    """Состояние без учёта ручной правки: ваш ответ по этому тексту → выученные слова → правила."""
    learned = _learned_repair(conn, listing_id)
    if learned is not None:
        return learned or None, 0
    return repair_by_phrases(text, repair_phrases(conn))


def _rows_repair(conn: sqlite3.Connection, rows) -> int:
    """Пересчитать ремонт по тексту у карточек без явно выбранного состояния."""
    n = 0
    for r in rows:
        if r["own_repair"] or (r["admin_fields"] and '"repair"' in r["admin_fields"]):
            continue
        rep, doubt = repair_now(conn, r["id"], r["search_text"] or "")
        if (rep, doubt) != (r["repair"], r["repair_doubt"]):
            conn.execute("UPDATE listings SET repair = ?, repair_doubt = ? WHERE id = ?", (rep, doubt, r["id"]))
            n += 1
    return n


def recheck_phrase(conn: sqlite3.Connection, key: str) -> int:
    """Пересчитать объявления, где есть эти слова (после «выучить» / «забыть»). 01.11: порциями по 300 с записью после
    каждой — раньше всё шло одной записью, и при тысячах объявлений с «ремонт» база была занята надолго."""
    rows = conn.execute("""SELECT id, search_text, repair, repair_doubt, own_repair, admin_fields FROM listings
                           WHERE instr(search_text, ?) > 0""", (key,)).fetchall()
    n = 0
    for i in range(0, len(rows), 300):
        n += _rows_repair(conn, rows[i:i + 300])
        conn.commit()
    return n


def _reindex(conn: sqlite3.Connection, listing_id: int, text: str, *, repair_text: str | None = None) -> None:
    conn.execute("DELETE FROM listings_fts WHERE rowid = ?", (listing_id,))
    conn.execute("INSERT INTO listings_fts(rowid, search_text) VALUES (?, ?)", (listing_id, text))
    # состояние «с ремонтом / без ремонта» — по тому же тексту (фильтр «Ремонт»); тот же текст админ уже разбирал — его ответ;
    # дальше — выученные слова (repair_phrase), потом правила
    rep, doubt = repair_now(conn, listing_id, text if repair_text is None else repair_text)
    conn.execute("""UPDATE listings SET repair = CASE WHEN json_type(admin_fields, '$.repair') IS NOT NULL
                    THEN NULLIF(json_extract(admin_fields, '$.repair'), '') ELSE COALESCE(own_repair, ?) END,
                    repair_doubt = CASE WHEN own_repair IS NOT NULL OR json_type(admin_fields, '$.repair') IS NOT NULL
                    THEN 0 ELSE ? END WHERE id = ?""", (rep, doubt, listing_id))


REPAIR_V = "6"   # 31.10: выученные слова — целым словом, общие («ремонт») выключены; пересчёт всех по текущим словам


def backfill_repair(conn: sqlite3.Connection, budget_s: float = 3.0) -> int:
    """Один раз после обновления правил (state repair_v): проставить состояние всем объектам (поправленные админом — как есть).
    01.11 («database is locked» после обновления): раньше — все объекты одной записью вместе с поиском (FTS), база была занята
    десятки секунд. Теперь только ремонт, порциями по 300 с записью после каждой, не дольше budget_s за цикл worker;
    где остановились — state repair_v_pos, следующий цикл продолжает."""
    from . import db
    if db.get_state(conn, "repair_v") == REPAIR_V:
        return 0
    pos = int(db.get_state(conn, "repair_v_pos") or 0)
    t0, n = time.monotonic(), 0
    while time.monotonic() - t0 < budget_s:
        rows = conn.execute("""SELECT id, search_text, repair, repair_doubt, own_repair, admin_fields FROM listings
                               WHERE id > ? ORDER BY id LIMIT 300""", (pos,)).fetchall()
        if not rows:
            db.set_state(conn, "repair_v", REPAIR_V)
            db.set_state(conn, "repair_v_pos", "0")
            conn.commit()
            break
        n += _rows_repair(conn, rows)
        pos = rows[-1]["id"]
        db.set_state(conn, "repair_v_pos", str(pos))
        conn.commit()
    return n


def _price_m2(price, area) -> int | None:
    if price and area and area > 5:
        return int(round(price / area))
    return None


def _stored_contacts(raw) -> set[str]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return set()
    if not isinstance(values, (list, dict)):
        return set()
    return {phone for value in values if (phone := rules.contact_phone(value))}


def hide_contactless_chat_listings(conn: sqlite3.Connection) -> int:
    """Скрывает опубликованные объявления из чатов без номера в карточке, тексте и истории."""
    hidden = 0
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""SELECT id, phones, phone_roles, fragment, description FROM listings
                                WHERE source='chat' AND merged_into IS NULL AND hidden_reason IS NOT 'no_contact'""").fetchall()
        for row in rows:
            if (_stored_contacts(row["phones"]) or _stored_contacts(row["phone_roles"])
                    or rules.find_phones(row["fragment"]) or rules.find_phones(row["description"])):
                continue
            events = conn.execute("""SELECT DISTINCT e.phones,m.sender FROM listing_events e
                LEFT JOIN messages m ON m.id=e.message_id WHERE e.listing_id=?""", (row["id"],))
            if any(_stored_contacts(phones) or rules.contact_phone(sender) for phones, sender in events):
                continue
            hidden += conn.execute("""UPDATE listings SET is_active=0,hidden_reason='no_contact'
                                      WHERE id=?""", (row["id"],)).rowcount
        if hidden:
            conn.execute("""INSERT INTO state(key,value) VALUES ('cache_ver',?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(time.time()),))
    return hidden


def save_object(conn: sqlite3.Connection, o: parser.ParsedObject, message_id: int | None, ts: int) -> tuple[int, str]:
    """Создаёт новый объект или обновляет найденный дубль. Возвращает (id, как сопоставили)."""
    from . import applet, offers
    managed = applet.active_numbers(conn) if message_id is not None else set()
    if managed:
        if applet.only_catalog_phones(o.phones, managed):
            return 0, "appletv"
        o.phones, o.phone_roles = applet.exclude_catalog_contacts(o.phones, o.phone_roles, managed)
    o.phones = list(dict.fromkeys(phone for value in o.phones if (phone := rules.contact_phone(value))))
    if not o.phones:
        o.phones = [phone for phone in rules.extract_phones(o.fragment) if phone not in managed]
        for phone in o.phones:
            o.phone_roles.setdefault(phone, "text")
    if not o.phones:
        contact = next((phone for raw in o.phone_roles if (phone := rules.contact_phone(raw))), None)
        if not contact and message_id is not None:
            message = conn.execute("SELECT sender FROM messages WHERE id=?", (message_id,)).fetchone()
            sender = rules.contact_phone(message["sender"]) if message else None
            contact = sender if sender not in managed else None
            if contact:
                o.phone_roles.setdefault(contact, "sender")
        if not contact:
            return 0, "no_contact"
        o.phones = [contact]
    # Правки админа (ЖК/район) — до поиска дублей: объявление совпадёт с уже исправленной карточкой
    osmaddr.apply(conn, o)      # опечатка в улице («Командоская») — до правил и дублей: одна улица, а не две
    from . import placehints
    placehints.apply_phrases(conn, o)   # 16.11: ваши объяснения «эти слова = район / ЖК / улица» — пустые поля
    learning.apply(conn, o)
    if o.complex:   # «Краснодар», «Жилой квартал»… — не ЖК; тот же ЖК в другом написании — принятое в базе название
        from . import cxnorm, geoaudit
        o.complex = cxnorm.with_number(o.complex, o.fragment)   # «Самолёт» + в тексте «Самолёт-1» → «Самолёт 1»
        o.complex = None if geoaudit.is_junk_complex(o.complex) else cxnorm.canonical(conn, o.complex)
    fh = dedupe.fragment_hash(o.fragment)
    d = o.to_dict()
    from .rules import multi_units
    d["multi_units"] = multi_units(o.fragment) or None
    from .pricefix import MERGE_MAX_JUMP, check as price_check, learned_price
    was_price = d["price"]
    d["price"], d["price_doubt"] = price_check(d["price"], d["deal"], d["type"], d["area"])   # склейку повторов это не меняет (P3)
    if was_price and d["price"] and d["price"] > was_price and rules.explicit_rub(o.fragment, was_price):
        d["price"], d["price_doubt"] = was_price, True   # 10.11 (Д1): «20000₽» в тексте — не «20 млн»; лучше «Цена уточняется»
    ban = conn.execute("SELECT listing_id FROM banned WHERE kind = 'frag' AND key = ?", (fh,)).fetchone()
    if ban is not None:   # этот текст админ удалил навсегда
        return ban[0] or 0, "banned"
    contact = phonegroups.primary_contact(d["phones"]) or phonegroups.primary_contact(d["phone_roles"])
    blocked = banned_phones(conn)
    if contact in blocked or blocked.intersection(d["phones"]):   # номер удалён админом целиком
        return 0, "banned"
    if checked := learned_price(conn, o.fragment, d["deal"], d["type"], d["area"]):
        d["price"], d["price_doubt"] = checked, False
        d["disputes"].pop("price", None)
    learned_fix(conn, fh, d)   # точное исправление этого объявления важнее правила записи
    partner = rules.normalize_phone(config.FEED_PHONE)
    partner_offer = bool(partner and {rules.normalize_phone(phone) for phone in d["phones"]} == {partner})
    if partner_offer and d.get("article"):
        matches = conn.execute("""SELECT id FROM listings WHERE source='feed' AND ext_id LIKE 'feed:%'
                                AND article=? AND deal=? AND is_active=1 LIMIT 2""",
                               (d["article"], d["deal"])).fetchall()
        if len(matches) == 1:
            own = matches[0]
            conn.execute(
                "INSERT INTO listing_events (listing_id, message_id, ts, price, phones, fragment_hash, match) "
                "VALUES (?,?,?,?,?,?,'strely')", (own["id"], message_id, ts, d["price"], json.dumps(d["phones"]), fh))
            return own["id"], "strely"
    match, why = dedupe.find_match(conn, o, fh, ts)
    if match is not None and match["hidden_reason"] == offers.MERGED_REPEAT:
        original = offers.merged_listing(conn, match)
        conn.execute("""INSERT INTO listing_events (listing_id,message_id,ts,price,phones,fragment_hash,match)
                        VALUES (?,?,?,?,?,?,'merged_repeat')""",
                     (original["id"], message_id, ts, d["price"], json.dumps(d["phones"]), fh))
        conn.execute("UPDATE listings SET seen_count=seen_count+1 WHERE id=?", (original["id"],))
        return original["id"], "merged_repeat"
    if match is not None and match["hidden_reason"] == "admin":   # тот же объект, удалённый админом
        return match["id"], "banned"

    if match is None:
        d["title"] = make_title(d)
        d["search_text"] = make_search_text(d)
        cur = conn.execute(
            """INSERT INTO listings (type, deal, rooms, area, land, floor, floors, price, price_m2,
                   district, complex, settlement, street, house, title, description, fragment, phones,
                   first_seen, last_seen, seen_count, is_active, search_text, room_kind, rooms_mask, article,
                   extra_districts, phone_roles, description_ts, added_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,1,?,?,?,?,?,?,?,?)""",
            (d["type"], d["deal"], d["rooms"], d["area"], d["land"], d["floor"], d["floors"], d["price"],
             _price_m2(d["price"], d["area"]), d["district"], d["complex"], d["settlement"], d["street"],
             d["house"], d["title"], d["description"], d["fragment"], json.dumps(d["phones"], ensure_ascii=False),
             ts, ts, d["search_text"], d["room_kind"], rooms_mask(d["room_kind"], d["rooms"]), d["article"],
             json.dumps(d.get("extra_districts") or [], ensure_ascii=False),
             json.dumps(d.get("phone_roles") or {}, ensure_ascii=False), ts, int(time.time())),
        )
        lid = cur.lastrowid
        if d.get("multi_units") or d.get("price_doubt"):
            conn.execute("UPDATE listings SET multi_units = ?, price_doubt = ? WHERE id = ?",
                         (d.get("multi_units"), 1 if d.get("price_doubt") else None, lid))
        why = "new"
    else:
        lid = match["id"]
        cur_d = dict(match)
        # Заполняем пропуски, обновляем цену на более свежую. Описание
        # не затираем коротким — берём более содержательное.
        merged = dict(cur_d)
        for k in ("rooms", "room_kind", "area", "land", "floor", "floors", "district", "complex", "settlement",
                  "street", "house", "article"):
            if merged.get(k) in (None, "") and d.get(k) not in (None, ""):
                merged[k] = d[k]
        model_fields = {}
        if cur_d["source"] == "chat" and not cur_d["admin_fixed"] and ts >= cur_d["last_seen"] \
                and ts > (cur_d["owner_edited_at"] or 0):
            model_fields = parser.model_dispute_fields(d, d["disputes"])
            merged.update({k: d[k] for k in model_fields if k != "price"})
        for k, v in json.loads(cur_d.get("admin_fields") or "{}").items():   # поправленное админом — главнее повтора
            if k in merged and k != "repair":
                merged[k] = v
        # Карточкой управляет агент (кабинет): его цену меняет только более свежий пост, описание не трогаем
        owned = bool(cur_d.get("owner_user_id"))
        new_price = confirmed_price = False
        exact_revision = why == dedupe.PRICE_REVISION_MATCH
        stale_revision = (ts <= dedupe.price_revision_time(conn, match) if exact_revision else
                          why == "repost" and dedupe.is_price_revision(o.fragment, d["price"], match, o.street))
        # Акт 14.10, Б2: повтор другого типа/комнатности, с ценой «под вопросом» или дальше 25 % от прежней —
        # цену карточки не перебивает (обычно это чужой объект, склеенный по похожему тексту)
        other = ((d.get("type") and cur_d.get("type") and d["type"] != cur_d["type"] and {d["type"], cur_d["type"]} != {"flat", "new"})
                 or (d.get("rooms") is not None and cur_d.get("rooms") is not None and d["rooms"] != cur_d["rooms"]))
        jump = bool(d["price"] and cur_d["price"] and not cur_d.get("price_doubt")
                    and abs(d["price"] - cur_d["price"]) / cur_d["price"] > MERGE_MAX_JUMP)
        same_text_model_price = ("price" in model_fields and model_fields["price"] == d["price"]
                                 and not cur_d["price_fixed"] and fh == dedupe.fragment_hash(cur_d["fragment"] or ""))
        if not stale_revision and (exact_revision or ts >= cur_d["last_seen"]) and d["price"] \
                and ts > (cur_d.get("owner_edited_at") or 0) \
                and (same_text_model_price or (not other and not jump)) \
                and not (d.get("price_doubt") and not cur_d.get("price_doubt")):
            confirmed_price = d["price"] == cur_d["price"] and not d.get("price_doubt")
            if not cur_d.get("price_fixed") or d["price"] not in (cur_d.get("price_wrong"), cur_d["price"]):
                new_price = d["price"] != cur_d["price"]
                merged["price"] = d["price"]   # исправленную админом цену меняет только действительно новая цена
        # Описание берём более полное, но не теряем то, где назван ЖК/улица карточки
        # (иначе в карточке «ЖК Мечта», а в описании про ЖК ни слова)
        def mentions(desc: str | None) -> int:
            w = words(desc or "")
            return sum(1 for v in (merged.get("complex"), merged.get("street")) if v and words(v) and words(v) in w)
        keep_text = stale_revision or (exact_revision and d["price"] != merged["price"])
        if not keep_text and not owned and d["description"] and (new_price or mentions(d["description"]) > mentions(cur_d["description"]) or (
                mentions(d["description"]) == mentions(cur_d["description"])
                and len(d["description"] or "") > len(cur_d["description"] or "") * 1.2)):
            merged["description"] = d["description"]   # новая цена — значит, и текст этого (свежего) поста
        # Агент отметил «продано» — повторы старого поста объект не возвращают (только новый пост через 3 дня)
        active = 0 if cur_d.get("sold_at") and ts < cur_d["sold_at"] + 3 * 86400 else 1
        if not keep_text and ((new_price and (exact_revision or not owned) and d["fragment"])
                             or len(d["fragment"] or "") > len(cur_d["fragment"] or "")):
            merged["fragment"] = d["fragment"]
        roles = json.loads(cur_d.get("phone_roles") or "{}")
        for p, role in (d.get("phone_roles") or {}).items():
            if roles.get(p) != "text":   # «в тексте» важнее «прислал»
                roles[p] = role
        merged["title"] = make_title(merged)
        merged["search_text"] = make_search_text(merged)
        geo_reset = (merged["street"] != cur_d["street"] or merged["house"] != cur_d["house"]
                     or merged["complex"] != cur_d["complex"])
        conn.execute(
            """UPDATE listings SET rooms=?, area=?, land=?, floor=?, floors=?, price=?, price_m2=?, district=?,
                   complex=?, settlement=?, street=?, house=?, title=?, description=?, fragment=?, phones=?,
                   last_seen=MAX(last_seen, ?), first_seen=MIN(first_seen, ?), seen_count=seen_count+1,
                   is_active=?, sold_at=CASE WHEN ? THEN NULL ELSE sold_at END, search_text=?, geo_status=CASE WHEN ? AND geo_status NOT IN ('manual', 'feed') THEN 'pending' ELSE geo_status END,
                   room_kind=?, rooms_mask=?, article=?, extra_districts=?, phone_roles=?,
                   description_ts=CASE WHEN ? THEN ? ELSE description_ts END,
                   price_doubt=CASE WHEN ? THEN ? ELSE price_doubt END
               WHERE id=?""",
            (merged["rooms"], merged["area"], merged["land"], merged["floor"], merged["floors"], merged["price"],
             _price_m2(merged["price"], merged["area"]), merged["district"], merged["complex"], merged["settlement"],
             merged["street"], merged["house"], merged["title"], merged["description"], merged["fragment"],
             merged["phones"], ts, ts, active, active, merged["search_text"], geo_reset,
             merged.get("room_kind"), rooms_mask(merged.get("room_kind"), merged["rooms"]), merged.get("article"),
             json.dumps(list(dict.fromkeys(json.loads(cur_d.get("extra_districts") or "[]") + (d.get("extra_districts") or []))),
                        ensure_ascii=False), json.dumps(roles, ensure_ascii=False),
             merged["description"] != cur_d["description"], ts,
             new_price or confirmed_price, 1 if d.get("price_doubt") else None, lid),
        )
        d["search_text"] = merged["search_text"]
    _reindex(conn, lid, d["search_text"])
    # «Под задатком», «забронирована» — с продажи снят сразу; новый пост без задатка возвращает объект
    from .rules import under_deposit, is_sold
    from .region import mark_foreign
    # 10.11: Адлер, Сочи, Москва, «вид на море» — объект остаётся на сайте, но с районом «Не Краснодар» (Артём: «не снимать,
    # а фильтровать как не Краснодар в районах»)
    mark_foreign(conn, lid, o.fragment)
    if is_sold(o.fragment):   # 18.10: «Квартира продана» — с сайта сразу (новый пост без «продана» вернёт объект)
        conn.execute("""UPDATE listings SET is_active = 0, hidden_reason = 'sold_text', sold_at = COALESCE(sold_at, ?)
                        WHERE id = ? AND source NOT IN ('own', 'feed')""", (int(time.time()), lid))
    elif under_deposit(o.fragment):
        conn.execute("UPDATE listings SET is_active = 0, hidden_reason = 'deposit' WHERE id = ? AND source NOT IN ('own', 'feed')", (lid,))
    else:
        conn.execute("""UPDATE listings SET hidden_reason = NULL,
                        sold_at = CASE WHEN hidden_reason = 'sold_text' THEN NULL ELSE sold_at END
                        WHERE id = ? AND hidden_reason IN ('deposit', 'sold_text')""", (lid,))
    conn.execute(
        "INSERT INTO listing_events (listing_id, message_id, ts, price, phones, fragment_hash, match) VALUES (?,?,?,?,?,?,?)",
        (lid, message_id, ts, d["price"], json.dumps(d["phones"]), fh, why),
    )
    return lid, why


def resolve_parse_disputes(conn: sqlite3.Connection, limit: int = 100) -> dict:
    """Разбирает сохранённые расхождения по ответам DeepSeek, уже записанным при импорте."""
    from .pricefix import plausible

    rows = conn.execute("""SELECT * FROM listings WHERE is_active=1 AND source='chat'
        AND admin_fixed=0 AND parse_dispute IS NOT NULL ORDER BY id DESC LIMIT ?""", (limit,)).fetchall()
    if not rows:
        return {}
    changed = 0
    now = int(time.time())
    with conn:
        for row in rows:
            try:
                evidence = json.loads(row["parse_dispute"])
            except (TypeError, ValueError):
                evidence = {}
            current = dict(row)
            proposed = parser.model_dispute_fields(current, evidence) if isinstance(evidence, dict) else {}
            # При сохранении спора фиксировались оба значения. Более новая правка важнее старого спора.
            fields = {k: v for k, v in proposed.items() if k in evidence and isinstance(evidence[k], dict)
                      and current[k] == evidence[k].get("rules") and v != current[k]}
            if row["owner_edited_at"]:
                fields.clear()
            if "price" in fields and (row["price_fixed"] or not plausible(fields["price"], row["deal"], row["type"],
                                                                          fields.get("area", row["area"]))):
                fields.pop("price")
            if "rooms" in fields and "room_kind" in proposed:
                fields["room_kind"] = proposed["room_kind"]
            floor, floors = (fields.get(k, row[k]) for k in ("floor", "floors"))
            if floor is not None and floors is not None and floor > floors:
                fields.pop("floor", None)
                fields.pop("floors", None)
            sets = {"parse_dispute": None}
            if fields:
                current.update(fields)
                sets.update(fields, price_m2=_price_m2(current["price"], current["area"]),
                            rooms_mask=rooms_mask(current["room_kind"], current["rooms"]),
                            title=make_title(current))
                current["title"] = sets["title"]
                sets["search_text"] = make_search_text(current)
                if "price" in fields:
                    sets["price_doubt"] = None
                if "district" in fields:
                    sets["district_src"] = "ai"
                if fields.keys() & {"street", "house", "complex"} and row["geo_status"] not in ("manual", "feed", "learned"):
                    sets["geo_status"] = "pending"
            saved = conn.execute(f"""UPDATE listings SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?
                AND is_active=1 AND admin_fixed=0 AND parse_dispute=?
                AND owner_edited_at IS ? AND price_fixed=? AND fragment IS ? AND price IS ? AND last_seen=?""",
                (*sets.values(), row["id"], row["parse_dispute"], row["owner_edited_at"], row["price_fixed"],
                 row["fragment"], row["price"], row["last_seen"])).rowcount
            if not saved or not fields:
                continue
            changed += 1
            _reindex(conn, row["id"], sets["search_text"])
            conn.executemany("""INSERT INTO listing_edits(listing_id,user_id,ts,field,old,new,src)
                VALUES (?,0,?,?,?,?, 'нейросеть')""",
                ((row["id"], now, k, json.dumps(row[k], ensure_ascii=False), json.dumps(v, ensure_ascii=False))
                 for k, v in fields.items()))
        if changed:
            conn.execute("""INSERT INTO state(key,value) VALUES ('cache_ver',?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(time.time()),))
    return {"checked": len(rows), "updated": changed}


def fix_settlement_districts(conn: sqlite3.Connection) -> int:
    """Один раз (state settle_v1, приёмка 18.10, п. 12): станицам и посёлкам вне Краснодара раньше ставился район города по
    улице («Ст. Марьянская, ул. Красная» → «Горгаз»). Снимаем такой район, если он взят по улице и в тексте его нет.
    Правленное админом и фид не трогаем; журнал «проверка района»."""
    from . import geo
    n, now = 0, int(time.time())
    for r in conn.execute("""SELECT id, district, street, settlement, fragment, description FROM listings
                             WHERE settlement IS NOT NULL AND district IS NOT NULL AND street IS NOT NULL
                             AND source = 'chat' AND COALESCE(admin_fixed, 0) = 0""").fetchall():
        if geo.canonical_district(r["settlement"]) or geo.district_by_street(r["street"]) != r["district"]:
            continue
        if geo.find_district_in_text(r["fragment"] or r["description"] or "") == r["district"]:
            continue
        conn.execute("UPDATE listings SET district = NULL WHERE id = ?", (r["id"],))
        conn.execute("""INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new, src)
                        VALUES (?, 0, ?, 'district', ?, NULL, 'проверка района')""", (r["id"], now, r["district"]))
        n += 1
    conn.commit()
    return n


def hide_sold(conn: sqlite3.Connection) -> int:
    """Один раз (state sold_v1, приёмка 18.10): уже собранные «Квартира продана / снята с продажи» — снять с сайта."""
    from .rules import is_sold
    n, now = 0, int(time.time())
    for r in conn.execute("""SELECT id, fragment, description FROM listings WHERE is_active = 1
                             AND source NOT IN ('own', 'feed') AND COALESCE(admin_fixed, 0) = 0""").fetchall():
        if is_sold(r["fragment"] or r["description"]):
            conn.execute("UPDATE listings SET is_active = 0, hidden_reason = 'sold_text', sold_at = COALESCE(sold_at, ?) WHERE id = ?",
                         (now, r["id"]))
            n += 1
    conn.commit()
    return n


def hide_deposits(conn: sqlite3.Connection) -> int:
    """Один раз (state deposit_v1): уже собранные объекты «под задатком» — снять с сайта."""
    from .rules import under_deposit
    n = 0
    for r in conn.execute("""SELECT id, fragment, description FROM listings WHERE is_active = 1
                             AND source NOT IN ('own', 'feed')""").fetchall():
        if under_deposit(r["fragment"] or r["description"]):
            conn.execute("UPDATE listings SET is_active = 0, hidden_reason = 'deposit' WHERE id = ?", (r["id"],))
            n += 1
    conn.commit()
    return n


def add_message(conn: sqlite3.Connection, *, source: str, text: str, ts: int | None = None,
                profile_id: str | None = None, chat_id: str | None = None, chat_name: str | None = None,
                msg_id: str | None = None, sender: str | None = None, sender_name: str | None = None,
                commit: bool = True, track_edits: bool = False) -> int | None:
    """Сохраняет сообщение. None — этот идентификатор уже принят в том же чате."""
    ts = int(ts or time.time())
    digest = text_hash(text)
    msg_id = msg_id or digest + str(ts)
    sql = """INSERT INTO messages (source,profile_id,chat_id,chat_name,msg_id,sender,sender_name,text,text_hash,ts,revision_of)
             VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source,profile_id,msg_id) DO NOTHING"""
    values = (sender, sender_name, text, digest, ts)
    previous = None
    if profile_id and chat_id:
        scoped = db.scoped_message_id(profile_id, chat_id, msg_id)
        # Ключ этого чата может оставаться в базе после очистки исходного сообщения другого чата.
        found = conn.execute("""SELECT id,chat_id,msg_id,text_hash,ts FROM messages
                               WHERE source=? AND profile_id=? AND msg_id IN (?,?)""",
                             (source, profile_id, msg_id, scoped)).fetchall()
        previous = next((r for r in found if (not r["chat_id"] or r["chat_id"] == chat_id)), None)
        if previous is None and found:
            msg_id = scoped
    revision = None
    if previous is not None:
        if not track_edits or ts <= previous["ts"]:
            return None
        latest = conn.execute("SELECT text_hash,ts FROM messages WHERE revision_of=? ORDER BY ts DESC LIMIT 1",
                              (previous["id"],)).fetchone() or previous
        if ts <= latest["ts"] or digest == latest["text_hash"]:
            return None
        revision = previous["id"]
        msg_id = db.scoped_message_id(profile_id, chat_id, msg_id, ts, digest)
    cur = conn.execute(sql, (source, profile_id, chat_id, chat_name, msg_id, *values, revision))
    if commit:
        conn.commit()
    return cur.lastrowid if cur.rowcount else None


def process_message(conn: sqlite3.Connection, message_id: int, use_llm: bool | None = None) -> dict:
    m = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    if m is None:
        return {"status": "missing"}
    sender = rules.contact_phone(m["sender"])
    primary_sender = phonegroups.primary_contact((sender,))
    if m["status"] == "new" and (conn.execute(
            "SELECT 1 FROM banned WHERE kind = 'hash' AND key = ?", (m["text_hash"],)).fetchone()
            or (sender and {sender, primary_sender} & banned_phones(conn))):
        conn.execute("UPDATE messages SET status = 'skipped', kind = 'banned' WHERE id = ?", (m["id"],))
        conn.commit()
        return {"status": "banned"}
    from . import applet
    if applet.drops_chat(m["text"], sender, applet.active_numbers(conn)):
        conn.execute("UPDATE messages SET status='skipped', kind='appletv', objects=0 WHERE id=?", (m["id"],))
        conn.commit()
        return {"status": "appletv"}

    # Тот же текст уже разбирали (его разослали по десяткам чатов) — не тратим
    # нейросеть второй раз, просто отмечаем, что объект снова присылали.
    prev = conn.execute(
        "SELECT id, kind, objects, sender FROM messages WHERE text_hash = ? AND status = 'done' AND id != ? ORDER BY id DESC LIMIT 1",
        (m["text_hash"], m["id"]),
    ).fetchone()
    if prev is not None and prev["sender"] != m["sender"]:
        previous = rules.contact_phone(prev["sender"])
        if sender or previous:
            phonegroups.refresh(conn)
            if (phonegroups.canon(sender) != phonegroups.canon(previous)
                    and ((prev["objects"] or 0) > 1 or not rules.find_phones(m["text"]))):
                prev = conn.execute("""SELECT id,kind,objects,sender FROM messages
                    WHERE text_hash=? AND status='done' AND id!=? AND sender IS ? ORDER BY id DESC LIMIT 1""",
                                    (m["text_hash"], m["id"], m["sender"])).fetchone()
    listing_ids = []
    if prev is not None and prev["kind"] == "listing" and not (sender or rules.find_phones(m["text"])):
        conn.execute("""UPDATE messages SET status='done',kind='listing',objects=?,published_objects=0,
                         no_contact_objects=? WHERE id=?""", (prev["objects"], prev["objects"], m["id"]))
        conn.commit()
        return {"status": "done", "kind": "listing", "results": [{"listing_id": 0, "match": "no_contact"}]}
    if prev is not None:
        # только объекты, которые ещё есть в базе (удалённые по сроку — пропали вместе с карточкой)
        listing_ids = [r["listing_id"] for r in conn.execute(
            """SELECT DISTINCT e.listing_id FROM listing_events e JOIN listings l ON l.id = e.listing_id
               WHERE e.message_id = ? AND COALESCE(l.hidden_reason, '') NOT IN ('appletv_chat','no_contact')""",
            (prev["id"],))]
        # 24.10j: текст уже разбирали, но его объект(ы) удалили по сроку — разбираем заново, а не теряем объявление
        # (удалённое админом сюда не доходит: его текст в banned и отсекается выше)
        if not listing_ids and (prev["objects"] or 0) > 0 and prev["kind"] != "request":
            prev = None
    if prev is not None:
        for lid in listing_ids:
            conn.execute(
                "UPDATE listings SET last_seen = MAX(last_seen, ?), seen_count = seen_count + 1, "
                # 18.10: повтор возвращает на сайт только ушедшее в архив по сроку (hidden_reason пуст); скрытое по причине
                # (копия СТРЕЛ, дубль, отключённый чат, задаток, админ…) — не возвращаем
                "is_active = CASE WHEN hidden_reason IS NULL THEN 1 ELSE is_active END WHERE id = ?",
                (m["ts"], lid))
            if primary_sender:
                phonegroups.remember_primary_contact(conn, lid, "sender")
            conn.execute(
                "INSERT INTO listing_events (listing_id, message_id, ts, match) VALUES (?,?,?, 'repost')",
                (lid, m["id"], m["ts"]))
        n = len(listing_ids)
        conn.execute("""UPDATE messages SET status='done',kind=?,objects=?,published_objects=?,no_contact_objects=0
                         WHERE id=?""", (prev["kind"], n, n, m["id"]))
        if prev["kind"] == "request":
            from . import buyers
            buyers.save(conn, m)
        conn.commit()
        return {"status": "repost", "listings": listing_ids}

    try:
        hints = ()
        if use_llm or (use_llm is None and llm.available()):
            from .pricefix import model_hints
            hints = model_hints(conn, m["text"])
        options = {"price_hints": hints} if hints else {}
        kind, objects = parser.parse(m["text"], sender_phone=sender, use_llm=use_llm, **options)
    except Exception as e:  # noqa: BLE001 — одно кривое сообщение не должно останавливать поток
        log.exception("Ошибка разбора сообщения %s", m["id"])
        conn.execute("UPDATE messages SET status='error', error=? WHERE id=?", (str(e)[:500], m["id"]))
        conn.commit()
        return {"status": "error", "error": str(e)}

    # Пока DeepSeek отвечал, администратор мог остановить или удалить это сообщение.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    current = conn.execute("SELECT status,text_hash FROM messages WHERE id=?", (message_id,)).fetchone()
    if current is None or current["status"] != m["status"] or current["text_hash"] != m["text_hash"]:
        conn.rollback()
        return {"status": "changed"}
    results = []
    for o in objects:
        lid, why = save_object(conn, o, m["id"], m["ts"])
        results.append({"listing_id": lid, "match": why})
    published = sum(r["listing_id"] > 0 and r["match"] != "banned" for r in results)
    without_contact = sum(r["match"] == "no_contact" for r in results)
    conn.execute("""UPDATE messages SET status='done',kind=?,objects=?,published_objects=?,no_contact_objects=?
                     WHERE id=?""", (kind, len(objects), published, without_contact, m["id"]))
    if kind == "request":   # «куплю/ищу» — в ленту запросов покупателей
        from . import buyers
        buyers.save(conn, m)
    conn.commit()
    return {"status": "done", "kind": kind, "results": results}


def requeue_failed_llm_import(conn: sqlite3.Connection, now: int | None = None) -> int:
    """Возвращает в очередь актуальные сообщения, которые упали до вызова модели."""
    now = int(now or time.time())
    return conn.execute(
        """UPDATE messages SET status='new', error=NULL
           WHERE status='error' AND error=? AND ts >= ?""",
        ("name 'llm' is not defined", now - config.STALE_DAYS * 86400),
    ).rowcount


def process_pending(conn: sqlite3.Connection, limit: int = 200, use_llm: bool | None = None,
                    budget_s: float | None = None, now: int | None = None, *, catch_up: bool = False) -> int:
    """Обрабатывает свежие сообщения, в фоне отдавая одну из пяти позиций старой очереди."""
    now = int(now or time.time())
    # Старше STALE_DAYS — объект всё равно сразу ушёл бы в архив; не тратим нейросеть
    expiry = now - config.STALE_DAYS * 86400
    if conn.execute("SELECT 1 FROM messages INDEXED BY ix_messages_pending WHERE status='new' AND ts<? LIMIT 1",
                    (expiry,)).fetchone():
        conn.execute("UPDATE messages SET status='skipped',kind='expired' WHERE status='new' AND ts<?", (expiry,))
        conn.commit()
    started = time.monotonic()
    recent = [r["id"] for r in conn.execute("""SELECT id FROM messages INDEXED BY ix_messages_pending
                            WHERE status='new' ORDER BY ts DESC, id DESC LIMIT ?""", (limit,))]
    old = [r["id"] for r in conn.execute("""SELECT id FROM messages INDEXED BY ix_messages_pending WHERE status='new' AND ts<?
                            ORDER BY ts,id LIMIT ?""", (now - 900, limit // 5))] if catch_up else []
    old_ids = set(old)
    recent = [i for i in recent if i not in old_ids]
    ids = []
    for at, lid in enumerate(old):
        ids.extend(recent[at * 4:(at + 1) * 4])
        ids.append(lid)
    ids.extend(recent[len(old) * 4:])
    done = 0
    for i in ids[:limit]:
        process_message(conn, i, use_llm=use_llm)
        done += 1
        if done % 25 == 0:
            time.sleep(0.015)
        if budget_s is not None and time.monotonic() - started > budget_s:
            break
    return done


def skip_queue(conn: sqlite3.Connection, older_h: float | None = None, now: int | None = None) -> int:
    """18.10 (Артём: «кнопку сброса на всякий случай»): очередь сообщений не разбирать — старше older_h часов или всю.
    Сообщения не удаляются (status='skipped', kind='queue_reset'), объявления в них просто не разбираются."""
    now = int(now or time.time())
    if older_h:
        cur = conn.execute("UPDATE messages SET status = 'skipped', kind = 'queue_reset' WHERE status = 'new' AND ts < ?",
                           (now - int(older_h * 3600),))
    else:
        cur = conn.execute("UPDATE messages SET status = 'skipped', kind = 'queue_reset' WHERE status = 'new'")
    conn.commit()
    return cur.rowcount


def learned_fix(conn: sqlite3.Connection, fh: str, d: dict) -> None:
    for kind, val in conn.execute("SELECT kind, value FROM learned_rules WHERE kind IN ('frag_price', 'frag_deal', 'frag_fields') AND key = ?", (fh,)):
        v = json.loads(val)
        if kind == "frag_price" and v.get("price"):
            d["price"] = int(v["price"])
            d["price_doubt"] = False   # цену проверил админ — не «под вопросом»
            if d.get("disputes"):
                d["disputes"].pop("price", None)
        elif kind == "frag_deal" and v.get("deal") in ("sale", "rent"):
            d["deal"] = v["deal"]
        elif kind == "frag_fields":   # 18.10: этот текст админ уже поправлял (тип, комнаты, площадь, этаж, адрес…)
            for k, x in v.items():
                if k in FIELD_SPEC and k != "repair":
                    d[k] = x


def learn_listing_fix(conn: sqlite3.Connection, listing_id: int, kind: str, value: dict, label: str) -> int:
    """Запомнить правку админа для всех текстов этого объекта: повторы и тот же текст в других подборках — сразу верно."""
    hashes = [r[0] for r in conn.execute(
        "SELECT DISTINCT fragment_hash FROM listing_events WHERE listing_id = ? AND fragment_hash IS NOT NULL", (listing_id,))]
    now = int(time.time())
    for h in hashes:
        conn.execute("""INSERT INTO learned_rules (kind, key, value, label, n, ts) VALUES (?,?,?,?,1,?)
                        ON CONFLICT(kind, key) DO UPDATE SET value = excluded.value, label = excluded.label, n = n + 1, ts = excluded.ts""",
                     (kind, h, json.dumps(value, ensure_ascii=False), label, now))
    conn.commit()
    return len(hashes)


# 18.10 (Артём: «возможность изменения админом всех характеристик в одном месте — много ошибок»): поле → проверка значения
def _f(lo, hi, cast=float):
    def v(x):
        if x in (None, ""):
            return None
        try:
            x = cast(str(x).replace(",", ".").replace(" ", ""))
        except ValueError:
            raise ValueError("число") from None
        if not lo <= x <= hi:
            raise ValueError(f"от {lo} до {hi}")
        return x
    return v


def _s(n):
    return lambda x: (str(x).strip()[:n] or None) if x not in (None, "") else None


def _choice(*opts):
    def v(x):
        if x in (None, ""):
            return None
        if x not in opts:
            raise ValueError("выберите из списка")
        return x
    return v


FIELD_SPEC = {
    "type": (_choice(*TYPE_LABELS.keys()), "тип"), "deal": (_choice("sale", "rent"), "сделка"),
    "rooms": (_f(0, 9, int), "комнаты"), "room_kind": (_choice("studio", "classic", "euro", "mini"), "планировка"),
    "area": (_f(5, 20000), "площадь"), "land": (_f(0.1, 100000), "участок"),
    "floor": (_f(1, 99, int), "этаж"), "floors": (_f(1, 99, int), "этажность"),
    "street": (_s(120), "улица"), "house": (_s(20), "дом"), "settlement": (_s(80), "населённый пункт"),
    "repair": (_choice("yes", "no", "none"), "ремонт"),
}


def set_fields(conn: sqlite3.Connection, listing_id: int, fields: dict, user_id: int | None = None) -> dict:
    """Админ поправил характеристики объекта. Сохраняем, пишем в журнал, запоминаем: повторы этого объявления
    не перетирают (listings.admin_fields), а тот же текст в других сообщениях сразу приходит верным (frag_fields)."""
    r = conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
    if r is None:
        return {"error": "не найдено"}
    ch = {}
    for k, raw in (fields or {}).items():
        if k not in FIELD_SPEC:
            continue
        try:
            val = FIELD_SPEC[k][0](raw)
        except ValueError as e:
            return {"error": f"{FIELD_SPEC[k][1].capitalize()}: {e}"}
        cur = r["repair"] if k == "repair" else r[k]
        if k == "repair":
            val = None if val in (None, "none") else val
        if val != cur or (k == "repair" and r["repair_doubt"]):   # ответ в очереди «Ремонт» — даже если совпал с догадкой
            ch[k] = val
    if not ch:
        return {"ok": True, "changed": {}}
    d = dict(r) | ch
    sets = {k: v for k, v in ch.items() if k != "repair"}
    sets["title"] = make_title(d)
    sets["price_m2"] = _price_m2(d["price"], d["area"])
    sets["rooms_mask"] = rooms_mask(d.get("room_kind"), d.get("rooms"))
    adm = json.loads(r["admin_fields"] or "{}")
    adm.update({k: ("" if (k == "repair" and v is None) else v) for k, v in ch.items()})
    sets["admin_fields"] = json.dumps(adm, ensure_ascii=False)
    sets["admin_fixed"] = 1
    sets["parse_dispute"] = None   # 16.11: спор правил и нейросети решён админом
    if "street" in ch or "house" in ch:
        sets["geo_status"] = r["geo_status"] if r["geo_status"] in ("manual", "feed") else "pending"   # новый адрес — искать точку заново
    conn.execute(f"UPDATE listings SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), listing_id))
    now = int(time.time())
    for k, v in ch.items():
        conn.execute("INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new, src) VALUES (?,?,?,?,?,?, 'админ')",
                     (listing_id, user_id or 0, now, k, json.dumps(r["repair"] if k == "repair" else r[k], ensure_ascii=False),
                      json.dumps(v, ensure_ascii=False)))
    st = make_search_text(d)
    conn.execute("UPDATE listings SET search_text = ? WHERE id = ?", (st, listing_id))
    _reindex(conn, listing_id, st)
    learn_listing_fix(conn, listing_id, "frag_fields", {k: v for k, v in adm.items() if k != "repair"},
                      "характеристики: " + ", ".join(FIELD_SPEC[k][1] for k in ch))
    if "repair" in ch:   # 24.10: ответ по ремонту — тот же текст в других сообщениях сразу с этим ответом
        learn_listing_fix(conn, listing_id, "frag_repair", {"repair": ch["repair"] or ""},
                          f"{r['title']}: ремонт — {dict(yes='с ремонтом', no='без ремонта').get(ch['repair'] or '', 'не указано')}")
    conn.commit()
    return {"ok": True, "changed": ch}


def set_price(conn: sqlite3.Connection, listing_id: int, price: int, user_id: int | None = None) -> dict:
    """Админ исправил цену: сохранить, запомнить ошибочную (её больше не принимаем) и выучить для этого текста."""
    from .p0fix import price_review_key

    r = conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
    if r is None:
        return {"error": "не найдено"}
    old = r["price"]
    dispute_data = r["parse_dispute"]
    if dispute_data:
        try:
            disputes = json.loads(dispute_data)
            if isinstance(disputes, dict) and "price" in disputes:
                del disputes["price"]
                dispute_data = json.dumps(disputes) if disputes else None
        except ValueError:
            pass   # старая запись о споре не должна блокировать исправление цены
    # 24.10: правка админа снимает «Цена уточняется» (price_doubt) — раньше плашка висела и после правки
    conn.execute("""UPDATE listings SET price = ?, price_m2 = ?, price_fixed = 1, price_doubt = NULL, parse_dispute = ?,
                    price_gap_reviewed = ?,
                    price_wrong = CASE WHEN ? != ? THEN ? ELSE price_wrong END WHERE id = ?""",
                 (price, _price_m2(price, r["area"]), dispute_data,
                  price_review_key(price, r["description"], r["deal"]),
                  old or 0, price, old, listing_id))
    if user_id:
        conn.execute("INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new) VALUES (?,?,?,?,?,?)",
                     (listing_id, user_id, int(time.time()), "price", json.dumps(old), json.dumps(price)))
    from .pricefix import learn_notation

    learned_notation = r["source"] == "chat" and learn_notation(conn, r["fragment"] or r["description"] or "", r["deal"], price)
    n = learn_listing_fix(conn, listing_id, "frag_price", {"price": price, "wrong": old},
                          f"{r['title']}: цена {old or '—'} → {price}")
    return {"ok": True, "price": price, "price_doubt": False, "learned": n, "learned_notation": learned_notation}


def ban_listing(conn: sqlite3.Connection, listing_id: int, *, commit: bool = True) -> dict:
    """Админ удалил объект навсегда: скрыть и запомнить его тексты — повторы и тот же объект больше не появятся."""
    r = conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
    if r is None:
        return {"error": "не найдено"}
    now = int(time.time())
    keys = [("frag", h[0]) for h in conn.execute(
        "SELECT DISTINCT fragment_hash FROM listing_events WHERE listing_id = ? AND fragment_hash IS NOT NULL", (listing_id,))]
    keys += [("hash", h[0]) for h in conn.execute(
        """SELECT DISTINCT m.text_hash FROM listing_events e JOIN messages m ON m.id = e.message_id
           WHERE e.listing_id = ? AND (SELECT COUNT(DISTINCT e2.listing_id) FROM listing_events e2
                                       WHERE e2.message_id = m.id) = 1""", (listing_id,))]   # портянки не баним целиком
    if r["ext_id"]:
        keys.append(("feed", r["ext_id"]))
    conn.executemany("INSERT OR IGNORE INTO banned (kind, key, listing_id, title, ts) VALUES (?,?,?,?,?)",
                     [(k, v, listing_id, r["title"], now) for k, v in keys])
    conn.execute("UPDATE listings SET is_active = 0, hidden_reason = 'admin' WHERE id = ?", (listing_id,))
    if commit:
        conn.commit()
    return {"ok": True, "keys": len(keys)}


def banned_phones(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT key FROM banned WHERE kind = 'phone'")}


def _listing_phone_column(phone: str, table: str = "listings") -> str:
    if phone and phonegroups.primary_contact((phone,)) == phone:
        return f"listing_contact_phones({table}.phones,{table}.phone_roles)"
    return f"{table}.phones"


def ban_phone(conn: sqlite3.Connection, phone: str, block: bool = True) -> dict:
    """Админ: всё от этого номера — скрыть объекты и запросы, удалить сообщения; block=True — и новые не принимать
    никогда. block=False — удалить только уже собранные объекты (повторы их не вернут), новые объявления принимаются."""
    phone = rules.normalize_phone(phone or "")
    if not phone:
        return {"error": "Номер не распознан."}
    if phone == rules.normalize_phone(config.FEED_PHONE or ""):
        return {"error": "Это номер партнёра (объекты СТРЕЛ из фида) — его нельзя удалить целиком."}
    now = int(time.time())
    from . import db
    db.flush(conn)   # 01.11 («database is locked» при удалении): закончить чужую незаписанную запись этого соединения
    listing_phones = _listing_phone_column(phone)
    if not block:
        listings = conn.execute(f"""UPDATE listings SET is_active = 0, hidden_reason = 'admin'
                                   WHERE EXISTS (SELECT 1 FROM json_each({listing_phones}) j WHERE j.value = ?)
                                     AND source NOT IN ('own', 'feed')""", (phone,)).rowcount
        # 01.11: запомнить, что номер «чистили», — для списка «Удалённые номера» и «Вернуть» (новые объявления принимаются)
        conn.execute("INSERT OR REPLACE INTO banned (kind, key, title, ts) VALUES ('phone_wipe', ?, ?, ?)", (phone, phone, now))
        conn.commit()
        return {"ok": True, "phone": phone, "listings": listings, "requests": 0, "messages": 0, "blocked": False}
    # 01.11: сообщения от номера ищем ДО записи — это перебор всех сообщений (десятки тысяч), и раньше он шёл внутри записи:
    # база была занята, worker и сайт получали «database is locked», а то и само удаление
    gone = _phone_messages(conn, phone)
    conn.execute("DELETE FROM banned WHERE kind = 'phone_wipe' AND key = ?", (phone,))
    conn.execute("INSERT OR IGNORE INTO banned (kind, key, title, ts) VALUES ('phone', ?, ?, ?)", (phone, phone, now))
    listings = conn.execute(f"""UPDATE listings SET is_active = 0, hidden_reason = 'phone'
                               WHERE EXISTS (SELECT 1 FROM json_each({listing_phones}) j WHERE j.value = ?)
                                 AND COALESCE(hidden_reason, '') != 'admin'""", (phone,)).rowcount
    requests = conn.execute("""UPDATE buyer_requests SET is_active = 0
                               WHERE EXISTS (SELECT 1 FROM json_each(buyer_requests.phones) j WHERE j.value = ?)""",
                            (phone,)).rowcount
    # 01.11 (Артём: «вернуть его сообщения»): сообщения не стираем, а откладываем (kind 'banned') — их можно вернуть;
    # старые всё равно удалит обычная уборка через KEEP_DAYS
    for i in range(0, len(gone), 500):
        part = gone[i:i + 500]
        conn.execute(f"UPDATE messages SET status = 'skipped', kind = 'banned' WHERE id IN ({','.join('?' * len(part))})", part)
        conn.commit()
    return {"ok": True, "phone": phone, "listings": listings, "requests": requests, "messages": len(gone), "blocked": True}


def _phone_messages(conn: sqlite3.Connection, phone: str, where: str = "", args: tuple = ()) -> list[int]:
    """Сообщения от номера: прислал с него или номер в тексте. Только чтение (перебор — до любой записи)."""
    phones = set(phonegroups.contact_numbers(phone))
    suffixes = [p[-10:] for p in phones]
    out = []
    for m in conn.execute(f"SELECT id, text, sender FROM messages {where}", args):
        snd = rules.contact_phone(m["sender"])
        text = m["text"] or ""
        digits = "".join(ch for ch in text if ch.isdigit()) if snd not in phones else ""
        if snd in phones or (any(suffix in digits for suffix in suffixes) and phones.intersection(rules.extract_phones(text))):
            out.append(m["id"])
    return out


def _wiped(t: str = "listings") -> str:
    """Объекты номера, убранные «Удалить объекты» (hidden_reason 'admin'), — без удалённых по одному (у них строка в banned)."""
    return f"""{t}.hidden_reason = 'admin' AND {t}.source NOT IN ('own', 'feed')
              AND NOT EXISTS (SELECT 1 FROM banned b WHERE b.listing_id = {t}.id)"""


def deleted_phones(conn: sqlite3.Connection, now: int | None = None) -> list[dict]:
    """01.11: «Удалённые номера» для админки — кто удалён, как, сколько объектов и сколько ещё актуальных."""
    now = int(now or time.time())
    edge = now - config.STALE_DAYS * 86400
    out = []
    for b in conn.execute("""SELECT kind, key, ts FROM banned WHERE kind IN ('phone', 'phone_wipe')
                             ORDER BY ts DESC""").fetchall():
        reason = "l.hidden_reason = 'phone'" if b["kind"] == "phone" else _wiped("l")
        listing_phones = _listing_phone_column(b["key"], "l")
        r = conn.execute(f"""SELECT COUNT(*), SUM(MAX(l.last_seen, COALESCE(l.added_at, 0)) >= ?) FROM listings l, json_each({listing_phones}) j
                             WHERE j.value = ? AND {reason}""", (edge, b["key"])).fetchone()
        msgs = _phone_messages(conn, b["key"], "WHERE kind = 'banned'") if b["kind"] == "phone" else []
        fresh = _phone_messages(conn, b["key"], "WHERE kind = 'banned' AND ts >= ?", (edge,)) if msgs else []
        out.append({"phone": b["key"], "ts": b["ts"], "blocked": b["kind"] == "phone",
                    "listings": r[0] or 0, "fresh": r[1] or 0, "messages": len(msgs), "messages_fresh": len(fresh)})
    return out


def unban_phone(conn: sqlite3.Connection, phone: str, now: int | None = None) -> dict:
    """Вернуть номер. 01.11: объекты, которые ещё в сроке (не старше STALE_DAYS), — на сайт, остальные — в архив (дальше
    обычная жизнь объекта); отложенные сообщения не старше STALE_DAYS — снова в очередь разбора (повтор обновит объект),
    старше — остаются отложенными. Новые объявления от номера снова принимаются."""
    from . import db
    phone = rules.normalize_phone(phone or "") or phone
    now = int(now or time.time())
    edge = now - config.STALE_DAYS * 86400
    db.flush(conn)
    msgs = _phone_messages(conn, phone, "WHERE kind = 'banned' AND ts >= ?", (edge,))   # чтение — до записи
    kinds = {r[0] for r in conn.execute("SELECT kind FROM banned WHERE kind IN ('phone', 'phone_wipe') AND key = ?", (phone,))}
    conn.execute("DELETE FROM banned WHERE kind IN ('phone', 'phone_wipe') AND key = ?", (phone,))
    who = "(hidden_reason = 'phone' OR (" + _wiped() + "))"
    listing_phones = _listing_phone_column(phone)
    active = conn.execute(f"""UPDATE listings SET is_active = 1, hidden_reason = NULL
                              WHERE {who} AND MAX(last_seen, COALESCE(added_at, 0)) >= ?
                                AND EXISTS (SELECT 1 FROM json_each({listing_phones}) j WHERE j.value = ?)""",
                          (edge, phone)).rowcount
    archive = conn.execute(f"""UPDATE listings SET is_active = 0, hidden_reason = NULL
                               WHERE {who} AND EXISTS (SELECT 1 FROM json_each({listing_phones}) j WHERE j.value = ?)""",
                           (phone,)).rowcount
    requests = conn.execute("""UPDATE buyer_requests SET is_active = 1
                               WHERE last_seen >= ? AND EXISTS (SELECT 1 FROM json_each(buyer_requests.phones) j WHERE j.value = ?)""",
                            (now - 10 * 86400, phone)).rowcount if "phone" in kinds else 0
    for i in range(0, len(msgs), 500):
        part = msgs[i:i + 500]
        conn.execute(f"UPDATE messages SET status = 'new', kind = NULL WHERE id IN ({','.join('?' * len(part))})", part)
    conn.commit()
    return {"ok": True, "phone": phone, "active": active, "archive": archive, "requests": requests, "messages": len(msgs)}


def remove_photo(conn: sqlite3.Connection, listing_id: int, url: str) -> dict:
    """Админ убрал фото у объекта (чужое, с номером…). Запоминаем адрес в banned (kind='photo', без listing_id —
    чтобы объект не попал в «Удалённые»): фид СТРЕЛ и фото из чатов это фото больше не вернут."""
    row = conn.execute("SELECT photos, title FROM listings WHERE id = ?", (listing_id,)).fetchone()
    if row is None:
        return {"error": "Объект не найден."}
    photos = json.loads(row["photos"] or "[]")
    if url not in photos:
        return {"error": "У объекта нет такого фото."}
    photos.remove(url)
    conn.execute("UPDATE listings SET photos = ? WHERE id = ?", (json.dumps(photos, ensure_ascii=False), listing_id))
    conn.execute("INSERT OR REPLACE INTO banned (kind, key, listing_id, title, ts) VALUES ('photo', ?, NULL, ?, ?)",
                 (url, f"фото объекта #{listing_id}", int(time.time())))
    conn.commit()
    return {"ok": True, "photos": photos}


def banned_photos(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT key FROM banned WHERE kind = 'photo'")}


def unban_listing(conn: sqlite3.Connection, listing_id: int, *, commit: bool = True) -> None:
    conn.execute("DELETE FROM banned WHERE listing_id = ?", (listing_id,))
    conn.execute("UPDATE listings SET is_active = 1, hidden_reason = NULL, last_seen = MAX(last_seen, ?) WHERE id = ?",
                 (int(time.time()), listing_id))
    if commit:
        conn.commit()


def fix_rent_rule(conn: sqlite3.Connection) -> dict:
    """Один раз после нового правила аренды: «аренда» без коммунальных платежей — дорогие в продажу, дешёвые скрыть."""
    to_sale = hidden = 0
    for r in conn.execute("""SELECT id, price, fragment, description FROM listings
                             WHERE deal = 'rent' AND deal_fixed = 0 AND source = 'chat'""").fetchall():
        if rules.has_communal(r["fragment"] or r["description"] or ""):
            continue
        if r["price"] and r["price"] >= 1_000_000:
            row = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (r["id"],)).fetchone())
            row["deal"] = "sale"
            row["title"] = make_title(row)
            conn.execute("UPDATE listings SET deal = 'sale', title = ? WHERE id = ?", (row["title"], r["id"]))
            to_sale += 1
        else:
            conn.execute("UPDATE listings SET is_active = 0, hidden_reason = 'rent_rule' WHERE id = ? AND is_active = 1", (r["id"],))
            hidden += 1
    conn.commit()
    return {"to_sale": to_sale, "hidden": hidden}


def fix_rent_leak(conn: sqlite3.Connection) -> dict:
    """18.10 (Артём: «в аренду постоянно попадают продажи — «11699т.р» это цена продажи»): в портянке «сдам … +КУ» у
    одного объекта делал арендой все объекты сообщения. Один раз: аренда из чатов, у которой в СВОЁМ куске текста явная
    продажа («#продам», «в ДКП», ипотека, задаток, цена от 1,5 млн) и нет «сдам/аренда», — обратно в продажу (с журналом)."""
    from . import db
    moved, ex = 0, []
    for r in conn.execute("""SELECT * FROM listings WHERE deal = 'rent' AND deal_fixed = 0 AND COALESCE(admin_fixed, 0) = 0
                             AND source = 'chat'""").fetchall():
        frag = r["fragment"] or r["description"] or ""
        if not frag or rules.has_rent_words(frag) or not rules.sale_markers(frag, r["type"]):
            continue
        row = dict(r)
        row["deal"] = "sale"
        price = r["price"]
        p = rules.extract_price(frag)
        if p and p >= 300_000:
            price = row["price"] = p
        row["title"] = make_title(row)
        conn.execute("UPDATE listings SET deal = 'sale', price = ?, title = ? WHERE id = ?", (price, row["title"], r["id"]))
        conn.execute("""INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new, src)
                        VALUES (?, 0, ?, 'deal', 'rent', 'sale', 'проверка аренды')""", (r["id"], int(time.time())))
        moved += 1
        if len(ex) < 30:
            ex.append({"id": r["id"], "title": row["title"]})
    conn.commit()
    rep = {"moved": moved, "examples": ex, "ts": int(time.time())}
    db.set_state(conn, "rent_leak_report", json.dumps(rep, ensure_ascii=False))
    return rep


def fix_rent_v2(conn: sqlite3.Connection) -> dict:
    """18.10, один раз (state rent_v2): новое правило аренды («сдам / сдаю / аренда» — аренда без условий). Продажи из чатов,
    у которых в своём тексте «сдам/аренда», — в аренду, цена — помесячная из текста (или «18 млн» → 18 тыс.);
    скрытые прежним правилом (rent_rule) — обратно на сайт арендой. Правленное админом не трогаем. Журнал «аренда v2»."""
    from . import db
    moved, restored, ex = 0, 0, []
    now = int(time.time())
    for r in conn.execute("""SELECT * FROM listings WHERE source = 'chat' AND deal_fixed = 0 AND COALESCE(admin_fixed, 0) = 0
                             AND (deal = 'sale' OR hidden_reason = 'rent_rule')""").fetchall():
        frag = r["fragment"] or r["description"] or ""
        if not frag or rules.detect_deal(frag) != "rent" or rules.sale_markers(frag, r["type"]):
            continue
        row = dict(r)
        price = rules.extract_price(frag, "rent")
        if not price and r["price"]:
            p = r["price"] / 1000 if r["price"] >= 1_000_000 else r["price"]
            price = int(p) if 3_000 <= p <= 3_000_000 else None
        row.update(deal="rent", price=price)
        row["title"] = make_title(row)
        back = r["hidden_reason"] == "rent_rule"
        conn.execute("""UPDATE listings SET deal = 'rent', price = ?, price_m2 = NULL, title = ?,
                        is_active = CASE WHEN hidden_reason = 'rent_rule' THEN 1 ELSE is_active END,
                        hidden_reason = CASE WHEN hidden_reason = 'rent_rule' THEN NULL ELSE hidden_reason END WHERE id = ?""",
                     (price, row["title"], r["id"]))
        conn.execute("""INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new, src)
                        VALUES (?, 0, ?, 'deal', ?, 'rent', 'аренда v2')""", (r["id"], now, r["deal"]))
        moved += 1
        restored += back
        if len(ex) < 30:
            ex.append({"id": r["id"], "title": row["title"], "was": r["price"]})
    conn.commit()
    rep = {"moved": moved, "restored": restored, "examples": ex, "ts": now}
    db.set_state(conn, "rent_v2_report", json.dumps(rep, ensure_ascii=False))
    return rep


def archive_stale(conn: sqlite3.Connection, now: int | None = None) -> int:
    now = int(now or time.time())
    # Объекты фида СТРЕЛ не устаревают сами — их снимает сам фид
    # срок — от последнего сообщения в чатах, но не раньше, чем от появления на 1+1 (история Wappi, старые посты)
    cur = conn.execute("""UPDATE listings SET is_active = 0 WHERE is_active = 1 AND source = 'chat'
                          AND MAX(last_seen, COALESCE(added_at, 0)) < ?""", (now - config.STALE_DAYS * 86400,))
    conn.commit()
    return cur.rowcount


def cleanup_old(conn: sqlite3.Connection, now: int | None = None) -> dict:
    """Раз в сутки: объекты, пролежавшие в архиве ARCHIVE_DAYS (сняли/устарели и не появились снова), — удалить;
    сообщения старше KEEP_DAYS — тоже."""
    from . import listing_video

    now = int(now or time.time())
    edge = now - config.KEEP_DAYS * 86400
    arch = now - config.ARCHIVE_DAYS * 86400
    # удалённые админом и «всё от номера» не стираем: по ним узнаём тот же объект в новых сообщениях
    # удаляем ТОЛЬКО то, что пролежало в архиве ARCHIVE_DAYS с момента снятия (и не моложе срока жизни целиком)
    life = now - (config.STALE_DAYS + config.ARCHIVE_DAYS) * 86400
    ids = [r[0] for r in conn.execute("""SELECT id FROM listings WHERE is_active = 0
                                         AND COALESCE(removed_at, last_seen + ?) < ?
                                         AND MAX(last_seen, COALESCE(added_at, 0)) < ?
                                         AND NOT (hidden_reason IS 'dup_repeat' AND EXISTS (
                                             SELECT 1 FROM listings main WHERE main.id=listings.merged_into
                                             AND (main.is_active=1 OR main.hidden_reason IS 'dup_repeat')))
                                         AND COALESCE(hidden_reason, '') NOT IN ('admin', 'phone')""",
                                      (config.STALE_DAYS * 86400, arch, life))]
    for i in ids:
        conn.execute("DELETE FROM listings_fts WHERE rowid = ?", (i,))
        conn.execute("DELETE FROM listing_events WHERE listing_id = ?", (i,))
        conn.execute("DELETE FROM listings WHERE id = ?", (i,))
        shutil.rmtree(Path(config.PHOTOS_DIR) / str(i), ignore_errors=True)  # фото, загруженные агентом
    cur = conn.execute("DELETE FROM messages WHERE ts < ? AND status != 'new'", (edge,))
    if ids:   # счётчик для отчёта «Жизнь объектов» (админка → Обзор)
        from . import db
        db.set_state(conn, "deleted_listings", str(int(db.get_state(conn, "deleted_listings") or 0) + len(ids)))
    conn.commit()
    for i in ids:
        shutil.rmtree(listing_video.root() / str(i), ignore_errors=True)
    return {"listings": len(ids), "messages": cur.rowcount}


def life_fix(conn: sqlite3.Connection, now: int | None = None) -> dict | None:
    """17.10 (Артём: «сервис живёт ~15 дней — удаляться ничего не должно»). Один раз (state life_v1):
    1) объектам без дня появления на 1+1 (added_at) ставим «сегодня» — дальше 15 дней на сайте им гарантированы;
    2) снятые как «устаревшие» за последние ARCHIVE_DAYS (не проданные, не скрытые админом, чатом, задатком и т. п.) —
       возвращаем на сайт: их снимали по дате старого сообщения из истории чатов, а не по жизни на 1+1."""
    from . import db
    if db.get_state(conn, "life_v1"):
        return None
    now = int(now or time.time())
    back = conn.execute("""UPDATE listings SET is_active = 1, added_at = ? WHERE is_active = 0 AND source = 'chat'
                           AND removed_reason = 'stale' AND hidden_reason IS NULL AND sold_at IS NULL
                           AND removed_at >= ?""", (now, now - config.ARCHIVE_DAYS * 86400)).rowcount
    stamped = conn.execute("UPDATE listings SET added_at = ? WHERE added_at IS NULL", (now,)).rowcount
    rep = {"restored": back, "stamped": stamped, "ts": now}
    db.set_state(conn, "life_v1", json.dumps(rep))
    conn.commit()
    log.info("Жизнь объектов: вернули на сайт %s, отметили день появления %s", back, stamped)
    return rep


RULES_FIX_V = "1"


def rules_fix(conn: sqlite3.Connection) -> dict | None:
    """18.10 (аудит Артёма по скриншотам): один раз (state rules_fix) поправить уже сохранённые объекты по новым правилам —
    «35,6/11/16» (площадь/этаж/этажность), «1/3 часть дома» — не этаж, «Е-2 КВ» — евро-2, «Обр Сбербанка 1,7 млн» — не цена
    («Всего 6,1 млн» — цена), лишний перенос строки в номере дома. Правленое админом/агентом не трогаем; каждая правка —
    в журнал (listing_edits, src «проверка разбора», можно откатить)."""
    import re
    from . import db
    if db.get_state(conn, "rules_fix") == RULES_FIX_V:
        return None
    now, n = int(time.time()), {}
    rows = conn.execute("""SELECT * FROM listings WHERE source = 'chat' AND COALESCE(admin_fixed, 0) = 0
                           AND COALESCE(owner_user_id, 0) = 0 AND fragment IS NOT NULL""").fetchall()
    for r in rows:
        frag, ch = rules.normalize_digits(r["fragment"]), {}
        af = rules.area_floor(frag)
        if af and (r["area"] is None or r["floor"] is None or (r["floor"], r["floors"]) != (af[1], af[2])):
            ch.update(area=af[0], floor=af[1], floors=af[2])
        if r["house"] and r["house"] != r["house"].strip():
            ch["house"] = r["house"].strip()
        if r["floor"] and r["floors"] and re.search(rf"(?<!\d){r['floor']}\s*/\s*{r['floors']}\s*(?:част|дол)", frag, re.I):
            ch.update(floor=None, floors=None)
        if r["room_kind"] == "classic" and re.search(r"(?<![а-яё])е\s*-\s*[1-6]\s*(?:кв|к\b|ккв)", frag.lower()):
            ch["room_kind"] = "euro"
        cols = r.keys()
        price_locked = ("price_fixed" in cols and r["price_fixed"])
        if not price_locked and re.search(r"(?i)\bобр\b|\bвсего\b|\bитого\b", frag):
            p = rules.extract_price(frag, r["deal"] or "sale")
            if p and r["price"] and p != r["price"]:
                ch["price"] = p
        if not ch:
            continue
        d = dict(r) | ch
        ch["title"] = make_title(d)
        sets = dict(ch)
        if "price" in ch or "area" in ch:
            sets["price_m2"] = _price_m2(d["price"], d["area"])
        if "room_kind" in ch:
            sets["rooms_mask"] = rooms_mask(d["room_kind"], d["rooms"])
        conn.execute(f"UPDATE listings SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), r["id"]))
        for k in ch:
            if k == "title":
                continue
            conn.execute("INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new, src) VALUES (?,0,?,?,?,?, 'проверка разбора')",
                         (r["id"], now, k, json.dumps(r[k], ensure_ascii=False), json.dumps(ch[k], ensure_ascii=False)))
            n[k] = n.get(k, 0) + 1
        st = make_search_text(d)
        conn.execute("UPDATE listings SET search_text = ? WHERE id = ?", (st, r["id"]))
        _reindex(conn, r["id"], st)
    db.set_state(conn, "rules_fix", RULES_FIX_V)
    db.set_state(conn, "rules_fix_report", json.dumps(n, ensure_ascii=False))
    conn.commit()
    return n
