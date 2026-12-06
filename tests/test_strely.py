"""Схема комнат (студии/мини/евро), объекты СТРЕЛ первыми, артикул вместо дублей."""
from app import feed, ingest, parser, search

from .conftest import NOW

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<yml_catalog date="2026-10-06"><shop><offers>
<offer id="111"><vendor>♟Е2 КВ♟</vendor><vendorCode>658</vendorCode><price>11900.00</price>
<name>ЖК ДОСТОЯНИЕ</name><url>https://arrowsrealty.ru/tproduct/111</url>
<picture>https://static.tildacdn.com/a.jpg</picture>
<description>♟Е2 КВ♟&lt;br /&gt;➳ ЖК ДОСТОЯНИЕ&lt;br /&gt;➵ 60м2, Этаж: 13/22&lt;br /&gt;Цена - 11 900</description>
<param name="Жилой комплекс">ЖК ДОСТОЯНИЕ</param></offer>
</offers></shop></yml_catalog>""".encode()

PORTYANKA = """ЖК ОТКРЫТИЕ
ЕВРО2
45М
15ЭТАЖ
РЕМОНТ МЕБЕЛЬ ТЕХНИКА
5700🔑🍋
🌸🌸🌸🌸🌸🌸
ЖК УЛЫБКА
СТУДИЯ
27М
18 ЭТАЖ
3600🍋🔑"""


def test_portyanka_with_emoji_between_price_and_lemon():
    _, objs = parser.parse(PORTYANKA, use_llm=False)
    assert [(o.room_kind, o.rooms, o.area, o.floor, o.price) for o in objs] == [
        ("euro", 2, 45, 15, 5_700_000), ("studio", 0, 27, 18, 3_600_000)]


def test_room_buttons_follow_mini_euro_scheme(conn, add):
    for text in ("Студия 24 м², 5/9 эт. 3,2 млн руб.", "Мини-1 26 м², 3/9 эт. 3,5 млн руб.",
                 "1-к квартира 38 м², 3/9 эт. 4,5 млн руб.", "Евро-2 40 м², 4/9 эт. 5 млн руб.",
                 "Мини-2 35 м², 2/9 эт. 4,8 млн руб.", "2-к квартира 56 м², 7/9 эт. 6,5 млн руб.",
                 "Евро-3 60 м², 8/9 эт. 7,5 млн руб."):
        add(text + " ФМР.")

    def titles(rooms):
        res = search.search(conn, search.Query(rooms=rooms, sort="price_asc"), NOW, False)
        return [i["title"].split(",")[0] for i in res["items"]]

    assert titles([0]) == ["Студия", "Мини-1"]
    assert titles([1]) == ["Мини-1", "1-к квартира", "Мини-2", "Евро-2"]
    assert titles([2]) == ["Мини-2", "2-к квартира", "Евро-3"]


def test_feed_first_and_chat_copy_by_article_hidden(conn, add):
    add("Евро-2 40 м², 4/9 эт., ЖК Новый. 5 млн руб. 89181112233")
    # Ваше объявление из чата с артикулом — пришло раньше фида
    add("♟Е2 КВ♟\nЖК ДОСТОЯНИЕ\n60м2, Этаж: 13/22\nЦена - 11 900\n(Артикул: 658)\n8(961)857-17-72")
    feed.sync(conn, FEED, now=NOW)
    items = search.search(conn, search.Query(), NOW, False)["items"]
    assert [i["source"] for i in items] == ["feed", "chat"]  # копия скрыта, СТРЕЛЫ первыми
    assert items[0]["room_kind"] == "euro" and items[0]["price"] == 11_900_000
    # То же объявление после загрузки фида — сразу засчитывается за объект СТРЕЛ
    r = add("♟Е2 КВ♟ ЖК ДОСТОЯНИЕ 60м2, Этаж: 13/22. Цена - 11 900. Артикул 658. 89618571772")
    assert r["results"][0]["match"] == "strely"
    assert search.search(conn, search.Query(), NOW, False)["total"] == 2


def test_own_message_without_article_sticks_to_site_card(conn, add):
    """18.10 (решение Артёма): наш номер без артикула — тот же объект с сайта → к его карточке, без дубля
    (было 06.10: «без артикула — отдельная карточка»)."""
    feed.sync(conn, FEED, now=NOW)
    add("Евро-2 60м2, Этаж: 13/22, ЖК Достояние. Цена 11,9 млн. 89618571772")
    assert search.search(conn, search.Query(), NOW, False)["total"] == 1
    assert ingest.make_title({"type": "flat", "rooms": 2, "room_kind": "mini", "area": 35}) == "Мини-2, 35 м²"


def test_partner_objects_sorted_by_date_like_others(conn, add):
    for i in range(3):
        add(f"{i + 1}-к квартира {40 + i * 10} м², {i + 2}/9 эт., ФМР. {4 + i} млн руб. 8918000000{i}")
    xml = FEED.decode().replace("</offers>", "".join(
        f'<offer id="{900 + i}"><vendor>♟СТУДИЯ♟</vendor><vendorCode>{900 + i}</vendorCode><price>{3000 + i}.00</price>'
        f'<description>♟СТУДИЯ♟&lt;br /&gt;ЖК Мозаика&lt;br /&gt;➵ {20 + i}м2, Этаж: {i + 1}/9&lt;br /&gt;Цена - {3000 + i}</description></offer>'
        for i in range(2)) + "</offers>").encode()
    feed.sync(conn, xml, now=NOW - 5000)   # фид загружен раньше сообщений — идёт после них
    items = search.search(conn, search.Query(), NOW, False)["items"]
    assert [i["source"] for i in items] == ["chat", "chat", "chat", "feed", "feed", "feed"]


def test_partner_phone_hidden_and_history_admin_only(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from app import config, db, server
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(config, "ACCESS_CODE", "x")
    monkeypatch.setattr(db._local, "conn", None, raising=False)
    conn = db.get()
    feed.sync(conn, FEED, now=NOW)
    lid = conn.execute("SELECT id FROM listings WHERE source = 'feed'").fetchone()[0]
    with TestClient(server.app) as c:
        d = c.get(f"/api/listings/{lid}").json()
        assert "phones" not in d and d["phones_masked"] == ["+7 961 •••-••-••"]
        assert d["history"] == [] and "public_contact" not in c.get("/api/meta").json()
    conn.close()
    db._local.conn = None


def _feed_with(coords: str) -> bytes:
    return FEED.decode().replace('<param name="Жилой комплекс">',
                                 f'<param name="Координаты">{coords}</param><param name="Жилой комплекс">').encode()


def test_feed_coords_inside_garbage_and_protected(conn, monkeypatch):
    from app import config, geocode, learning
    feed.sync(conn, _feed_with("Загружаетсф45.082744, 39.016366я"), now=NOW)
    r = conn.execute("SELECT id, lat, lon, geo_status FROM listings WHERE source = 'feed'").fetchone()
    assert (r["lat"], r["lon"], r["geo_status"]) == (45.082744, 39.016366, "feed")
    # Правило админа по ЖК/району не отправляет точку фида искать заново, геокодер её не трогает
    conn.execute("""INSERT INTO learned_rules (kind, key, value, label, n, ts)
                    VALUES ('cx_district', ?, '{"district": "ФМР"}', 'x', 1, 0)""", (learning.cx_key("Достояние"),))
    conn.commit()
    learning.rules(conn, fresh=True)
    assert learning.apply_to_existing(conn) == 1
    monkeypatch.setattr(config, "GEOCODER", "nominatim")
    monkeypatch.setattr(geocode, "lookup", lambda c, q: (45.0, 39.0))
    geocode.run(conn)
    r = conn.execute("SELECT lat, lon, geo_status FROM listings WHERE source = 'feed'").fetchone()
    assert (r["lat"], r["lon"], r["geo_status"]) == (45.082744, 39.016366, "feed")


def test_feed_without_coords_keeps_found_point(conn):
    feed.sync(conn, _feed_with("Загружается"), now=NOW)
    conn.execute("UPDATE listings SET lat = 45.05, lon = 38.98, geo_status = 'learned' WHERE source = 'feed'")
    conn.commit()
    feed.sync(conn, _feed_with("Загружается"), now=NOW + 10)
    r = conn.execute("SELECT lat, lon, geo_status FROM listings WHERE source = 'feed'").fetchone()
    assert (r["lat"], r["lon"], r["geo_status"]) == (45.05, 38.98, "learned")
    # Координаты появились на сайте — берём их
    feed.sync(conn, _feed_with("45.1, 39.0"), now=NOW + 20)
    assert tuple(conn.execute("SELECT lat, geo_status FROM listings WHERE source = 'feed'").fetchone()) == (45.1, "feed")


def test_price_history_and_hot_filter(conn, add):
    from app import search as s
    r = add("Студия 25 м², 3/9 эт., ЖК Мозаика. 3,2 млн руб. 89181112233", ts=NOW - 5000)
    lid = r["results"][0]["listing_id"]
    add("Студия 25 м², 3/9 эт., ЖК Мозаика. 2,9 млн руб. 89181112233", ts=NOW - 100)
    hist = [h["price"] for h in s.listing_detail(conn, lid, False)["price_history"]]
    assert hist == [3_200_000, 2_900_000]
    import time as _t
    hot = s.search(conn, s.Query(hot=True), int(_t.time()), False)
    assert lid in [i["id"] for i in hot["items"]]   # цена снизилась за неделю
    # акт 14.10, С6: одно слово «срочно» не делает объект «горячим» — нужно ещё и дешевле рынка
    add("СРОЧНО! 1-к квартира 38 м², 2/5 эт., ул. Ставропольская 10. 4 млн. 89184445566")
    assert hot["total"] == s.search(conn, s.Query(hot=True), int(_t.time()), False)["total"]


def test_reused_article_does_not_inherit_a_merged_card(conn):
    feed.sync(conn, FEED, NOW)
    other = FEED.replace(b'id="111"', b'id="222"').replace(b">658<", b">659<")
    both = FEED.replace(b"</offers>", other.split(b"<offers>")[1].split(b"</offers>")[0] + b"</offers>")
    feed.sync(conn, both, NOW + 1)
    ids = dict(conn.execute("SELECT ext_id,id FROM listings"))
    conn.execute("UPDATE listings SET is_active=0, hidden_reason='dup_repeat', merged_into=? WHERE id=?",
                 (ids["feed:222"], ids["feed:111"]))
    new_listing = FEED.replace(b'id="111"', b'id="333"').replace(b"60", b"47").replace(b"13/22", b"17/22")
    result = feed.sync(conn, new_listing, NOW + 2)

    assert result["added"] == 1
    assert tuple(conn.execute("SELECT is_active,merged_into FROM listings WHERE id=?", (ids["feed:111"],)).fetchone()) == (
        0, ids["feed:222"])
    assert tuple(conn.execute("SELECT area,floor,is_active FROM listings WHERE ext_id='feed:333'").fetchone()) == (47, 17, 1)


def test_published_catalog_reconciles_stale_yml_and_preserves_manual_merge(conn, monkeypatch):
    from app import config, db, dupreview, offers, tilda_catalog

    def product(uid, sku, price, floor):
        return {"uid": uid, "sku": sku, "price": price, "brand": "♟Е2 КВ♟",
                "descr": f"ЖК Достояние<br>60м2, Этаж: {floor}/22", "url": f"/tproduct/{uid}"}

    products = {str(uid): product(uid, str(uid), "6000.00", 13) for uid in (222, 333, 444, 555)}
    xml = FEED.replace(b"</offers>", b"".join(
        FEED.split(b"<offers>")[1].split(b"</offers>")[0].replace(b'id="111"', f'id="{uid}"'.encode())
        .replace(b">658<", f">{uid}<".encode()) for uid in (222, 333, 444, 555)) + b"</offers>")
    feed.sync(conn, xml, NOW)
    ids = dict(conn.execute("SELECT ext_id,id FROM listings"))
    for kept, dropped, user in [(222, 333, 0), (444, 555, 42)]:
        a, b = ids[f"feed:{kept}"], ids[f"feed:{dropped}"]
        pid = conn.execute("INSERT INTO dup_pairs(a,b,kind,created_at) VALUES (?,?,'offer_peer',?)",
                           (min(a, b), max(a, b), NOW)).lastrowid
        assert dupreview.decide(conn, pid, "repeat", 42, a)["ok"]
        conn.execute("UPDATE dup_pairs SET user_id=? WHERE id=?", (user, pid))
    monkeypatch.setattr(config, "FEED_URL", tilda_catalog.SITE + "feed.yml")
    monkeypatch.setattr(tilda_catalog, "published_products", lambda: {
        **products, "666": product(666, "666", "6850.00", 15)})
    monkeypatch.setattr(tilda_catalog, "get", lambda *a: xml)

    first = feed.sync(conn, now=NOW + 1)
    assert (first["site_only"], first["yml_only"], first["restored"], first["added"], first["hidden"]) == (1, 1, 1, 1, 1)
    active = dict(conn.execute("SELECT ext_id,price FROM listings WHERE is_active=1"))
    assert active == {"feed:222": 6_000_000, "feed:333": 6_000_000, "feed:444": 6_000_000, "feed:666": 6_850_000}
    assert tuple(conn.execute("SELECT status,kind FROM dup_pairs WHERE drop_id IS NULL").fetchone()) == ("split", "feed_catalog")
    assert not offers.groups(conn)
    assert feed.sync(conn, now=NOW + 901)["unchanged"]
    assert db.get_state(conn, "feed_synced") == str(NOW + 901)


def test_incomplete_published_catalog_does_not_archive_existing_cards(conn, monkeypatch):
    import json

    from app import config, db, tilda_catalog

    feed.sync(conn, FEED, NOW)
    monkeypatch.setattr(config, "FEED_URL", tilda_catalog.SITE + "feed.yml")
    monkeypatch.setattr(feed.time, "time", lambda: NOW + 1200)
    monkeypatch.setattr(tilda_catalog, "get", lambda *a: json.dumps(
        {"total": 2, "partuid": tilda_catalog._PART, "products": [{"uid": "222"}], "nextslice": None}
    ).encode())
    assert feed.maybe_sync(conn) == {"error": "ValueError"}
    assert db.get_state(conn, "feed_synced") == str(NOW)
    assert tuple(conn.execute("SELECT ext_id,is_active FROM listings").fetchone()) == ("feed:111", 1)
