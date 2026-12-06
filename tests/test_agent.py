"""Кабинет агента: подтверждение номера кодом из мессенджера, «Мои объявления», правка только своего,
свой объект на 20 дней с письмом «актуален?», журнал правок с откатом, фото."""
import base64
import json
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app import accounts, agent, bot, config, db, ingest, server, wappi

AD = "Продаётся 2-к квартира 58 м², 7/16 эт., ЖК Мозаика. 7,5 млн руб. 89181112233"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 2000


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(config, "PHOTOS_DIR", str(tmp_path / "photos"))
    monkeypatch.setattr(config, "ACCESS_CODE", "")
    monkeypatch.setattr(config, "VERIFY_NUMBER", "+79990000000")
    monkeypatch.setattr(config, "VERIFY_CHANNELS", ["max", "wa"])
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setattr(db._local, "conn", None, raising=False)
    monkeypatch.setattr(bot, "say", lambda *a, **k: None)
    conn = db.get()
    mid = ingest.add_message(conn, source="manual", text=AD)
    lid = ingest.process_message(conn, mid, use_llm=False)["results"][0]["listing_id"]
    with TestClient(server.app) as c:
        yield c, conn, lid
    conn.close()
    db._local.conn = None


def _login(c, conn, email="agent@example.ru", paid=True):
    user = accounts.upsert_email_user(conn, email)
    conn.execute("UPDATE users SET trial_until = 0 WHERE id = ?", (user["id"],))
    if paid:
        accounts.extend(conn, user["id"], 7)
    c.cookies.set(server.SESSION, accounts.create_session(conn, user["id"]))
    return accounts.get_user(conn, user["id"])


def _verify(c, conn, phone="+7 918 111-22-33", sender="79181112233"):
    res = c.post("/api/agent/verify", json={"phone": phone}).json()
    wappi._pending_cache["t"] = 0
    msg = {"id": f"x{res['code']}", "body": f"1+1-{res['code']}", "chatId": f"{sender}@c.us",
           "from": f"{sender}@c.us", "time": int(time.time())}
    wappi._store(conn, "wa", "p1", msg)
    return res


def test_my_object_video_lifecycle(env, monkeypatch):
    c, conn, _ = env
    owner = _login(c, conn)
    phone = "79181112233"
    conn.execute("INSERT INTO agent_phones (user_id, phone, verified_at) VALUES (?,?,?)",
                 (owner["id"], phone, int(time.time())))
    conn.commit()
    direct = "https://kinescope.io/8d3936d9-3703-4b93-994e-6210ac9922ed?t=5"
    params = {"type": "flat", "deal": "sale", "price": "6,5", "district": "ФМР"}
    assert c.post("/api/agent/listings", json={**params, "kinescope_url": direct}).status_code == 400
    res = c.post("/api/agent/listings", json=params)
    assert res.status_code == 200, res.text
    lid = res.json()["id"]
    endpoint = f"/api/agent/listings/{lid}"
    detail = f"/api/listings/{lid}"
    assert c.post(endpoint, json={"kinescope_url": direct}).status_code == 400

    # Уже опубликованное видео должно открываться и удаляться после обновления.
    embed = direct.replace(".io/", ".io/embed/").split("?")[0]
    conn.execute("UPDATE listings SET kinescope_url=? WHERE id=?", (embed, lid))
    conn.commit()
    assert c.get(detail).json()["kinescope_url"] == embed

    mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 12
    assert c.post(endpoint + "/video", content=JPEG).status_code == 415
    res = c.post(endpoint + "/video", content=mp4)
    assert res.status_code == 200, res.text
    first_url = res.json()["video_url"]
    assert c.get(detail).json()["video_url"] == first_url
    assert c.get(first_url).content == mp4
    part = c.get(first_url, headers={"Range": "bytes=0-7"})
    assert part.status_code == 206 and part.content == mp4[:8]
    items = c.get("/api/agent").json()["items"]
    assert next(item for item in items if item["id"] == lid)["video_url"] == first_url

    pick = c.post("/api/picks", json={"listing_id": lid}).json()["pick"]
    collection_path = f"/api/c/{pick['token']}"
    with TestClient(server.app, base_url="https://podborka.example") as guest:
        view = guest.get(collection_path).json()["items"][0]
        pick_video = view["video_url"]
        assert pick_video == f"{collection_path}/video/{lid}/{first_url.rsplit('/', 1)[-1]}"
        assert view["kinescope_url"] == "https://kinescope.io/embed/8d3936d9-3703-4b93-994e-6210ac9922ed"
        part = guest.get(pick_video, headers={"Range": "bytes=0-7"})
        assert part.status_code == 206 and part.content == mp4[:8]
        assert guest.get(pick_video.replace(pick["token"], "unknown")).status_code == 404
        with monkeypatch.context() as restricted:
            from app import consent
            phones = {str(p) for p in c.get(detail).json()["phones"]}
            assert phones
            restricted.setattr(consent, "prefs", lambda conn: {"no_license": phones})
            assert not guest.get(collection_path).json()["items"][0].get("kinescope_url")
            assert guest.get(pick_video).status_code == 404

    _login(c, conn, "another@example.ru")
    assert c.post(endpoint + "/video", content=mp4).status_code == 403
    assert c.delete(endpoint + "/video").status_code == 403
    assert c.post(endpoint, json={"kinescope_url": ""}).status_code == 403

    _login(c, conn)
    assert c.post(endpoint, json={"kinescope_url": "https://kinescope.io.example.ru/202589431"}).status_code == 400
    second_url = c.post(endpoint + "/video", content=mp4).json()["video_url"]
    assert first_url != second_url
    assert c.get(first_url).status_code == 404
    assert c.get(pick_video).status_code == 404
    assert c.get(collection_path).json()["items"][0]["video_url"].endswith(second_url.rsplit("/", 1)[-1])
    assert c.delete(endpoint + "/video").json()["video_url"] is None
    assert c.get(second_url).status_code == 404
    assert c.post(endpoint, json={"kinescope_url": ""}).status_code == 200
    item = c.get(detail).json()
    assert item["kinescope_url"] is None and item["video_url"] is None
    public = c.get(collection_path).json()["items"][0]
    assert not public["kinescope_url"] and not public["video_url"]


def test_own_drive_links_are_published_in_description_and_editable(env):
    c, conn, _ = env
    owner = _login(c, conn)
    conn.execute("INSERT INTO agent_phones (user_id, phone, verified_at) VALUES (?,?,?)",
                 (owner["id"], "79181112233", int(time.time())))
    conn.commit()
    photo = "https://drive.google.com/file/d/12345678909876/view?resourcekey=0-resource"
    video = "https://disk.yandex.ru/i/video123"
    data = {"type": "flat", "price": "6,5", "district": "ФМР", "description": "Свежий ремонт.",
            "photo_drive_url": photo + "&usp=sharing", "video_drive_url": video}
    created = c.post("/api/agent/listings", json=data)
    assert created.status_code == 200, created.text
    lid = created.json()["id"]
    endpoint = f"/api/agent/listings/{lid}"
    item = next(row for row in c.get("/api/agent").json()["items"] if row["id"] == lid)
    expected = f"Свежий ремонт.\n\nФото на диске — {photo}\nВидео на диске — {video}"
    assert item["description"] == expected
    assert item["description_text"] == "Свежий ремонт."
    assert item["photo_drive_url"] == photo and item["video_drive_url"] == video
    assert conn.execute("SELECT description FROM listings WHERE id=?", (lid,)).fetchone()[0] == expected

    with TestClient(server.app) as guest:
        public = guest.get(f"/api/listings/{lid}").json()
        assert public["description"].endswith(f"Фото на диске — {photo}\nВидео на диске — {video}")

    folder = "https://drive.google.com/drive/folders/folder123"
    assert c.post(endpoint, json={"description": expected, "photo_drive_url": folder, "video_drive_url": ""}).status_code == 200
    assert c.post(endpoint, json={"price": "6,4"}).status_code == 200
    detail = c.get(f"/api/listings/{lid}").json()
    assert detail["description"] == f"Свежий ремонт.\n\nФото на диске — {folder}"
    assert detail["photo_drive_url"] == folder and not detail.get("video_drive_url")
    assert c.post(endpoint, json={"photo_drive_url": ""}).status_code == 200
    assert c.get(f"/api/listings/{lid}").json()["description"] == "Свежий ремонт."


@pytest.mark.parametrize("bad_link", [
    {"photo_drive_url": "https://t.me/example"},
    {"video_drive_url": "https://drive.google.com.example.com/file/d/video123/view"},
    {"video_drive_url": "https://disk.yandex.ru/client/disk"},
    {"description": "Фото и контакты в t.me/example"},
    {"description": "Напишите через tg://resolve?domain=example"},
])
def test_own_listing_rejects_other_links_on_create_and_edit(env, bad_link):
    c, conn, _ = env
    owner = _login(c, conn)
    conn.execute("INSERT INTO agent_phones (user_id, phone, verified_at) VALUES (?,?,?)",
                 (owner["id"], "79181112233", int(time.time())))
    conn.commit()
    base = {"type": "flat", "price": "6,5", "district": "ФМР", "description": "Свежий ремонт."}
    assert c.post("/api/agent/listings", json={**base, **bad_link}).status_code == 400
    valid = c.post("/api/agent/listings", json=base)
    assert valid.status_code == 200, valid.text
    lid = valid.json()["id"]
    assert c.post(f"/api/agent/listings/{lid}", json={"price": "6,4", **bad_link}).status_code == 400
    row = conn.execute("SELECT price,description FROM listings WHERE id=?", (lid,)).fetchone()
    assert tuple(row) == (6_500_000, "Свежий ремонт.")


def test_verify_phone_by_code_from_own_number(env):
    c, conn, lid = env
    _login(c, conn)
    res = _verify(c, conn)
    assert res["send_to"] == "+79990000000"
    assert c.get("/api/agent").json()["phones"] == ["+79181112233"]
    assert c.get("/api/agent/verify?phone=89181112233").json()["status"] == "ok"
    # Мой объект виден в «Моих объявлениях» и его можно править
    items = c.get("/api/agent").json()["items"]
    assert [i["id"] for i in items] == [lid] and items[0]["can_edit"]


def test_code_from_other_number_does_not_verify(env):
    c, conn, lid = env
    _login(c, conn)
    _verify(c, conn, sender="79005554433")   # код прислали с чужого номера
    assert c.get("/api/agent").json()["phones"] == []
    assert c.post(f"/api/agent/listings/{lid}", json={"price": 7}).status_code == 403


def test_edit_price_and_sold_and_log(env):
    c, conn, lid = env
    _login(c, conn)
    _verify(c, conn)
    r = c.post(f"/api/agent/listings/{lid}", json={"price": "6,9", "description": "Срочно! Звоните 8-918-111-22-33"})
    assert r.status_code == 200
    row = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
    assert row["price"] == 6_900_000 and "918" not in row["description"]
    assert row["owner_user_id"]
    # Повтор старого поста из чата не перетирает цену агента
    mid = ingest.add_message(conn, source="wa", text=AD, ts=int(time.time()) - 3600, chat_id="c2", msg_id="m2")
    ingest.process_message(conn, mid, use_llm=False)
    assert conn.execute("SELECT price FROM listings WHERE id = ?", (lid,)).fetchone()[0] == 6_900_000
    # Продано — объект пропадает из поиска
    c.post(f"/api/agent/listings/{lid}", json={"status": "sold"})
    assert conn.execute("SELECT is_active FROM listings WHERE id = ?", (lid,)).fetchone()[0] == 0
    fields = [r["field"] for r in conn.execute("SELECT field FROM listing_edits WHERE listing_id = ?", (lid,))]
    assert {"price", "description", "status"} <= set(fields)


def test_other_agent_cannot_edit_owned_card(env):
    c, conn, lid = env
    _login(c, conn)
    _verify(c, conn)
    c.post(f"/api/agent/listings/{lid}", json={"price": 7})
    # Второй аккаунт не может подтвердить тот же номер и не может править
    c.cookies.clear()
    _login(c, conn, email="other@example.ru")
    r = c.post("/api/agent/verify", json={"phone": "89181112233"})   # начать можно — подтвердит только владелец номера
    assert r.status_code == 200 and r.json()["code"]
    assert c.post(f"/api/agent/listings/{lid}", json={"price": 1}).status_code == 403


def test_own_listing_needs_subscription_and_phone(env):
    c, conn, _ = env
    _login(c, conn, paid=False)
    r = c.post("/api/agent/listings", json={"type": "flat", "price": 5})
    assert r.status_code == 400 and "подпиской" in r.json()["detail"]
    c.cookies.clear()
    _login(c, conn, email="paid@example.ru")
    r = c.post("/api/agent/listings", json={"type": "flat", "price": 5})
    assert "подтвердите" in r.json()["detail"]


def test_own_listing_lifecycle(env, monkeypatch):
    c, conn, _ = env
    _login(c, conn)
    _verify(c, conn)
    images = [JPEG, JPEG + b"1"]
    drafts = ["data:image/jpeg;base64," + base64.b64encode(image).decode() for image in images]
    r = c.post("/api/agent/listings", json={"type": "flat", "deal": "sale", "rooms": "1", "area": "38",
                                            "floor": "5", "floors": "9", "price": "4,2",
                                            "district": "ФМР", "description": "Хорошая квартира", "photos": drafts})
    assert r.status_code == 200, r.text
    lid = r.json()["id"]
    row = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
    assert row["source"] == "own" and row["price"] == 4_200_000 and row["title"].startswith("1-к квартира")
    assert row["expires_at"] > time.time() + 19 * 86400
    assert c.get(f"/api/listings/{lid}").json()["phones"] == ["+79181112233"]
    assert lid in [i["id"] for i in c.get("/api/listings?q=хорошая").json()["items"]]
    published = c.get(f"/api/listings/{lid}").json()["photos"]
    assert [c.get(url).content for url in published] == images
    # Фото по-прежнему можно добавить и после публикации.
    data = "data:image/jpeg;base64," + base64.b64encode(JPEG + b"2").decode()
    photos = c.post(f"/api/agent/listings/{lid}/photos", json={"data": data}).json()["photos"]
    assert photos[:2] == published and c.get(photos[2]).content == JPEG + b"2"
    assert c.request("DELETE", f"/api/agent/listings/{lid}/photos", json={"url": photos[2]}).json()["photos"] == published
    # За 3 дня до срока — письмо «актуален?»
    sent = []
    conn.execute("UPDATE listings SET expires_at = ? WHERE id = ?", (int(time.time()) + 86400, lid))
    conn.commit()
    assert agent.expire_own(conn, lambda to, subj, body: sent.append(body))["asked"] == 1
    assert "/agent/confirm" in sent[0]
    # «Да» — продлили
    page = c.get(f"/agent/confirm?l={lid}&a=yes&t={agent.confirm_token(lid, 'yes')}")
    assert "продлён" in page.text
    assert conn.execute("SELECT expires_at FROM listings WHERE id = ?", (lid,)).fetchone()[0] > time.time() + 19 * 86400
    # Чужая/поддельная ссылка не работает; «Нет» — снят сразу
    assert "неверна" in c.get(f"/agent/confirm?l={lid}&a=no&t=bad").text
    c.get(f"/agent/confirm?l={lid}&a=no&t={agent.confirm_token(lid, 'no')}")
    assert conn.execute("SELECT is_active FROM listings WHERE id = ?", (lid,)).fetchone()[0] == 0


def test_failed_draft_photo_publish_does_not_leave_listing_or_files(env, monkeypatch):
    c, conn, _ = env
    _login(c, conn)
    _verify(c, conn)
    draft = {"type": "flat", "price": "5", "district": "ФМР"}
    photos = [base64.b64encode(image).decode() for image in (JPEG, JPEG + b"1")]
    url = "/api/agent/listings"
    assert c.post(url, json={**draft, "photos": [photos[0], "invalid"]}).status_code == 400
    folder = Path(config.PHOTOS_DIR)
    assert not folder.exists()

    open_file = Path.open
    opened = []

    def fail_second(path, mode="r", *args, **kwargs):
        if mode == "xb":
            opened.append(path)
            if len(opened) == 2:
                raise OSError("test write failure")
        return open_file(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_second)
    assert c.post(url, json={**draft, "photos": photos}).status_code == 400
    assert len(opened) == 2 and not list(folder.glob("*/*.jpg"))
    assert not conn.execute("SELECT 1 FROM listings WHERE source = 'own'").fetchone()
    assert c.post(url, json={**draft, "photos": photos}).status_code == 200


def test_own_repair_choice_controls_search_and_survives_reindexing(env):
    c, conn, _ = env
    _login(c, conn)
    _verify(c, conn)
    draft = {"type": "flat", "rooms": "1", "area": "40", "district": "ФМР", "price": "5",
             "description": "Предчистовая отделка", "own_repair": "yes"}
    result = c.post("/api/agent/listings", json=draft)
    assert result.status_code == 200, result.text
    lid = result.json()["id"]
    search_url = "/api/listings"
    assert lid in {x["id"] for x in c.get(search_url, params={"cond": "repair"}).json()["items"]}
    assert lid not in {x["id"] for x in c.get(search_url, params={"cond": "norepair"}).json()["items"]}
    assert c.get(f"{search_url}/{lid}").json()["repair"] == "yes"
    assert ingest.recheck_phrase(conn, "предчистовая") == 0
    url = f"/api/agent/listings/{lid}"
    saved = c.post(url, json={"own_repair": "no", "description": "Свежий ремонт"})
    assert saved.status_code == 200
    item = next(x for x in saved.json()["items"] if x["id"] == lid)
    assert (item["own_repair"], item["repair"]) == ("no", "no")
    assert lid in {x["id"] for x in c.get(search_url, params={"cond": "norepair"}).json()["items"]}
    assert c.post(url, json={"own_repair": ""}).status_code == 200
    assert c.get(f"{search_url}/{lid}").json()["repair"] == "yes"


def test_own_address_point_and_manual_override(env):
    from app import geocode

    c, conn, _ = env
    _login(c, conn)
    _verify(c, conn)
    conn.execute("""INSERT INTO osm_addr(street_key, street, house_key, city, lat, lon) VALUES
                    ('евгении жигуленко','Евгении Жигуленко','11к7','',45.1,38.98),
                    ('евгении жигуленко','Евгении Жигуленко','11к9','',45.11,38.99)""")
    db.set_state(conn, "osm_addr_ts", "agent-address-test")
    conn.commit()
    address = {"street": "ул. Евгении Жигуленко", "house": "11, корп. 7"}
    lookup = "/api/listings/address-point"
    assert c.get(lookup, params=address).json()["point"] == {"lat": 45.1, "lon": 38.98}
    assert c.get(lookup, params={**address, "house": "11 к8"}).json()["point"] is None
    created = c.post("/api/agent/listings", json={**address, "type": "flat", "price": "5", "locate_address": True})
    assert created.status_code == 200, created.text
    lid = created.json()["id"]

    def row():
        return conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()

    first = row()
    assert (first["lat"], first["lon"], first["geo_src"]) == (45.1, 38.98, "osm-house")
    url = f"/api/agent/listings/{lid}"
    assert c.post(url, json={"house": "11 к9", "locate_address": True}).status_code == 200
    assert row()["lat"] == 45.11
    stale = row()
    assert c.post(url, json={"lat": 45.102, "lon": 38.985, "locate_address": True}).status_code == 200
    assert c.post(url, json={"house": "11 к7", "locate_address": True}).status_code == 200
    assert (row()["lat"], row()["lon"], row()["geo_src"]) == (45.102, 38.985, "agent")
    assert not geocode.store_automatic_point(conn, stale, (45.11, 38.99, "ok", "osm-house"))
    conn.rollback()


def test_own_hot_badge_uses_market_price_and_owner_setting(env, monkeypatch):
    from app import hooks

    c, conn, _ = env
    _login(c, conn)
    _verify(c, conn)
    market = {("sale", "d", "ФМР", 1): (100_000, 15)}
    monkeypatch.setattr(hooks, "market", lambda _conn: market)
    vals = {"type": "flat", "deal": "sale", "rooms": "1", "area": "50", "district": "ФМР",
            "price": "4", "hot_enabled": True}

    preview = c.post("/api/listings/hot-preview", json=vals)
    assert preview.json() == {"hot": "market", "market_diff": -20, "market_n": 15}
    published = c.post("/api/agent/listings", json=vals)
    assert published.status_code == 200, published.text
    lid = published.json()["id"]
    assert next(it for it in published.json()["items"] if it["id"] == lid)["hot"] == "market"
    assert c.get(f"/api/listings/{lid}").json()["hot"] == "market"
    assert lid in {it["id"] for it in c.get("/api/listings?hot=1").json()["items"] if it["hot"] == "market"}

    assert c.post(f"/api/agent/listings/{lid}", json={"hot_enabled": False}).json()["ok"]
    assert c.get(f"/api/listings/{lid}").json()["hot"] is None
    assert lid not in {it["id"] for it in c.get("/api/listings?hot=1").json()["items"]}
    assert c.post(f"/api/agent/listings/{lid}", json={"price": "5", "hot_enabled": True, "market_diff": -20}).json()["ok"]
    assert c.get(f"/api/listings/{lid}").json()["hot"] is None

    market[("sale", "d", "ФМР", 1)] = (100_000, 14)
    dropped = c.post("/api/listings/hot-preview", json={**vals, "id": lid, "price": "4,4"})
    assert dropped.json() == {"hot": "drop", "market_diff": None, "market_n": None}
    assert c.post(f"/api/agent/listings/{lid}", json={"price": "4,4"}).json()["ok"]
    assert lid in {it["id"] for it in c.get("/api/listings?hot=1").json()["items"] if it["hot"] == "drop"}
    assert conn.execute("SELECT prev_price FROM listings WHERE id=?", (lid,)).fetchone()[0] == 5_000_000


def test_own_listing_expires_if_ignored(env):
    c, conn, _ = env
    _login(c, conn)
    _verify(c, conn)
    lid = c.post("/api/agent/listings", json={"type": "land", "price": "900000", "land": "6", "district": "ФМР"}).json()["id"]
    conn.execute("UPDATE listings SET expires_at = ?, confirm_sent = ? WHERE id = ?",
                 (int(time.time()) - 1, int(time.time()) - 3 * 86400, lid))
    conn.commit()
    assert agent.expire_own(conn)["expired"] == 1


def test_admin_reverts_edit(env, monkeypatch):
    c, conn, lid = env
    _login(c, conn)
    _verify(c, conn)
    c.post(f"/api/agent/listings/{lid}", json={"price": 6})
    conn.execute("UPDATE users SET is_admin = 1")
    conn.commit()
    edits = c.get("/api/admin/edits?who=all").json()["items"]
    eid = next(e["id"] for e in edits if e["field"] == "price")
    assert c.post("/api/admin/edits", json={"id": eid}).json()["ok"]
    assert conn.execute("SELECT price FROM listings WHERE id = ?", (lid,)).fetchone()[0] == 7_500_000


def test_own_actuality_reminders_10_5_2_1(env):
    """Свой объект живёт 20 дней; «ещё актуален?» — за 10, 5, 2 и 1 день до конца, каждое по одному разу."""
    from app import notices
    c, conn, _ = env
    u = _login(c, conn)
    _verify(c, conn)
    lid = c.post("/api/agent/listings", json={"type": "land", "price": "900000", "land": "6", "district": "ФМР"}).json()["id"]
    now = int(time.time())
    own = lambda: [n for n in notices.items(conn, u["id"]) if n["kind"] == "own"]  # noqa: E731
    assert agent.expire_own(conn)["asked"] == 0 and not own()            # 20 дней впереди — рано
    for days, total in ((10, 1), (9, 1), (5, 2), (2, 3), (1, 4)):
        conn.execute("UPDATE listings SET expires_at = ? WHERE id = ?", (now + days * 86400 - 60, lid))
        conn.commit()
        agent.expire_own(conn)
        assert len(own()) == total, days
    assert len(own()[0]["actions"]) == 2
    # продлили — напоминания начнутся заново
    c.get(f"/agent/confirm?l={lid}&a=yes&t={agent.confirm_token(lid, 'yes')}")
    assert conn.execute("SELECT confirm_stage FROM listings WHERE id = ?", (lid,)).fetchone()[0] is None


def test_own_listing_needs_place(env):
    c, conn, _ = env
    _login(c, conn)
    _verify(c, conn)
    r = c.post("/api/agent/listings", json={"type": "flat", "price": "5"})
    assert r.status_code == 400 and "район" in r.json()["detail"]


def test_referral_bonus_7_days(env, monkeypatch):
    """16.11 (Артём: «верни бонус +7 дней»): коллега пришёл по ссылке и подтвердил номер — пригласившему +7 дней, один раз."""
    c, conn, _ = env
    inviter = _login(c, conn, email="boss@example.ru")
    code = c.get("/api/me").json()["me"]["ref"]["code"]
    before = accounts.get_user(conn, inviter["id"])["paid_until"]
    c.cookies.clear()
    c.get(f"/?ref={code}")                       # пришёл по ссылке, но cookie не разрешил — не запоминаем
    assert c.cookies.get("ref") is None
    c.post("/api/c/consent", json={"choice": "all", "ref": code})   # «Принять все» — приглашение запомнили
    assert c.cookies.get("ref") == code
    monkeypatch.setattr(accounts, "check_email_code", lambda *a: (True, ""))   # вход по почте без письма
    c.post("/api/auth/email/verify", json={"consent": True, "terms": True, "agent": True, "email": "new@example.ru", "code": "1"})
    new = conn.execute("SELECT * FROM users WHERE email = 'new@example.ru'").fetchone()
    assert new["referred_by"] == inviter["id"]
    server._hits.clear()   # лимит «подтверждений в час» общий для всех тестов
    _verify(c, conn, phone="+7 918 222-33-44", sender="79182223344")   # подтвердил номер — пригласившему +7 дней
    after = accounts.get_user(conn, inviter["id"])["paid_until"]
    assert after - max(before, int(time.time())) >= 7 * 86400 - 60
    assert c.get("/api/me").json()["me"]["ref"] is not None
    notes = conn.execute("SELECT title FROM notices WHERE user_id = ? AND title LIKE '+7 дней%'", (inviter["id"],)).fetchall()
    assert len(notes) == 1
    assert accounts.reward_referrer(conn, new["id"]) is False   # второй раз за того же коллегу — нет


def test_referral_bonus_once_per_phone():
    """Тот же номер с другой почты (накрутка) бонуса больше не даёт; без подтверждённого номера — тоже."""
    conn = db.connect(":memory:")
    now = int(time.time())
    ids = []
    for e in ("boss@x.ru", "a@x.ru", "b@x.ru", "c@x.ru"):
        ids.append(conn.execute("INSERT INTO users (email, created, last_seen) VALUES (?,?,?)", (e, now, now)).lastrowid)
    boss, a, b, c2 = ids
    conn.execute("UPDATE users SET referred_by = ? WHERE id IN (?,?,?)", (boss, a, b, c2))
    conn.execute("INSERT INTO agent_phones (phone, user_id, verified_at) VALUES ('+79180000001', ?, ?)", (boss, now))
    conn.execute("INSERT INTO agent_phones (phone, user_id, verified_at) VALUES ('+79182223344', ?, ?)", (a, now))
    conn.commit()
    assert accounts.reward_referrer(conn, a) is True
    conn.execute("DELETE FROM agent_phones WHERE user_id = ?", (a,))          # номер «переехал» на другой аккаунт
    conn.execute("INSERT INTO agent_phones (phone, user_id, verified_at) VALUES ('+79182223344', ?, ?)", (b, now))
    conn.commit()
    assert accounts.reward_referrer(conn, b) is False                          # тот же номер — второй раз нет
    assert accounts.reward_referrer(conn, c2) is False                         # без подтверждённого номера — нет


def test_admin_phone_base(env):
    c, conn, lid = env
    u = _login(c, conn)
    conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (u["id"],))
    conn.commit()
    lst = c.get("/api/admin/phones").json()["items"]
    assert lst and lst[0]["phone"] == "+79181112233"
    d = c.get("/api/admin/phones?phone=89181112233").json()
    assert d["phone"] == "+79181112233" and d["listings"][0]["id"] == lid and d["banned"] is False
    r = c.post(f"/api/admin/listings/{lid}/action", json={"action": "price", "price": "6,9"})
    assert r.status_code == 200 and conn.execute("SELECT price FROM listings WHERE id = ?", (lid,)).fetchone()[0] == 6_900_000


def test_describe_uses_only_facts_and_strips_phones(monkeypatch):
    """«Написать красиво»: в запрос к нейросети уходят параметры объекта, телефоны из ответа вырезаются."""
    from app import config, llm
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "x")
    seen = {}

    def fake(system, user, **kw):
        seen["user"] = user
        return "2-к квартира в ЖК Свобода\n— 58 м², 5/16 этаж\nЗвоните: 8 918 111-22-33"

    monkeypatch.setattr(llm, "ask_text", fake)
    text, why = agent.describe({"type": "flat", "deal": "sale", "rooms": "2", "area": "58", "floor": "5", "floors": "16",
                                "complex": "Свобода", "price": "6,5", "description": "Тел 89181112233, хороший ремонт"})
    assert why == "ok" and "ЖК: Свобода" in seen["user"] and "Площадь: 58 м²" in seen["user"]
    assert "89181112233" not in seen["user"] and "111-22-33" not in text
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    assert agent.describe({"type": "flat"})[0] is None


def test_verify_by_call(env, monkeypatch):
    """17.10: подтверждение звонком (SMS.ru callcheck) — основной способ: позвонил со своего номера → номер подтверждён."""
    from app import callcheck, config
    c, conn, _ = env
    _login(c, conn, email="caller@example.ru")
    monkeypatch.setattr(config, "SMSRU_API_ID", "test")
    state = {"st": "400"}
    def fake(path, **p):
        if path == "add":
            assert p["phone"] == "79181234567"
            return {"status": "OK", "check_id": "777-1", "call_phone": "78005008275", "call_phone_pretty": "+7 (800) 500-8275"}
        return {"status": "OK", "check_status": state["st"]}
    monkeypatch.setattr(callcheck, "_get", fake)
    assert "call" in c.get("/api/agent").json()["verify_methods"]
    r = c.post("/api/agent/verify", json={"phone": "8 918 123-45-67", "method": "call"}).json()
    assert r["call_phone"] == "+78005008275" and r["method"] == "call"
    assert c.get("/api/agent/verify?phone=%2B79181234567&method=call").json()["status"] == "pending"
    state["st"] = "401"
    conn.execute("UPDATE phone_codes SET checked_at = NULL")
    conn.commit()
    assert c.get("/api/agent/verify?phone=%2B79181234567&method=call").json()["status"] == "ok"
    assert c.get("/api/agent").json()["phones"] == ["+79181234567"]


def test_always_verified_numbers(env):
    """18.10: номера Артёма/агентства — всегда «Проверенный агент», без подтверждения."""
    from app import ingest, search
    c, conn, _ = env
    mid = ingest.add_message(conn, source="wa", text="2-к квартира 58 м², 7/16 эт., ФМР, ул. Ставропольская 10. 7,5 млн. +7 918 332-60-33",
                             chat_id="c", msg_id="av1")
    lid = ingest.process_message(conn, mid, use_llm=False)["results"][0]["listing_id"]
    assert search.listing_detail(conn, lid, True)["verified"] is True


def test_login_by_phone_call(env, monkeypatch):
    """18.10: вход по номеру — звонок со своего номера; уже подтверждённый номер входит в свой аккаунт (без дублей)."""
    from starlette.testclient import TestClient
    from app import callcheck, config, server
    c, conn, _ = env
    monkeypatch.setattr(config, "SMSRU_API_ID", "test")
    st = {"s": "400"}
    def fake(path, **p):
        if path == "add":
            return {"status": "OK", "check_id": "c-1", "call_phone": "78005008275", "call_phone_pretty": "+7 (800) 500-8275"}
        return {"status": "OK", "check_status": st["s"]}
    monkeypatch.setattr(callcheck, "_get", fake)
    with TestClient(server.app) as g:
        assert g.get("/api/meta").json().get("phone_login") is True
        assert g.post("/api/auth/phone", json={"phone": "+7 918 555-44-33"}).status_code == 400   # без согласия
        r = g.post("/api/auth/phone", json={"phone": "+7 918 555-44-33", "consent": True, "terms": True, "agent": True}).json()
        tid = r["tid"]
        assert g.get(f"/api/auth/phone?tid={tid}").json()["status"] == "pending"
        st["s"] = "401"
        conn.execute("UPDATE phone_codes SET checked_at = NULL"); conn.commit()
        res = g.get(f"/api/auth/phone?tid={tid}").json()
        assert res["status"] == "ok"
        me = g.get("/api/me").json()["me"]
        assert me and g.get("/api/agent").json()["phones"] == ["+79185554433"]
        assert g.get(f"/api/auth/phone?tid={tid}").json()["status"] == "used"   # повторно по той же метке не войти
        uid = me["id"]
    with TestClient(server.app) as g2:   # второй вход тем же номером — тот же аккаунт
        tid = g2.post("/api/auth/phone", json={"phone": "89185554433", "consent": True, "terms": True, "agent": True}).json()["tid"]
        conn.execute("UPDATE phone_codes SET checked_at = NULL"); conn.commit()
        assert g2.get(f"/api/auth/phone?tid={tid}").json()["status"] == "ok"
        assert g2.get("/api/me").json()["me"]["id"] == uid


def test_accounts_merge_by_email_and_phone(env, monkeypatch):
    """18.10: один человек — один аккаунт. Вошёл по номеру (новый аккаунт), привязал почту прежнего аккаунта →
    объединились: избранное, клиенты, подтверждённые номера — в старшем, доступ — самый поздний."""
    from app import accounts, mailer
    c, conn, _ = env
    old = accounts.upsert_email_user(conn, "agent@old.ru")
    conn.execute("UPDATE users SET paid_until = 2000000000 WHERE id = ?", (old["id"],))
    conn.commit()
    accounts.toggle_favorite(conn, old["id"], 5)
    new = accounts.upsert_phone_user(conn, "+79185550001")          # вошёл по номеру — пока другой аккаунт
    assert new["id"] != old["id"]
    c.cookies.set(server.SESSION, accounts.create_session(conn, new["id"]))
    monkeypatch.setattr(mailer, "available", lambda: True)
    sent = {}
    monkeypatch.setattr(mailer, "send_code", lambda to, code: sent.update(code=code) or True)
    assert c.post("/api/account/email", json={"email": "agent@old.ru"}).json()["ok"]
    r = c.post("/api/account/email", json={"email": "agent@old.ru", "code": sent["code"]}).json()
    assert r["merged"] is True and r["me"]["id"] == old["id"]
    me = c.get("/api/me").json()["me"]                               # та же сессия — уже в объединённом аккаунте
    assert me["id"] == old["id"] and me["email"] == "agent@old.ru" and me["phones"] == ["+79185550001"]
    assert 5 in me["favorites"] and me["paid_until"] == 2000000000
    assert accounts.get_user(conn, new["id"]) is None
    # теперь вход по этому номеру ведёт в тот же аккаунт
    assert accounts.upsert_phone_user(conn, "+79185550001")["id"] == old["id"]


def test_signup_checkboxes_apply_to_phone_confirmed_later(env, monkeypatch):
    """25.10: галочки агента в окне входа → номер, подтверждённый потом, сразу с согласием (больше ничего не спрашиваем)."""
    from app import consent
    c, conn, _ = env
    monkeypatch.setattr(accounts, "check_email_code", lambda *a: (True, ""))
    r = c.post("/api/auth/email/verify", json={"consent": True, "terms": True, "agent": True, "email": "ag@example.ru", "code": "1",
                                              "publish": True, "license": True})
    assert r.status_code == 200
    uid = conn.execute("SELECT id FROM users WHERE email = 'ag@example.ru'").fetchone()[0]
    assert consent.signup_choice(conn, uid)["publish"] is True
    server._hits.clear()
    _verify(c, conn, phone="+7 918 333-44-55", sender="79183334455")
    cur = consent.current(conn, "+79183334455")
    assert cur and cur["publish"] == 1 and cur["license"] == 1
    assert c.get("/api/agent/consent").json()["signup"]["license"] is True



def test_third_checkbox_optional_but_saved(env, monkeypatch):
    """25.10 (Артём): третья галочка («Я агент — показывайте мой номер») по желанию; отмеченная — оба согласия в аккаунте."""
    c, conn, _ = env
    monkeypatch.setattr(accounts, "check_email_code", lambda *a: (True, ""))
    r = c.post("/api/auth/email/verify", json={"consent": True, "terms": True, "email": "x2@example.ru", "code": "1"})
    assert r.status_code == 200
    r = c.post("/api/auth/email/verify", json={"consent": True, "terms": True, "agent": True, "email": "x3@example.ru", "code": "1"})
    assert r.status_code == 200
    from app import consent
    uid = conn.execute("SELECT id FROM users WHERE email = 'x3@example.ru'").fetchone()[0]
    ch = consent.signup_choice(conn, uid)
    assert ch["publish"] is True and ch["license"] is True


def test_admin_sees_complainant_phone(env):
    """29.10 (Артём): в жалобах видно, какой номер её подал."""
    c, conn, lid = env
    u = accounts.upsert_phone_user(conn, "+79185557788")
    c.cookies.set(server.SESSION, accounts.create_session(conn, u["id"]))
    assert c.post("/api/complaints", json={"listing_id": lid, "reason": "sold", "text": "продан"}).status_code == 200
    c.cookies.clear()
    r = c.post("/api/complaints", json={"listing_id": lid, "reason": "other", "text": "гость"})   # гость — нельзя (29.10)
    assert r.status_code == 401
    admin = _login(c, conn, email="boss2@example.ru")
    conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (admin["id"],))
    conn.commit()
    items = c.get("/api/admin/complaints").json()["items"]
    mine = next(i for i in items if i["text"] == "продан")
    assert mine["who"]["phones"] == ["+7 918 555-77-88"]
    assert not any(i["text"] == "гость" for i in items)


def test_complaint_never_hides_listing_admin_decides(env):
    """02.11 (Артём): жалоба не снимает, не скрывает и не отправляет объект в архив — решает админ (оставить / снять / вернуть)."""
    c, conn, lid = env
    first_author = _login(c, conn, email="complaint-r1@example.ru", paid=False)
    for reason in ("sold", "wrong"):
        assert c.post("/api/complaints", json={"listing_id": lid, "reason": reason, "text": "x"}).status_code == 200
    second_author = _login(c, conn, email="complaint-r2@example.ru", paid=False)
    for reason in ("my_phone", "other"):
        assert c.post("/api/complaints", json={"listing_id": lid, "reason": reason, "text": "x"}).status_code == 200
    row = conn.execute("SELECT is_active, hidden_reason FROM listings WHERE id = ?", (lid,)).fetchone()
    assert row["is_active"] == 1 and row["hidden_reason"] is None
    c.cookies.clear()
    admin = _login(c, conn, email="boss3@example.ru")
    conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (admin["id"],))
    conn.commit()
    d = c.get("/api/admin/complaints").json()
    assert d["counts"]["new"] == 4 and all(i["listing_state"] == "active" for i in d["items"])
    first = d["items"][0]["id"]
    assert c.post("/api/admin/complaints", json={"id": first, "action": "keep"}).json()["status"] == "kept"
    assert c.post("/api/admin/complaints", json={"id": first, "action": "keep"}).json()["status"] == "kept"
    assert conn.execute("SELECT is_active FROM listings WHERE id = ?", (lid,)).fetchone()[0] == 1
    # снять с сайта — все новые жалобы на объект разобраны; вернуть — объект снова на сайте
    second = c.get("/api/admin/complaints").json()["items"][0]["id"]
    assert c.post("/api/admin/complaints", json={"id": second, "action": "hide"}).json()["listing_active"] is False
    assert c.get("/api/admin/complaints").json()["counts"]["new"] == 0
    assert c.post("/api/admin/complaints", json={"id": second, "action": "hide"}).json()["listing_active"] is False
    for author in (first_author, second_author):
        c.cookies.set(server.SESSION, accounts.create_session(conn, author["id"]))
        inbox = c.get("/api/notices").json()
        assert inbox["access"] is False
        items = [n for n in inbox["items"] if n["kind"] == "feedback"]
        own_ids = {i["id"] for i in d["items"] if i["user_id"] == author["id"]}
        assert len(items) == len(own_ids) == 2
        for i in own_ids:
            notice = next(n for n in items if n["body"].startswith(f"Жалоба №{i} "))
            expected = "Жалоба отклонена" if i == first else "Объект снят по жалобе"
            assert notice["title"] == expected
    c.cookies.set(server.SESSION, accounts.create_session(conn, admin["id"]))
    assert c.post("/api/admin/complaints", json={"id": second, "action": "restore"}).json()["listing_active"] is True
    # в окне объекта админ видит жалобы на него
    assert len(c.get(f"/api/listings/{lid}").json()["complaints"]) == 4


def test_complaint_delete_and_notice_commit_together(env, monkeypatch):
    c, conn, lid = env
    _login(c, conn)
    assert c.post("/api/complaints", json={"listing_id": lid, "reason": "wrong", "text": "Проверьте карточку"}).status_code == 200
    cid = conn.execute("SELECT id FROM complaints").fetchone()[0]

    def fail(*args, **kwargs):
        raise RuntimeError("notice insert failed")

    with monkeypatch.context() as patch:
        patch.setattr(server.notices, "add", fail)
        with pytest.raises(RuntimeError, match="notice insert failed"):
            server.complaint_decide(conn, cid, "delete")
    assert conn.execute("SELECT status FROM complaints WHERE id = ?", (cid,)).fetchone()[0] == "new"
    assert conn.execute("SELECT is_active FROM listings WHERE id = ?", (lid,)).fetchone()[0] == 1
    assert not conn.execute("SELECT 1 FROM banned WHERE listing_id = ?", (lid,)).fetchone()
    assert server.complaint_decide(conn, cid, "delete")["status"] == "deleted"
    assert conn.execute("SELECT title FROM notices WHERE kind = 'feedback'").fetchone()[0] == "Объект удалён по жалобе"


def test_feedback_reaches_admin_complaints(env):
    """16.11 (Артём): идеи и обратная связь из «Поддержки» приходят админу в «Жалобы»; «Сделали» — автору уведомление."""
    c, conn, lid = env
    assert c.post("/api/feedback", json={"kind": "idea", "text": "Хочу фильтр не первый этаж"}).status_code == 401   # гость — нельзя
    u = accounts.upsert_phone_user(conn, "+79185550099")
    c.cookies.set(server.SESSION, accounts.create_session(conn, u["id"]))
    assert c.post("/api/feedback", json={"kind": "idea", "text": "мало"}).status_code == 400   # слишком коротко
    r = c.post("/api/feedback", json={"kind": "hack", "text": "В фильтрах нет «не первый этаж» — добавьте, пожалуйста",
                                      "page": "/ поиск", "call_me": True})
    assert r.status_code == 200
    row = conn.execute("SELECT * FROM complaints WHERE reason LIKE 'feedback:%'").fetchone()
    assert row["reason"] == "feedback:other" and row["listing_id"] is None and row["user_id"] == u["id"]
    assert "Где: / поиск" in row["text"] and "Можно связаться для уточнения: да" in row["text"]
    c.cookies.clear()
    admin = _login(c, conn, email="boss5@example.ru")
    conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (admin["id"],))
    conn.commit()
    d = c.get("/api/admin/complaints?status=feedback").json()
    assert d["counts"]["feedback"] == 1 and len(d["items"]) == 1
    assert d["items"][0]["who"]["phones"] == ["+7 918 555-00-99"]
    endpoint = "/api/admin/complaints"
    assert c.post(endpoint, json={"id": row["id"], "action": "keep"}).json()["status"] == "kept"
    assert not conn.execute("SELECT 1 FROM notices WHERE user_id = ?", (u["id"],)).fetchone()
    assert c.post(endpoint, json={"id": row["id"], "action": "reject"}).json()["status"] == "rejected"
    assert c.post(endpoint, json={"id": row["id"], "action": "reject"}).json()["status"] == "rejected"
    assert c.post(endpoint, json={"id": row["id"], "action": "done"}).json()["status"] == "done"
    n = conn.execute("SELECT title FROM notices WHERE user_id = ? AND kind = 'feedback' ORDER BY id", (u["id"],)).fetchall()
    assert len(n) == 2 and n[0]["title"] == "Обращение отклонено" and "учли" in n[1]["title"]
    assert c.get("/api/admin/complaints").json()["counts"]["feedback"] == 0


def test_admin_edits_filters_and_users_filter(env):
    """02.11: «Правки» — кто правил (агенты / админ / сервис), поиск; «Пользователи» — быстрые фильтры."""
    c, conn, lid = env
    now = int(time.time())
    conn.execute("INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new, src) VALUES (?, 0, ?, 'district', '\"А\"', '\"Б\"', 'перепроверка')", (lid, now))
    conn.commit()
    admin = _login(c, conn, email="boss4@example.ru")
    conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (admin["id"],))
    conn.commit()
    d = c.get("/api/admin/edits?who=service").json()
    assert d["counts"]["service"] == 1 and d["items"][0]["who_kind"] == "service" and d["items"][0]["ts"] == now
    assert c.get("/api/admin/edits?who=agent").json()["total"] == 0
    assert c.get(f"/api/admin/edits?who=all&q={lid}").json()["total"] == 1
    u = c.get("/api/admin/users?f=admin").json()
    assert u["total"] == 1 and u["summary"]["admin"] == 1


def test_agent_fixes_place_admin_sees_and_confirms(env):
    """16.11: агент правит адрес/район объявления из чата → правка защищена, админ видит её в очереди «Поправил агент»;
    жалоба «неверный адрес» → очередь «Жалобы на адрес»; «Сохранить» на /fix закрывает обе."""
    from app import brain, geo
    c, conn, lid = env
    author = _login(c, conn)
    _verify(c, conn)
    d = geo.canonical_district("ФМР")
    r = c.post(f"/api/agent/listings/{lid}", json={"district": "Нет-такого-района"})
    assert r.status_code == 400 and "нет в списке" in r.json()["detail"]
    assert c.post(f"/api/agent/listings/{lid}", json={"district": "фмр", "street": "Красная", "house": "176"}).status_code == 200
    row = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
    assert (row["district"], row["street"], row["house"], row["district_src"]) == (d, "Красная", "176", "agent")
    assert row["admin_fixed"] == 1 and row["agent_fixed"] and json.loads(row["admin_fields"])["district"] == d
    counts = brain.counts(conn)
    assert counts["agent"] == 1 and counts["fixed"] == 0
    # повтор поста из чата правку агента не перебивает
    mid = ingest.add_message(conn, source="wa", text=AD + " Центр", ts=int(time.time()), chat_id="c3", msg_id="m3")
    ingest.process_message(conn, mid, use_llm=False)
    assert conn.execute("SELECT district FROM listings WHERE id = ?", (lid,)).fetchone()[0] == d
    # жалоба «неверный адрес»
    assert c.post("/api/complaints", json={"listing_id": lid, "reason": "address", "text": "Это Юбилейный"}).status_code == 200
    assert brain.counts(conn)["complaint"] == 1 and brain.counts(conn)["agent"] == 0
    admin = accounts.upsert_email_user(conn, "boss@example.ru")
    conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (admin["id"],))
    conn.commit()
    c.cookies.set(server.SESSION, accounts.create_session(conn, admin["id"]))
    it = c.get(f"/api/admin/fix?kind=complaint&id={lid}").json()["item"]
    assert it["complaint"] == "Это Юбилейный" and any("район" in x for x in it["agent_edit"]["changes"])
    assert c.post(f"/api/admin/listings/{lid}/place", json={"district": d, "complex": "Мозаика"}).status_code == 200
    counts = brain.counts(conn)
    assert counts["complaint"] == counts["agent"] == 0 and counts["fixed"] == 1
    assert conn.execute("SELECT status FROM complaints").fetchone()[0] == "done"
    notice = conn.execute("SELECT title, listing_id FROM notices WHERE user_id = ? AND kind = 'feedback'", (author["id"],)).fetchone()
    assert tuple(notice) == ("Жалоба обработана", lid)
