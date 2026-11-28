"""24.10 (Артём: «сомневается — в спорные, разберу сам и обучу»): очередь «Возможно, повтор» (app/dupreview.py)."""
import json
import time

from app import accounts, config, db, dedupe, dupreview, ingest, offers, search

A = "Продаётся 2-к квартира 58 м², 7/16 эт., ЖК Мозаика. Евроремонт, кухня-гостиная, вид на парк. 7,5 млн. 89181112233"
B = "Срочно! Двушка в ЖК Мозаика, 7 этаж из 16, 58 кв.м. Хозяин снизил цену. Документы готовы. 7,3 млн. 89181112233"
NO_FLOOR = "Двухкомнатная в ЖК Мозаика, хороший ремонт, мебель остаётся, рядом школа. 7,4 млн. 89181112233"


def _send(conn, text, chat="c1", sender=None):
    m = ingest.add_message(conn, source="wa", text=text, chat_id=chat, msg_id=f"{chat}-{time.time_ns()}",
                           ts=int(time.time()), sender=sender)
    return ingest.process_message(conn, m, use_llm=False)


def _lid(r):
    return r["results"][0]["listing_id"]


def _active(conn):
    return [r[0] for r in conn.execute("SELECT id FROM listings WHERE is_active = 1 ORDER BY id")]


def test_same_agent_place_rooms_floor_with_other_text_requires_review():
    conn = db.connect(":memory:")
    a = _lid(_send(conn, A))
    b = _lid(_send(conn, B, "c2"))
    assert a != b and _active(conn) == [a, b]
    assert dupreview.run(conn)["queued"] == 1
    assert dupreview.pairs(conn)["pairs"][0]["kind"] == "agent"


def test_floor_missing_goes_to_queue_not_merged():
    conn = db.connect(":memory:")
    a = _lid(_send(conn, A))
    c = _lid(_send(conn, NO_FLOOR, "c2"))
    assert a != c
    res = dupreview.run(conn)
    assert res["queued"] == 1 and not res["auto"]
    assert len(_active(conn)) == 2          # сам не склеивает — решает админ
    p = dupreview.pairs(conn)["pairs"][0]
    assert p["kind"] == "nodetail" and {p["a"]["id"], p["b"]["id"]} == {a, c}


def test_repeat_merges_into_selected_listing_and_can_be_reopened(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PHOTOS_DIR", str(tmp_path))
    conn = db.connect(":memory:")
    a = _lid(_send(conn, A))
    c = _lid(_send(conn, NO_FLOOR, "c2"))
    name = "0123456789abcdef.jpg"
    (tmp_path / str(c)).mkdir()
    (tmp_path / str(c) / name).write_bytes(b"photo")
    photo = f"/photos/{c}/{name}"
    conn.execute("UPDATE listings SET photos=? WHERE id=?", (json.dumps([photo, photo]), c))
    uid = accounts.upsert_email_user(conn, "x@y.ru")["id"]
    conn.execute("INSERT INTO favorites (user_id, listing_id, created) VALUES (?, ?, ?)", (uid, c, int(time.time())))
    dupreview.run(conn)
    pid = dupreview.pairs(conn)["pairs"][0]["id"]
    assert not dupreview.decide(conn, pid, "repeat", keep_id=999)["ok"]
    before = conn.execute("SELECT price, description, phones, first_seen FROM listings WHERE id=?", (a,)).fetchone()
    assert dupreview.decide(conn, pid, "repeat", keep_id=a) == {
        "ok": True, "status": "repeat", "keep_id": a, "photos_added": 1,
    }
    assert _active(conn) == [a]
    assert conn.execute("SELECT merged_into, hidden_reason FROM listings WHERE id = ?", (c,)).fetchone()[:] == (a, offers.MERGED_REPEAT)
    assert conn.execute("SELECT listing_id FROM favorites WHERE user_id = ?", (uid,)).fetchone()[0] == a
    assert conn.execute("SELECT price, description, phones, first_seen FROM listings WHERE id=?", (a,)).fetchone()[:] == before[:]
    assert search.listing_detail(conn, a, False)["photos"] == [f"/photos/{a}/{name}"]
    assert (tmp_path / str(a) / name).read_bytes() == b"photo"
    alias = conn.execute("SELECT * FROM listings WHERE id=?", (c,)).fetchone()
    assert offers.merged_listing(conn, alias)["id"] == a
    dupreview.scan(conn, full=True)
    assert dupreview.open_count(conn) == 0
    _send(conn, NO_FLOOR, "c3")
    assert _active(conn) == [a]
    assert dupreview.decide(conn, pid, "reopen")["status"] == "open"
    assert _active(conn) == [a, c]
    assert search.listing_detail(conn, a, False)["photos"] == []
    assert search.listing_detail(conn, c, False)["photos"] == [photo, photo]


def test_manual_repeat_uses_latest_published_current_version_without_ai(conn):
    fresh = _lid(_send(conn, A))
    older = _lid(_send(conn, NO_FLOOR, "c2"))
    for lid, first, publication, last in ((fresh, 10, 30, 30), (older, 20, 20, 90)):
        conn.execute("UPDATE listings SET first_seen=?,last_seen=? WHERE id=?", (first, last, lid))
        conn.execute("UPDATE listing_events SET ts=? WHERE listing_id=?", (publication, lid))
    other_version = NO_FLOOR.replace("7,4 млн", "7,3 млн")
    conn.execute("INSERT INTO listing_events(listing_id,ts,price,fragment_hash) VALUES (?,90,7300000,?)",
                 (older, dedupe.fragment_hash(other_version)))
    dupreview.run(conn)

    pair = dupreview.pairs(conn)["pairs"][0]
    assert pair["ai"] is None and pair["latest_listing_id"] == fresh
    assert {card["id"]: card["version_ts"] for card in (pair["a"], pair["b"])} == {fresh: 30, older: 20}
    assert dupreview.decide(conn, pair["id"], "repeat", user_id=1)["keep_id"] == fresh
    assert _active(conn) == [fresh]
    assert conn.execute("SELECT price FROM listings WHERE id=?", (fresh,)).fetchone()[0] == 7500000


def test_repeat_keeps_confirmed_offer_from_another_agent():
    conn = db.connect(":memory:")
    a = _lid(_send(conn, A))
    b = _lid(_send(conn, NO_FLOOR, "c2"))
    c = _lid(_send(conn, B.replace("89181112233", "89184445566"), "c3"))
    conn.execute("INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id) VALUES (?,?,'offer_review','market',0,1)", (b, c))
    pid = conn.execute("INSERT INTO dup_pairs(a,b,kind,status,created_at) VALUES (?,?,'agent','open',0)", (a, b)).lastrowid
    conn.execute("UPDATE listings SET photos=? WHERE id=?", (json.dumps(["https://example.test/photo.jpg"]), b))
    assert dupreview.decide(conn, pid, "repeat", keep_id=a)["ok"]
    assert set(offers.groups(conn)) == {a, c}
    assert search.listing_detail(conn, c, False)["photos"] == []


def test_admin_repeat_overrides_different_numbers_with_same_sender(conn):
    sender = "79180000011@c.us"
    a = _lid(_send(conn, A.replace(" 89181112233", ""), sender=sender))
    b = _lid(_send(conn, A.replace("89181112233", "89190000012"), "c2", sender=sender))
    assert a < b
    left, right = (dupreview._card(conn, lid) for lid in (a, b))
    assert left["sender_phones"] == right["sender_phones"] == ["+7 918 000-00-11"]
    assert left["text_phones"] == [] and right["text_phones"] == ["+7 919 000-00-12"]
    assert set(left["phones"]).isdisjoint(right["phones"])
    pid = conn.execute("INSERT INTO dup_pairs(a,b,kind,status,created_at) VALUES (?,?,'agent','open',0)", (a, b)).lastrowid
    assert dupreview.decide(conn, pid, "repeat", user_id=1, keep_id=b)["ok"]
    assert _active(conn) == [b]
    result = conn.execute("SELECT phones FROM listings WHERE id=?", (b,)).fetchone()
    assert json.loads(result["phones"]) == right["phones"]


def test_admin_diff_is_remembered():
    conn = db.connect(":memory:")
    _send(conn, A)
    _send(conn, NO_FLOOR, "c2")
    dupreview.run(conn)
    pid = dupreview.pairs(conn)["pairs"][0]["id"]
    assert dupreview.decide(conn, pid, "diff")["status"] == "diff"
    dupreview.scan(conn, full=True)
    assert dupreview.open_count(conn) == 0
    st = {s["kind"]: s for s in dupreview.stats(conn)}
    assert st["nodetail"]["diff"] == 1


def test_different_floor_or_other_agent_is_not_asked():
    conn = db.connect(":memory:")
    _send(conn, A)
    _send(conn, A.replace("7/16", "9/16").replace("вид на парк", "вид во двор"), "c2")   # другая квартира того же агента
    _send(conn, NO_FLOOR.replace("89181112233", "89184445566"), "c3")                  # другой агент — рынок
    dupreview.run(conn)
    assert dupreview.open_count(conn) == 0
    assert len(_active(conn)) == 3


def test_previously_trusted_kind_now_stays_in_review():
    conn = db.connect(":memory:")
    _send(conn, A)
    _send(conn, NO_FLOOR, "c2")
    db.set_state(conn, "dup_trust", '["nodetail"]')
    res = dupreview.run(conn)
    assert res["queued"] == 1 and len(_active(conn)) == 2


def test_classify_similar_text_needs_same_text_phones():
    base = {"id": 1, "type": "flat", "deal": "sale", "rooms": 2, "room_kind": None, "floor": None, "floors": None, "area": None,
            "land": None, "complex": "Мозаика", "street": None, "house": None, "district": None, "settlement": None,
            "price": 7_500_000, "phones": '["+79181112233"]'}
    t1 = ("Продаётся двухкомнатная квартира в ЖК Мозаика, евроремонт, кухня-гостиная, вид на парк, рядом школа и садик, "
          "парковка во дворе, документы готовы, один собственник 89181112233")
    t2 = t1.replace("рядом школа и садик", "рядом школа, садик и магазины")
    a = dict(base, fragment=t1)
    b = dict(base, id=2, phones='["+79187776655"]', fragment=t2)
    c = dupreview.classify(a, b)
    assert c and c[0] == "similar"
    d = dict(b, fragment=t2.replace("89181112233", "89187776655"))   # другой номер в тексте — другой агент
    assert dupreview.classify(a, d) is None


def test_pair_newer_on_right_and_text_phone_shown():
    conn = db.connect(":memory:")
    a = _lid(_send(conn, A))
    c = _lid(_send(conn, NO_FLOOR, "c2"))
    conn.execute("UPDATE listings SET last_seen = last_seen + 100 WHERE id = ?", (a,))   # первую карточку прислали снова, позже
    dupreview.run(conn)
    p = dupreview.pairs(conn)["pairs"][0]
    assert (p["a"]["id"], p["b"]["id"]) == (c, a)       # справа — та, что пришла позже
    assert p["b"]["text_phones"] == ["+7 918 111-22-33"]


def test_card_shows_sender_number_next_to_text_number():
    conn = db.connect(":memory:")
    m = ingest.add_message(conn, source="wa", text=NO_FLOOR, chat_id="c1", msg_id="s1", ts=int(time.time()),
                           sender="79184445566@c.us")
    lid = ingest.process_message(conn, m, use_llm=False)["results"][0]["listing_id"]
    c = dupreview._card(conn, lid)
    assert c["text_phones"] == ["+7 918 111-22-33"] and c["sender_phones"] == ["+7 918 444-55-66"]


def test_market_verdict_links_cards_diff_hides_them():
    """Повторная проверка может снять связь, сохраняя объявления."""
    conn = db.connect(":memory:")
    a = _lid(_send(conn, A))
    c = _lid(_send(conn, NO_FLOOR, "c2"))
    dupreview.run(conn)
    pid = dupreview.pairs(conn)["pairs"][0]["id"]
    assert not dupreview.decide(conn, pid, "market")["ok"]
    conn.execute("""UPDATE listings SET phones='["+79184445566"]' WHERE id=?""", (c,))
    assert dupreview.decide(conn, pid, "market")["status"] == "market"
    assert len(_active(conn)) == 2                       # не склеили
    assert set(offers.groups(conn)) == {a, c}
    st = {s["kind"]: s for s in dupreview.stats(conn)}
    assert st["nodetail"]["market"] == st["nodetail"]["decided"] == 1
    dupreview.decide(conn, pid, "reopen")
    dupreview.decide(conn, pid, "diff")
    assert offers.groups(conn) == {}
    assert dupreview.pairs(conn, "done")["counts"]["done"] == 1
