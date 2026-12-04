import io
import json
import time

import pytest

from app import config, dedupe, dupfix, dup_learning, dupreview, hooks, ingest, llm, offer_photos, offer_scan, offers, search


def listing(conn, phone, *, price=6800000, floor=16, house="59", media=("a", "b"), deal="sale"):
    now = int(time.time())
    row = conn.execute("""INSERT INTO listings(type, deal, rooms, room_kind, area, floor, floors, street, house,
        complex, price, title, first_seen, last_seen, phones) VALUES ('flat', ?, 2, 'classic', 54, ?, 24,
        'Домбайская', ?, 'Губернский', ?, '2-к квартира', ?, ?, ?)""",
        (deal, floor, house, price, now, now, json.dumps([phone])))
    lid = row.lastrowid
    conn.execute("UPDATE listings SET photos = ? WHERE id = ?",
                 (json.dumps([f"/photos/{lid}/{key * 16}.jpg" for key in media]), lid))
    return lid


def decide(conn, a, b, status):
    conn.execute("INSERT INTO dup_pairs(a,b,kind,status,created_at) VALUES (?,?,'test',?,0)", (a, b, status))


def _review_gallery(photos_dir, lid, seed):
    import numpy as np
    from PIL import Image

    rng = np.random.default_rng(seed)
    collage = Image.new("RGB", (262, 128), "white")
    for left in (0, 134):
        pixels = rng.integers(35, 225, (12, 12, 3), dtype=np.uint8)
        collage.paste(Image.fromarray(pixels).resize((128, 128), Image.Resampling.BICUBIC), (left, 0))
    folder = photos_dir / str(lid)
    folder.mkdir(exist_ok=True)
    name = f"{seed:016x}.jpg"
    collage.save(folder / name, quality=88)
    return f"/photos/{lid}/{name}"


@pytest.mark.parametrize("right_frame,right_floor,expected", [
    ("B2", 16, "market"), ("B99", 16, "history_skipped"), ("B2", 17, "history_skipped"),
])
def test_different_collages_reach_vision_and_require_image_evidence(conn, monkeypatch, tmp_path,
                                                                    right_frame, right_floor, expected):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(config, "DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setattr(config, "DEEPSEEK_URL", "https://api.deepseek.com/chat/completions")
    monkeypatch.setattr(config, "PHOTOS_DIR", str(tmp_path))
    a = listing(conn, "79000000001", media=())
    b = listing(conn, "79000000002", media=())
    left = _review_gallery(tmp_path, a, 41)
    right = _review_gallery(tmp_path, b, 75)
    conn.executemany("UPDATE listings SET photos=?,fragment=? WHERE id=?", (
        (json.dumps([left]), "Квартира 54 м². Этаж 16/24.", a),
        (json.dumps([right]), f"Квартира 54 м². Этаж {right_floor}/24.", b),
    ))
    assert offer_photos.shared_frames(offer_photos.frames([left]), offer_photos.frames([right])) == 0
    assert offer_scan.run(conn)["history_queued"] == 1
    assert conn.execute("SELECT kind,status FROM dup_pairs").fetchone()[:] == (offers.VISUAL_KIND, "history_pending")

    def answer(request, timeout):
        body = json.loads(request.data)
        parts = body["messages"][1]["content"]
        assert body["model"] == "deepseek-flash"
        assert json.loads(parts[0]["text"])["совпавших фото"] == 0
        assert any(part["type"] == "text" and part["text"].startswith("A2 · фото 1 · кадр коллажа") for part in parts)
        assert any(part["type"] == "text" and part["text"].startswith("B2 · фото 1 · кадр коллажа") for part in parts)
        images = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
        assert 4 <= len(images) <= 8 and all(url.startswith("data:image/jpeg;base64,") for url in images)
        model = {"object": "same", "agent": "different", "confidence": .81, "photo_matches": [
            {"a": "A2", "b": right_frame, "details": ["Окно справа от углового выступа", "Шов над дверью из трёх плиток"]},
        ]}
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(model)}}]}).encode())

    monkeypatch.setattr(llm.urllib.request, "urlopen", answer)
    outcome = dupreview.review_history(conn)
    assert outcome["checked"] == 1
    status, raw = conn.execute("SELECT status,ai FROM dup_pairs").fetchone()
    assert status == expected
    ai = json.loads(raw)
    assert ai["vision"]["status"] == "compared"
    assert bool(ai["vision"]["matches"]) == (right_frame == "B2")
    assert set(offers.groups(conn)) == ({a, b} if status == "market" else set())
    assert dupreview.pairs(conn, "offers")["counts"]["offers"] == 0


def test_open_text_only_review_is_rechecked_when_both_galleries_are_available(conn, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PHOTOS_DIR", str(tmp_path))
    a, b = (listing(conn, f"7900000000{i}", media=()) for i in (1, 2))
    pid = conn.execute("INSERT INTO dup_pairs(a,b,kind,created_at,learning_slot) VALUES (?,?,'offer_review',1,2)",
                       (a, b)).lastrowid
    conn.executemany("UPDATE listings SET photos=? WHERE id=?", (
        (json.dumps([_review_gallery(tmp_path, lid, i)]), lid) for i, lid in enumerate((a, b), 1)))
    cards = [dupreview._card(conn, lid) for lid in (a, b)]
    cached = {"verdict": "market", "confidence": .78, "signature": dupreview._ai_signature(cards), "applied": False}
    conn.execute("UPDATE dup_pairs SET ai=? WHERE id=?", (json.dumps(cached), pid))
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(config, "DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setattr(config, "DEEPSEEK_URL", "https://api.deepseek.com/chat/completions")
    calls = []

    def model(system, content, max_tokens):
        calls.append(content)
        assert any(part["type"] == "image_url" for part in content)
        return {"object": "unknown", "confidence": .60}

    monkeypatch.setattr(llm, "ask_json", model)
    assert dupreview.auto_review(conn, learned=True, cached_only=True) == {}
    assert dupreview.auto_review(conn, learned=True, fresh_only=True)["manual"] == 1
    assert dupreview.auto_review(conn, learned=True, fresh_only=True) == {}
    assert len(calls) == 1
    assert dupreview.pairs(conn, "offers")["pairs"][0]["id"] == pid


def test_groups_paginate_and_only_show_prices_that_match(conn):
    a = listing(conn, "79000000001")
    b = listing(conn, "79000000002", price=7100000)
    c = listing(conn, "79000000003", house="61", price=6750000, media=("d", "e"))
    qr = search.Query(price_max=6900000, size=1, sort="price_asc")
    result = search.search(conn, qr, int(time.time()), False, group_offers=True)
    assert result["total"] == result["pages"] == 2
    assert result["offer_total"] == 2
    assert result["items"][0]["id"] == c
    qr.page = 2
    item = search.search(conn, qr, int(time.time()), False, group_offers=True)["items"][0]
    group = item["offer_group"]
    assert item["id"] == a
    assert group["matching"] == 1 and group["min_price"] == 6800000 and not group["price_range"]
    assert [(r["id"], r["matches"]) for r in group["offers"]] == [(a, True), (b, False)]
    assert "7900000000" not in json.dumps(group)
    qr.price_max = None
    now = int(time.time())
    unfiltered = search.search(conn, qr, now, False, group_offers=True)
    assert unfiltered["total"] == unfiltered["pages"] == 2
    assert unfiltered["offer_total"] == search.catalog_counts(conn, now)["sale_offers"] == 3
    assert search.catalog_counts(conn, now)["new_offers_24h"] == 3
    assert search.search(conn, qr, int(time.time()), False)["total"] == 3


def test_shared_layout_alone_and_other_addresses_stay_separate(conn):
    a = listing(conn, "79000000001")
    listing(conn, "79000000002", media=("a", "c"))
    listing(conn, "79000000003", floor=17)
    listing(conn, "79000000004", house=None)
    listing(conn, "79000000005", deal="rent")
    listing(conn, "79000000001")
    assert a not in offers.groups(conn)


def test_existing_apartments_are_checked_by_full_address_and_unit(conn):
    first = listing(conn, "79000000001", house="55 корп. 8", media=())
    second = listing(conn, "79000000002", house="55к8", media=(), price=6900000)
    neighbor = listing(conn, "79000000003", house="55к9", media=())
    conn.execute("UPDATE listings SET description='Квартира № 102' WHERE id IN (?,?,?)", (first, second, neighbor))
    conn.execute("DELETE FROM offer_changes")  # карточки были в базе до запуска нового прохода

    assert offer_scan.run(conn)["linked"] == 1
    index = offers.groups(conn)
    assert {row["id"] for row in index[first]} == {first, second}
    assert neighbor not in index
    assert len(search.search(conn, search.Query(), int(time.time()), False, group_offers=True)["items"]) == 2
    assert dupreview.detach_offer(conn, second, 7)["ok"]
    conn.execute("UPDATE listings SET description=description || char(10) WHERE id=?", (second,))
    assert offer_scan.run(conn)["linked"] == 0
    assert second not in offers.groups(conn)


def test_reordered_collage_joins_a_group_after_the_photo_arrives(conn, monkeypatch, tmp_path):
    import numpy as np
    from PIL import Image

    monkeypatch.setattr(config, "PHOTOS_DIR", str(tmp_path))
    a = listing(conn, "79000000001", house="55к8", floor=7, media=(), price=3900000)
    b = listing(conn, "79000000002", house="55к8", floor=7, media=(), price=3950000)
    c = listing(conn, "79000000003", house="55", floor=None, media=(), price=3900000)
    conn.execute("UPDATE listings SET area=23 WHERE id IN (?,?)", (a, b))
    conn.execute("UPDATE listings SET area=22,floors=NULL WHERE id=?", (c,))
    conn.execute("INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id) VALUES (?,?,'offer_review','market',1,7)", (a, b))

    rng = np.random.default_rng(14)
    frames = [Image.fromarray(rng.integers(35, 220, (12, 12, 3), dtype=np.uint8)).resize((128, 128), Image.Resampling.BICUBIC)
              for _ in range(2)]

    def collage(lid, views):
        image = Image.new("RGB", (262, 128), "white")
        for i, view in enumerate(views):
            image.paste(view, (i * 134, 0))
        folder = tmp_path / str(lid)
        folder.mkdir()
        name = f"{lid:016x}.jpg"
        image.save(folder / name, quality=88 if lid == a else 74)
        conn.execute("UPDATE listings SET photos=? WHERE id=?", (json.dumps([f"/photos/{lid}/{name}"]), lid))

    collage(a, frames)
    assert offer_scan.run(conn)["linked"] == 0
    assert c not in offers.groups(conn)
    collage(c, frames[::-1])
    fields = "id,price,phones,description,photos,is_active"
    before = conn.execute(f"SELECT {fields} FROM listings ORDER BY id").fetchall()
    assert offer_scan.run(conn)["linked"] == 1
    assert set(offers.groups(conn)) == {a, b, c}
    result = search.search(conn, search.Query(), int(time.time()), False, group_offers=True)
    assert result["total"] == 1 and result["offer_total"] == 3
    assert {row["id"] for row in result["items"][0]["offer_group"]["offers"]} == {a, b, c}
    assert conn.execute(f"SELECT {fields} FROM listings ORDER BY id").fetchall() == before

    d = listing(conn, "79000000004", house="55к8", floor=17, media=(), price=3900000)
    conn.execute("UPDATE listings SET area=23 WHERE id=?", (d,))
    collage(d, frames)
    result = offer_scan.run(conn)
    assert result["linked"] == 0 and result["queued"] > 0
    assert d not in offers.groups(conn) and set(offers.groups(conn)) == {a, b, c}
    assert any(item["kind"] == offers.AMBIGUOUS_KIND for item in dupreview.pairs(conn, "offers")["pairs"])


def test_shared_floorplan_does_not_count_as_two_interior_frames(monkeypatch, tmp_path):
    from PIL import Image, ImageDraw
    from app import offer_photos

    monkeypatch.setattr(config, "PHOTOS_DIR", str(tmp_path))
    plan = Image.new("RGB", (320, 300), "white")
    drawing = ImageDraw.Draw(plan)
    drawing.rectangle((108, 32, 203, 265), outline="black", width=3)
    drawing.line((108, 116, 203, 116), fill="black", width=2)
    drawing.line((132, 116, 132, 265), fill="black", width=2)
    folder = tmp_path / "1"
    folder.mkdir()
    plan.save(folder / "0000000000000001.jpg")
    assert not offer_photos.frames(["/photos/1/0000000000000001.jpg"])


def test_deepseek_at_70_percent_adds_ambiguous_offer_with_partial_address_to_group(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(dup_learning, "REQUIRED", 1)
    conn.executemany("""INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id)
        VALUES (?,?,'agent',?,1,7)""", ((100 + i, 200 + i, label) for i, label in enumerate(dup_learning.LABELS)))
    a = listing(conn, "79000000001", house="55к8", floor=7)
    b = listing(conn, "79000000002", house="55к8", floor=7)
    c = listing(conn, "79000000003", house="55", floor=None, media=(), price=6900000)
    conn.execute("UPDATE listings SET area=53,floors=NULL WHERE id=?", (c,))
    assert set(offers.groups(conn)) == {a, b}  # группа уже найдена прежней проверкой по фото
    pid = conn.execute("INSERT INTO dup_pairs(a,b,kind,why,created_at) VALUES (?,?,'offer_ambiguous',?,1)",
                       (b, c, '["Совпал кадр интерьера"]')).lastrowid

    def model(system, payload, max_tokens):
        comparison = json.loads(payload)
        assert comparison["признаки из каталога"] == ["Совпал кадр интерьера"]
        assert comparison["порог авторазбора"] == .70
        return {"object": "same", "agent": "different", "confidence": .70, "change": "price_only"}

    monkeypatch.setattr(llm, "ask_json", model)
    assert dupreview.auto_review(conn, learned=True, offer_queue=False) == {}
    assert dupreview.auto_review(conn, learned=True, offer_queue=True)["applied"] == 1
    assert set(offers.groups(conn)) == {a, b, c}
    assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (pid,)).fetchone()[0] == "market"
    assert not conn.execute("SELECT 1 FROM dup_pairs WHERE a=? AND b=?", (a, c)).fetchone()


def test_saved_offer_hints_use_offer_threshold_and_check_the_area(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    pairs = {}
    for kind, house, score, areas in (
        ("offer_review", "59", .74, (39, 40)),
        ("offer_ambiguous", "61", .6999, (39, 40)),
        ("agent", "63", .74, (39, 40)),
        ("offer_review", "65", .95, (52.3, 52.6)),
    ):
        a, b = (listing(conn, f"79000000{house}{i}", house=house, media=()) for i in range(2))
        conn.executemany("UPDATE listings SET area=? WHERE id=?", zip(areas, (a, b)))
        pid = conn.execute("INSERT INTO dup_pairs(a,b,kind,created_at) VALUES (?,?,?,1)", (a, b, kind)).lastrowid
        monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {
            "object": "same", "agent": "different", "confidence": score,
        })
        ai = dupreview.ask_ai(conn, pid)["ai"]
        ai.update(applied=False, manual_reason="Уверенность DeepSeek ниже 75%.")
        conn.execute("UPDATE dup_pairs SET learning_slot=2,ai=? WHERE id=?", (json.dumps(ai), pid))
        pairs[house] = pid, (a, b)

    def unexpected_request(*args, **kwargs):
        raise AssertionError("Ожидается применение сохранённой подсказки.")

    monkeypatch.setattr(llm, "ask_json", unexpected_request)
    assert [item["id"] for item in dupreview.pairs(conn, "offers")["pairs"]] == [pairs["61"][0]]
    assert [item["id"] for item in dupreview.pairs(conn, "manual")["pairs"]] == [pairs["63"][0]]
    assert dupreview.auto_review(conn, learned=True, cached_only=True, offer_queue=True)["applied"] == 2
    state = dict(conn.execute("SELECT id,status FROM dup_pairs"))
    assert [state[pid] for pid, _ in pairs.values()] == ["market", "open", "open", "diff"]
    assert set(offers.groups(conn)) == set(pairs["59"][1])


def test_offer_disputes_have_separate_manual_queue(conn):
    a, b, c = (listing(conn, f"790000000{i}", media=()) for i in range(1, 4))
    normal = conn.execute("INSERT INTO dup_pairs(a,b,kind,created_at) VALUES (?,?,'agent',1)", (a, b)).lastrowid
    offer = conn.execute("INSERT INTO dup_pairs(a,b,kind,created_at) VALUES (?,?,'offer_review',1)", (b, c)).lastrowid
    assert [p["id"] for p in dupreview.pairs(conn, "manual")["pairs"]] == [normal]
    queue = dupreview.pairs(conn, "offers")
    assert queue["counts"]["manual"] == queue["counts"]["offers"] == 1
    assert [p["id"] for p in queue["pairs"]] == [offer]


def test_explicit_links_and_rejections_prevent_false_chains(conn):
    a = listing(conn, "79000000001", media=())
    b = listing(conn, "79000000002")
    c = listing(conn, "79000000003")
    decide(conn, a, b, "market")
    decide(conn, a, c, "diff")
    index = offers.groups(conn)
    assert {row["id"] for row in index[a]} == {a, b}
    assert c not in index
    conn.execute("UPDATE listings SET is_active = 0 WHERE id = ?", (b,))
    assert not offers.groups(conn)


def test_groups_honor_hidden_offers_and_real_owner_confirmation(conn):
    a = listing(conn, "79000000001")
    b = listing(conn, "79000000002")
    now = int(time.time())
    conn.execute("INSERT INTO users(id, created) VALUES (1, ?)", (now,))
    conn.execute("UPDATE listings SET source = 'own' WHERE id = ?", (a,))
    conn.execute("INSERT INTO listing_edits(listing_id,user_id,ts,field,new) VALUES (?,1,?,'confirm',?)", (a, now, '"yes"'))
    group = offers.summary(offers.groups(conn)[a])
    assert [(r["id"], r["confirmed_at"]) for r in group["offers"]] == [(a, now), (b, None)]
    conn.execute("INSERT INTO hidden_listings(user_id,listing_id,ts) VALUES (1,?,?)", (b, now))
    assert not offers.groups(conn, hide_user=1)


def test_strely_first_with_own_media_and_one_market_basis(conn, monkeypatch):
    now = int(time.time())
    site = listing(conn, "79000000001", price=5_400_000, media=("a", "b"))
    other = listing(conn, "79000000002", price=5_400_000, media=("c", "d"))
    conn.execute("UPDATE listings SET source='feed',ext_id='feed:1',price_m2=100000 WHERE id=?", (site,))
    conn.execute("""UPDATE listings SET source='feed',ext_id='appletv:article:1',price_m2=80000,area=67.5,
                    repair='no',last_seen=? WHERE id=?""", (now + 100, other))
    decide(conn, site, other, "market")
    conn.execute("UPDATE dup_pairs SET user_id=7 WHERE a=? AND b=?", (site, other))
    for i in range(20):
        lid = listing(conn, f"7900000001{i:02}", house=str(i + 100), price=5_400_000, media=())
        conn.execute("UPDATE listings SET price_m2=100000,repair='no' WHERE id=?", (lid,))
    monkeypatch.setattr(hooks, "_market", {"t": 0, "data": {}})
    group = offers.groups(conn)[other]
    assert [row["id"] for row in group] == [site, other]
    main_market = hooks.offer_market(conn, group, 5_400_000)
    assert main_market["diff"] == 0 and main_market["price"] == 5_400_000 and main_market["n"] == 21
    assert hooks.offer_market(conn, group, 4_320_000)["diff"] == -20
    conn.execute("UPDATE listings SET price=4320000,price_m2=64000 WHERE id=?", (other,))
    result = search.search(conn, search.Query(price_max=5_000_000), now, False, group_offers=True)
    item = result["items"][0]
    assert item["id"] == other and item["photos"][0] == f"/photos/{other}/" + "c" * 16 + ".jpg"
    assert item["market"]["diff"] == -20
    assert [(o["id"], o["matches"]) for o in item["offer_group"]["offers"]] == [(site, False), (other, True)]
    item = next(i for i in search.search(conn, search.Query(), now, False, group_offers=True)["items"] if i.get("offer_group"))
    assert item["id"] == site and item["photos"][0] == f"/photos/{site}/" + "a" * 16 + ".jpg"


def test_new_offers_cannot_republish_a_known_property(conn):
    now = int(time.time())
    older = listing(conn, "79000000001", price=6_900_000, media=())
    newer = listing(conn, "79000000002", price=6_500_000, media=())
    fresh = listing(conn, "79000000003", price=6_000_000, house="61", media=())
    imported = listing(conn, "79000000004", house="62", media=())
    born = now - 3 * 86400
    conn.execute("UPDATE listings SET first_seen=? WHERE id=?", (born, older))
    conn.execute("UPDATE listings SET catalog_migrated=1 WHERE id=?", (imported,))
    decide(conn, older, newer, "market")

    def items(**kw):
        return search.search(conn, search.Query(**kw), now, False, group_offers=True)["items"]

    # Дешёвое новое предложение проходит фильтр, но сохраняет дату старой карточки.
    matched = items(price_max=6_600_000, hl=now - 60)
    assert [row["id"] for row in matched] == [fresh, newer]
    assert matched[1]["first_seen"] == born
    assert [row["id"] for row in items(new_days=1)] == [fresh, newer]
    assert [row["id"] for row in items(since=now - 60)] == [fresh, newer]
    assert items(new_days=1)[1]["first_seen"] == born
    assert items(new_days=1)[1]["offer_group"]["matching"] == 1
    assert [row["id"] for row in items()] == [fresh, newer, imported]
    recent = search.search(conn, search.Query(new_days=1), now, False, group_offers=True)
    assert recent["offer_total"] == search.catalog_counts(conn, now)["new_offers_24h"] == 2
    conn.execute("UPDATE listings SET is_active=0 WHERE id=?", (older,))
    assert [row["id"] for row in items(new_days=1)] == [fresh, newer]
    assert items()[1]["first_seen"] == born


def test_new_offers_exclude_revisions_linked_through_archived_versions(conn):
    now = int(time.time())
    original = listing(conn, "79000000001", media=())
    intermediate = listing(conn, "79000000001", price=6900000, media=())
    current = listing(conn, "79000000001", price=7000000, media=())
    fresh = listing(conn, "79000000002", house="61", media=())
    conn.execute("UPDATE listings SET first_seen=? WHERE id=?", (now - 3 * 86400, original))
    conn.execute("UPDATE listings SET is_active=0 WHERE id IN (?, ?)", (original, intermediate))
    decide(conn, original, intermediate, "repeat")
    decide(conn, intermediate, current, "repeat")

    stats = search.catalog_counts(conn, now)
    result = search.search(conn, search.Query(new_days=1), now, False, group_offers=True)
    assert stats["sale_offers"] == 2 and stats["new_offers_24h"] == result["offer_total"] == 1
    assert [row["id"] for row in result["items"]] == [fresh]


DETAIL = ("Двухкомнатная квартира на Домбайской улице, чистый подъезд, кухня с выходом на застеклённую лоджию. "
          "Окна выходят во двор на детскую площадку. Отдельная гардеробная справа от входа. Показ после шести.")


def test_recheck_links_one_photo_with_property_text_and_queues_weak_matches(conn):
    a = listing(conn, "79000000001", media=("a", "b"), price=6800000)
    b = listing(conn, "79000000002", media=("a",), price=7100000)
    c = listing(conn, "79000000003", media=("a", "c"))
    rejected = listing(conn, "79000000004", media=("a",))
    wrong_floor = listing(conn, "79000000005", floor=17, media=())
    for lid, phone, price in ((a, "79000000001", "6 800 000"), (b, "79000000002", "7 100 000"),
                              (rejected, "79000000004", "6 800 000")):
        conn.execute("UPDATE listings SET description=? WHERE id=?", (f"{DETAIL} Цена {price} руб. {phone}", lid))
    conn.execute("UPDATE listings SET first_seen=1 WHERE id=?", (a,))
    decide(conn, a, rejected, "diff")
    decide(conn, b, rejected, "diff")
    evidence = "SELECT id, photos, description, phones, price, first_seen FROM listings ORDER BY id"
    before = list(map(tuple, conn.execute(evidence)))

    assert dupreview.recheck_offers(conn, batch=1) == {"rows": 1, "linked": 0, "queued": 0}
    assert dupreview.recheck_offers(conn)["linked"] == 1
    assert dupreview.recheck_offers(conn) == {}
    assert list(map(tuple, conn.execute(evidence))) == before
    assert {row["id"] for row in offers.groups(conn)[a]} == {a, b}
    assert c not in offers.groups(conn)
    assert not conn.execute("SELECT 1 FROM dup_pairs WHERE a=? OR b=?", (wrong_floor, wrong_floor)).fetchone()
    status = conn.execute("SELECT status, kind FROM dup_pairs WHERE a=? AND b=?", (a, b)).fetchone()
    assert tuple(status) == ("market", "offer_photo")
    assert conn.execute("SELECT status FROM dup_pairs WHERE a=? AND b=?", (a, rejected)).fetchone()[0] == "diff"

    review = conn.execute("SELECT id FROM dup_pairs WHERE a=? AND b=? AND status='open'", (a, c)).fetchone()
    assert dupreview.decide(conn, review["id"], "market", user_id=1) == {"ok": True, "status": "market"}
    assert {row["id"] for row in offers.groups(conn)[a]} == {a, b, c}
    assert list(map(tuple, conn.execute(evidence))) == before
    conn.execute("UPDATE listings SET is_active=0 WHERE id=?", (a,))
    assert offers.archived_publications(conn, b)[b][0] == 1


def test_pair_scan_finds_older_properties_and_ignores_doubtful_price(conn):
    a = listing(conn, "79000000001", media=())
    b = listing(conn, "79000000002", media=())
    conn.execute("UPDATE listings SET type='new', street='ул. Домбайская' WHERE id=?", (a,))
    conn.execute("UPDATE listings SET last_seen=1, price_doubt=1 WHERE id=?", (b,))
    conn.executemany("""INSERT INTO listings(type, deal, rooms, area, floor, floors, street, house, price,
        title, first_seen, last_seen) VALUES ('flat','sale',2,54,16,24,'Красная',?,6800000,'Другая квартира',1,2)""",
        ((str(i),) for i in range(630)))
    assert dupreview.recheck_offers(conn, batch=2)["queued"] == 1
    pair = conn.execute("SELECT a,b,why FROM dup_pairs WHERE status='open'").fetchone()
    assert (pair["a"], pair["b"]) == (a, b) and "Близкая цена" not in pair["why"]


def test_reposted_text_with_separate_agent_phones_cannot_merge_original_data(conn):
    announcement = "Продам 2-к квартиру 54 м², 16/24 этаж, Краснодар, ЖК Губернский, ул. Домбайская 59. " + DETAIL
    now = int(time.time())
    for i, (phone, price) in enumerate((("79000000001", "6 800 000"), ("79000000002", "6 800 000"),
                                       ("79000000001", "6 900 000"))):
        mid = ingest.add_message(conn, source="wa", text=f"{announcement} Цена {price} руб.",
                                 ts=now + i, msg_id=f"distinct-{i}", sender=phone)
        assert ingest.process_message(conn, mid, use_llm=False)["status"] == "done"
    rows = list(conn.execute("SELECT id, price, phones FROM listings ORDER BY id"))
    assert [(row["price"], json.loads(row["phones"])) for row in rows] == [
        (6900000, ["+79000000001"]), (6800000, ["+79000000002"])]
    assert dupfix.run(conn)["merged"] == 0
    assert dupreview.scan(conn)["auto"] == 0
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE is_active=1").fetchone()[0] == 2


_COMPACT_PRICE_TEXT = ("Ул. Тепличная 94\n1-к квартира, 43 м², 6/7 этаж\n"
                       "Ремонт, мебель, техника. Полная сумма в договоре. Быстрый выход на сделку.")


def _import_priced_post(conn, text, sender, ts, suffix):
    mid = ingest.add_message(conn, source="wa", text=text, ts=ts, msg_id=f"compact-price-{suffix}", sender=sender)
    result = ingest.process_message(conn, mid, use_llm=False)
    assert result["status"] == "done"
    return result["results"][0]["listing_id"]


def test_compact_price_updates_same_listing_without_transferring_contacts(conn):
    now = int(time.time())
    sender = "79000000001"
    original = _import_priced_post(conn, f"{_COMPACT_PRICE_TEXT}\nЦена3450🍋", sender, now, "first")
    other_agent = _import_priced_post(conn, f"{_COMPACT_PRICE_TEXT}\nЦена3470🍋", "79000000002", now + 1, "other")
    new_text = f"{_COMPACT_PRICE_TEXT}\nЦена3400🍋"
    assert _import_priced_post(conn, new_text, sender, now + 2, "revision") == original
    other_floor = _import_priced_post(conn, new_text.replace("6/7", "5/7"), sender, now + 3, "other-floor")
    assert len({original, other_agent, other_floor}) == 3
    rows = [(r["id"], r["price"], json.loads(r["phones"])) for r in conn.execute("SELECT * FROM listings ORDER BY id")]
    assert rows == [(original, 3400000, ["+79000000001"]), (other_agent, 3470000, ["+79000000002"]),
                    (other_floor, 3400000, ["+79000000001"])]
    assert conn.execute("SELECT first_seen FROM listings WHERE id=?", (original,)).fetchone()[0] == now
    assert [r[0] for r in conn.execute("SELECT price FROM listing_events WHERE listing_id=? ORDER BY ts", (original,))] == [
        3450000, 3400000,
    ]


def test_compact_price_does_not_change_two_possible_candidates(conn):
    now = int(time.time())
    first = _import_priced_post(conn, f"{_COMPACT_PRICE_TEXT}\nЦена3450🍋", "79000000001", now, "first")
    second = conn.execute("""INSERT INTO listings (type,deal,rooms,area,floor,floors,street,house,price,
        fragment,phones,title,first_seen,last_seen)
        SELECT type,deal,rooms,area,floor,floors,street,house,3460000,replace(fragment,'3450','3460'),phones,title,
               first_seen,last_seen FROM listings WHERE id=?""", (first,)).lastrowid
    latest = _import_priced_post(conn, f"{_COMPACT_PRICE_TEXT}\nЦена3400🍋", "79000000001", now + 1, "ambiguous")
    assert latest not in (first, second)
    assert [r[0] for r in conn.execute("SELECT price FROM listings ORDER BY id")] == [3450000, 3460000, 3400000]


def test_inline_price_update_after_older_repost_uses_source_date(conn):
    now = int(time.time())
    sender = "79000000001"
    old_post = f"{_COMPACT_PRICE_TEXT}\nЦена3450🍋, возможен торг."
    lid = _import_priced_post(conn, old_post, sender, now, "first-inline")
    # Старая версия снова пришла из другого чата уже после публикации нового объявления.
    mid = ingest.add_message(conn, source="wa", text=old_post, ts=now + 120, msg_id="inline-repost", sender=sender)
    assert ingest.process_message(conn, mid, use_llm=False)["status"] == "repost"
    assert _import_priced_post(conn, old_post.replace("3450", "3400"), sender, now + 60, "new-inline") == lid
    row = conn.execute("SELECT price,fragment,last_seen FROM listings WHERE id=?", (lid,)).fetchone()
    assert (row["price"], row["last_seen"]) == (3400000, now + 120)
    assert "3400🍋" in row["fragment"]


def test_price_revision_after_auto_merge_updates_existing_card_and_ignores_known_old_text(conn):
    from unittest.mock import patch

    now = int(time.time()) - 600
    sender = "79000000001"
    old = f"{_COMPACT_PRICE_TEXT}\nЦена3450🍋, возможен торг."
    newer = old.replace("3450", "3400")
    first_id = _import_priced_post(conn, old, sender, now, "old-version")
    with patch.object(dedupe, "find_match", return_value=(None, "")):
        canonical = _import_priced_post(conn, newer, sender, now + 60, "second-version")
    assert dupreview.scan_price_revisions(conn, apply=True)["merged"] == 1
    assert _import_priced_post(conn, newer.replace("3400", "3370"), sender, now + 120, "third-version") == canonical
    # То же исходное объявление может прийти в составе новой рассылки: доходит до совпадения фрагмента.
    from app import parser
    _, parsed = parser.parse(old, sender_phone=sender, use_llm=False)
    assert ingest.save_object(conn, parsed[0], None, now + 180) == (canonical, "repost")
    rows = list(map(tuple, conn.execute("SELECT id,price,merged_into FROM listings ORDER BY id")))
    assert rows == [(first_id, 3450000, canonical), (canonical, 3370000, None)]


def test_confirmed_group_shows_each_agent_once_and_counts_one_property(conn, monkeypatch):
    monkeypatch.setattr(config, "APPLET_SLAVA_PHONES", "+79000000011,+79000000012")
    monkeypatch.setattr(config, "APPLET_ARTEM_PHONE", "+79000000013")
    site = listing(conn, "+79000000013", price=7250000)
    stayl = listing(conn, "+79000000013", price=7250000, media=())
    slava = listing(conn, "+79000000011", price=7250000, media=())
    slava_again = listing(conn, "+79000000012", price=7250000, media=())
    agent = listing(conn, "+79000000014", price=7200000, media=("c", "d"))
    for lid, ext in ((site, "feed:original"), (stayl, "appletv:stayl:row:x"), (slava, "appletv:article:x"),
                     (slava_again, "appletv:row:x")):
        conn.execute("UPDATE listings SET source='feed', ext_id=? WHERE id=?", (ext, lid))
    now = int(time.time())
    conn.execute("UPDATE listings SET first_seen=?, last_seen=? WHERE id=?", (now - 172800, now, site))
    for lid in (stayl, slava, slava_again, agent):
        decide(conn, site, lid, "market")
    listing(conn, "+79000000015", deal="rent")
    group = offers.groups(conn)[site]
    mapped = offers.representatives(group, set())
    assert mapped[stayl]["id"] == site and mapped[slava]["id"] == mapped[slava_again]["id"]
    unfiltered = search.search(conn, search.Query(), now, False, group_offers=True)
    assert unfiltered["total"] == 1 and unfiltered["items"][0]["id"] == site
    assert unfiltered["offer_total"] == 3
    assert [p["id"] for p in unfiltered["items"][0]["offer_group"]["offers"]] == [site, agent, slava_again]
    filtered = search.search(conn, search.Query(price_max=7220000), now, False, group_offers=True)
    assert filtered["items"][0]["id"] == agent
    assert filtered["offer_total"] == 1
    assert search.catalog_counts(conn, now) == {
        "sale": 1, "rent": 1, "new_24h": 1, "sale_offers": 3, "rent_offers": 1, "new_offers_24h": 3,
    }
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE is_active=1").fetchone()[0] == 6


def test_reused_photos_across_different_addresses_are_not_proof(conn):
    for i, house in enumerate(("59", "59", "61"), 1):
        listing(conn, f"+7900000000{i}", house=house)
    assert not offers.groups(conn)
    assert dupreview.recheck_offers(conn)["queued"] == 1


def test_ingest_does_not_union_partly_overlapping_contact_lists(conn):
    from app import parser

    now = int(time.time())
    text = "Продам 2-к квартиру 54 м², 16/24 этаж, ЖК Губернский, ул. Домбайская 59. " + DETAIL + " Цена 6 800 000 руб."
    _, (a,) = parser.parse(text, use_llm=False)
    _, (b,) = parser.parse(text, use_llm=False)
    a.phones = ["+79000000001", "+79000000002"]
    b.phones = ["+79000000001", "+79000000003"]
    first, _ = ingest.save_object(conn, a, None, now)
    second, _ = ingest.save_object(conn, b, None, now + 1)
    assert first != second
    assert [json.loads(row[0]) for row in conn.execute("SELECT phones FROM listings ORDER BY id")] == [a.phones, b.phones]
