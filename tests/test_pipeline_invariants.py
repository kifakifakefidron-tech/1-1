import json
import sqlite3
import time

from app import config, db, dupreview, feed, ingest, llm, media, offers, properties, region, search, stats, wappi, worker


AD = "2-к квартира 54 м², 8/24 этаж, ул. Домбайская 59. Цена 6 800 000 руб. Звонить +79181234567."
NOW = int(time.time())


def _listing(conn, phone, *, floor=8, price=6800000, ts=NOW):
    return conn.execute("""INSERT INTO listings(type,deal,rooms,room_kind,area,floor,floors,street,house,
        complex,district,price,title,first_seen,last_seen,description_ts,phones,lat,lon,geo_status)
        VALUES ('flat','sale',2,'classic',54,?,24,'Домбайская','59','Свобода','Губернский',?,
                 'Двухкомнатная квартира',?,?,?,?,45.1,39.1,'manual')""",
        (floor, price, ts, ts, ts, json.dumps([phone]))).lastrowid


def _decision(conn, a, b, *, status="open", user=None, ai=None):
    return conn.execute("""INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id,ai)
        VALUES (?,?,'offer_review',?,?,?,?)""", (*sorted((a,b)), status, NOW, user, ai)).lastrowid


def test_chat_cursor_does_not_skip_unavailable_group(conn, monkeypatch):
    failure = {"active": True}
    visited = []
    monkeypatch.setattr(config, "WAPPI_TOKENS", {"tg": "test"})
    monkeypatch.setattr(wappi, "CHATS_PAGE", 2)
    monkeypatch.setattr(wappi.time, "sleep", lambda _: None)
    db.set_state(conn, "wappi_cursor:tg:test", str(NOW - 1200))

    def call(profile, path, params, token, chat=None):
        if path.endswith("/chats/get"):
            if not params["offset"]:
                return {"dialogs": [{"id": "old", "isGroup": True, "last_timestamp": NOW - 1800},
                                    {"id": "busy", "isGroup": True, "last_timestamp": NOW}]}
            return {"dialogs": [{"id": "delayed", "isGroup": True, "last_timestamp": NOW - 900}]}
        visited.append(chat)
        if chat == "delayed" and failure["active"]:
            return None
        return {"messages": [{"id": "345", "time": NOW if chat == "busy" else NOW - 900, "body": AD}]}

    monkeypatch.setattr(wappi, "_call", call)
    assert wappi.poll_profile(conn, "tg:test") == 1
    assert visited == ["busy", "delayed"]
    assert db.get_state(conn, "wappi_cursor:tg:test") == str(NOW)
    failure["active"] = False
    assert wappi.poll_profile(conn, "tg:test") == 1
    assert {r[0] for r in conn.execute("SELECT chat_id FROM messages")} == {"busy", "delayed"}
    assert wappi.poll_profile(conn, "tg:test") == 0


def test_wappi_continues_with_other_profiles_if_one_write_is_blocked(conn, monkeypatch):
    monkeypatch.setattr(config, "WAPPI_PROFILES", ["tg:left", "max:right"])
    monkeypatch.setattr(config, "WAPPI_TOKENS", {"tg": "test", "max": "test"})
    monkeypatch.setattr(wappi, "errors", {})

    def poll(connection, profile):
        if profile == "tg:left":
            connection.execute("INSERT INTO state VALUES ('uncommitted_cursor','1')")
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        db.set_state(connection, "successful_profile", profile)
        return 2

    monkeypatch.setattr(wappi, "poll_profile", poll)
    assert wappi.poll_all(conn) == 2
    assert set(wappi.errors) == {"tg:left"}
    assert db.get_state(conn, "uncommitted_cursor") is None
    assert db.get_state(conn, "successful_profile") == "max:right"


def test_unchanged_chat_catalog_does_not_start_a_write(conn):
    region.save_chat(conn, "tg", "chat", "Объявления Краснодара", "https://example.test/chats/1")
    conn.commit()
    region.save_chat(conn, "tg", "chat", "Объявления Краснодара")
    assert not conn.in_transaction
    region.save_chat(conn, "tg", "chat", "Объявления Краснодара", "https://example.test/chats/2")
    assert conn.execute("SELECT link FROM chats WHERE chat_id='chat'").fetchone()[0].endswith("/2")


def test_pipeline_reports_completed_profiles_while_another_is_waiting(conn, monkeypatch):
    monkeypatch.setattr(config, "WAPPI_PROFILES", ["wa:all", "tg:groups", "max:groups"])
    monkeypatch.setattr(wappi, "errors", {"max:groups": "temporary"})
    monkeypatch.setattr(wappi, "chat_errors", {"max:groups:one": "unavailable"})
    monkeypatch.setattr(wappi, "poll_active_profile", lambda _, profile: 4 if profile == "wa:all" else 0)
    assert worker._collect_messages(conn, "wa:all")
    assert not worker._collect_messages(conn, "max:groups")
    report = stats.pipeline(conn, NOW)
    wa, tg, max_chat = report["sources"]
    assert wa["last_poll"] > 0 and tg["last_poll"] == 0
    assert max_chat["poll_errors"] == 1
    assert (report["collector_errors"], report["unavailable_chats"]) == (1, 1)


def test_scoped_caption_survives_queue_and_provider_id_collision(conn, monkeypatch):
    media_rows = {}
    for chat in ("left", "right"):
        mid = ingest.add_message(conn, source="tg", profile_id="test", chat_id=chat, msg_id="7",
                                 text=AD if chat == "left" else AD.replace("59.", "61."), ts=NOW-7200)
        assert mid is not None
        media.remember(conn, "tg", "test", chat, None, "7", NOW-7200)
        row = conn.execute("SELECT * FROM chat_media WHERE chat_id=?", (chat,)).fetchone()
        assert db.provider_message_id(row["msg_id"]) == "7"
        assert media._listing_for(conn, row) == ("wait", None)
        listing = ingest.process_message(conn, mid, use_llm=False)["results"][0]["listing_id"]
        assert listing > 0 and media._listing_for(conn, row) == ("ok", listing)
        media_rows[chat] = row
    params = {}
    monkeypatch.setattr(config, "WAPPI_TOKENS", {"tg": "test"})
    monkeypatch.setattr(wappi, "_call", lambda _, path, values, token: params.update(values) or {})
    media._download(media_rows["right"])
    assert params["message_id"] == "7" and params["recipient"] == "right"


def test_wappi_records_a_newer_revision_without_overwriting_the_original(conn):
    original = {"id": "7", "timestamp": NOW-30, "body": AD}
    edit = {**original, "edit_date": NOW, "body": AD.replace("6 800 000", "6 700 000")}
    assert wappi._store(conn, "tg", "test", original, chat_id="c", group=True)[0]
    assert wappi._store(conn, "tg", "test", edit, chat_id="c", group=True)[0]
    assert not wappi._store(conn, "tg", "test", edit, chat_id="c", group=True)[0]
    assert not wappi._store(conn, "tg", "test", original, chat_id="c", group=True)[0]
    a, b = conn.execute("SELECT id,msg_id,revision_of,text,ts FROM messages ORDER BY id").fetchall()
    assert b["revision_of"] == a["id"] and db.provider_message_id(b["msg_id"]) == a["msg_id"]
    assert a["text"] == original["body"] and b["text"] == edit["body"] and b["ts"] == NOW


def test_photo_with_a_multi_listing_caption_requires_unambiguous_object(conn):
    mid = ingest.add_message(conn, source="tg", profile_id="t", chat_id="c", msg_id="p", text=AD)
    listing = ingest.process_message(conn, mid, use_llm=False)["results"][0]["listing_id"]
    assert listing
    conn.execute("UPDATE messages SET objects=2 WHERE id=?", (mid,))
    media.remember(conn, "tg", "t", "c", None, "p", NOW)
    assert media._listing_for(conn, conn.execute("SELECT * FROM chat_media").fetchone()) == ("skip", None)


def test_pipeline_keeps_a_common_footer_and_distinguishes_object_counts(conn):
    text = (
        "Продаю квартиры в ЖК Мозаика:\n\n"
        "1-к 38 м², 5/16 эт. — 4,2 млн руб.\n\n"
        "2-к 56 м², 9/16 эт. — 6,1 млн руб.\n\n"
        "3-к 80 м², 12/16 эт. — 8,9 млн руб.\n\n"
        "Тел. 8 918 123-45-67"
    )
    mid = ingest.add_message(conn, source="tg", chat_id="source", text=text)
    result = ingest.process_message(conn, mid, use_llm=False)
    assert [r["match"] for r in result["results"]] == ["new", "new", "new"]
    telegram = next(r for r in stats.pipeline(conn, NOW+5)["sources"] if r["source"] == "tg")
    assert (telegram["received"], telegram["done"], telegram["matched"], telegram["without_contact"]) == (1,1,3,0)


def test_worker_reserves_a_turn_for_old_messages(conn, monkeypatch):
    oldest = ingest.add_message(conn, source="max", text=AD, ts=NOW-3600)
    recent = [ingest.add_message(conn, source="tg", text=AD, msg_id=str(i), ts=NOW-i) for i in range(12)]
    order = []
    monkeypatch.setattr(ingest, "process_message", lambda conn, mid, **kwargs: order.append(mid))
    assert ingest.process_pending(conn, limit=5, catch_up=True, now=NOW) == 5
    assert order == recent[:4] + [oldest]


def test_pipeline_counts_recent_outcomes_and_the_entire_pending_queue(conn):
    for source, status, kind, ts in (
        ("tg", "skipped", "nonlisting", NOW), ("max", "skipped", "nonlisting", NOW - 60),
        ("max", "skipped", None, NOW - 60), ("wa", "skipped", None, NOW - 90000),
        ("wa", "error", None, NOW - 120), ("wa", "new", None, NOW - 90000),
    ):
        mid = ingest.add_message(conn, source=source, text=AD, ts=ts)
        conn.execute("UPDATE messages SET status=?,kind=? WHERE id=?", (status, kind, mid))
    result = stats.pipeline(conn, NOW)
    assert result["skipped"] == {"nonlisting": 2, "other": 1}
    wa, tg, max_chat = result["sources"]
    assert (wa["received"], wa["errors"], wa["rejected"], wa["waiting"], wa["oldest_minutes"]) == (1, 1, 0, 1, 1500)
    assert (tg["rejected"], max_chat["rejected"]) == (1, 2)


def test_empty_and_truncated_feed_keep_the_last_good_snapshot(conn):
    def snapshot(n):
        rows = [f'<offer id="{i}"><price>6200000</price><description>Новостройка</description></offer>' for i in range(n)]
        return ("<yml_catalog><shop><offers>" + "".join(rows) + "</offers></shop></yml_catalog>").encode()

    assert feed.sync(conn, snapshot(20), NOW)["added"] == 20
    assert feed.sync(conn, snapshot(0), NOW+10)["hidden"] == 0
    assert db.get_state(conn, "feed_synced") == str(NOW)
    assert feed.sync(conn, snapshot(5), NOW+20)["deferred"]["incoming"] == 5
    assert feed.sync(conn, snapshot(5), NOW+1840)["hidden"] == 15
    assert not db.get_state(conn, "feed_snapshot_guard:feed:")


def test_trusted_link_respects_transitive_manual_negative_decision(conn):
    a, b, c = (_listing(conn, f"+7918123456{i}") for i in range(3))
    _decision(conn, a, b, status="market", user=1)
    _decision(conn, a, c, status="diff", user=1)
    _decision(conn, b, c, status="market", user=0, ai='{"confidence":0.95,"trusted":true,"applied":true}')
    groups = offers.groups(conn)
    assert {row["id"] for row in groups[a]} == {a,b}
    assert c not in groups


def test_background_keeps_both_agents_even_when_model_says_merge(conn, monkeypatch):
    a = _listing(conn, "+79181234561")
    b = _listing(conn, "+79181234562", price=6900000)
    pid = _decision(conn, a, b)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {"object": "same", "agent": "same", "confidence": .91})
    result = dupreview.review_ai(conn, pid, learned=True, interactive=True)
    assert result["applied"] and result["status"] == "market"
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE is_active=1").fetchone()[0] == 2


def test_ai_queue_does_not_reserve_a_pair_closed_after_candidate_selection(conn, monkeypatch):
    a = _listing(conn, "+79181234561")
    b = _listing(conn, "+79181234562")
    pid = _decision(conn, a, b)
    original = dupreview._write_review

    def close_before_reservation(connection, operation, **kwargs):
        with connection:
            connection.execute("UPDATE dup_pairs SET status='diff',user_id=5 WHERE id=?", (pid,))
        return original(connection, operation, **kwargs)

    monkeypatch.setattr(dupreview, "_write_review", close_before_reservation)
    assert dupreview._learned_review_ids(conn, 20) == []
    row = conn.execute("SELECT status,learning_slot FROM dup_pairs WHERE id=?", (pid,)).fetchone()
    assert tuple(row) == ("diff", None)


def test_protected_versions_keep_source_and_show_the_latest_publication(conn, monkeypatch):
    older = _listing(conn, "+79181234561", price=7000000, ts=NOW-240)
    latest = _listing(conn, "+79181234561", price=6800000, ts=NOW-120)
    conn.execute("UPDATE listings SET price_fixed=1,last_seen=? WHERE id=?", (NOW, older))
    pid = _decision(conn, older, latest)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {"object": "same", "agent": "same", "confidence": .9})
    assert dupreview.review_ai(conn, pid, learned=True, interactive=True)["keep_id"] == latest
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE is_active=1").fetchone()[0] == 2
    result = search.search(conn, search.Query(), NOW, False, group_offers=True)
    assert (result["total"], result["offer_total"]) == (1,1)
    assert result["items"][0]["id"] == latest and result["items"][0]["price"] == 6800000


def test_property_identity_survives_new_agent_and_restores_after_split(conn):
    a = _listing(conn, "+79181234561")
    b = _listing(conn, "+79181234562", price=7000000)
    properties.refresh(conn, force=True)
    original = properties.ids_for(conn, [a,b])
    assert len(set(original.values())) == 2
    pair = _decision(conn, a, b, status="market", user=1)
    properties.refresh(conn, force=True)
    assert properties.ids_for(conn, [a,b]) == {a: original[a], b: original[a]}
    c = _listing(conn, "+79181234563", price=6900000)
    _decision(conn, a,c, status="market", user=1)
    properties.refresh(conn, force=True)
    assert properties.ids_for(conn, [a,b,c])[c] == original[a]
    conn.execute("UPDATE dup_pairs SET status='split' WHERE id=?", (pair,))
    properties.refresh(conn, force=True)
    assert properties.ids_for(conn, [a,b,c]) == {a: original[a], b: original[b], c: original[a]}


def test_one_property_counts_correctly_across_search_facets_and_map(conn):
    a = _listing(conn, "+79181234561")
    b = _listing(conn, "+79181234562", price=7000000)
    _decision(conn, a,b, status="market", user=1)
    properties.refresh(conn, force=True)
    qr = search.Query()
    result = search.search(conn, qr, NOW, False, group_offers=True)
    mapped = search.map_points(conn, qr, NOW)
    facet = search.facets(conn, qr, NOW)
    assert (result["total"], result["offer_total"], mapped["total"], mapped["offer_total"]) == (1,2,1,2)
    assert len(mapped["points"]) == 1 and mapped["points"][0]["price"] == 6800000
    assert facet["districts"] == [{"name": "Губернский", "n": 1, "offer_n": 2}]
    assert result["items"][0]["property_id"]
    assert search.map_points(conn, search.Query(price_max=6900000), NOW)["offer_total"] == 1


def test_search_by_property_number_follows_merge_and_keeps_visibility(conn):
    a = _listing(conn, "+79181234561")
    b = _listing(conn, "+79181234562", price=7000000)
    other = _listing(conn, "+79181234563", floor=9)
    conn.execute("INSERT INTO listings_fts(rowid,search_text) VALUES (?,'домбайская 59')", (other,))
    conn.execute("UPDATE listings SET deal='rent' WHERE id IN (?,?)", (a, b))
    unassigned = search.search(conn, search.Query(q=f"Объявление №{b}"), NOW, False)
    assert [item["id"] for item in unassigned["items"]] == [b]
    properties.refresh(conn, force=True)
    original = properties.ids_for(conn, [a, b, other])
    _decision(conn, a, b, status="market", user=1)
    properties.refresh(conn, force=True)
    for token in (f"Объект №{original[b]}", str(original[a]), f"#{b}"):
        query = search.Query(q=token, deal="sale", price_max=1)
        results = search.search(conn, query, NOW, False)
        assert (results["total"], results["offer_total"]) == (1, 2)
        assert results["items"][0]["property_id"] == original[a]
        assert search.map_points(conn, query, NOW)["total"] == 1
    conn.execute("UPDATE listings SET is_active=0 WHERE id IN (?,?)", (a, b))
    assert search.search(conn, search.Query(q=str(original[b])), NOW, False)["total"] == 0
    assert search.search(conn, search.Query(q="Домбайская 59"), NOW, False)["total"] == 1
    assert search.search(conn, search.Query(q="59"), NOW, False)["total"] == 1


def test_history_applies_only_confident_positive_verdicts(conn, monkeypatch):
    a,b,c,d = (_listing(conn, f"+7918123456{i}") for i in range(4))
    yes = _decision(conn,a,b,status="history_pending")
    no = _decision(conn,c,d,status="history_pending")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(dupreview,"_model_review", lambda conn,cards,signature,*,pair_id,answers: {
        "verdict": "market", "signature": signature, "confidence": .8 if pair_id == yes else .6
    })
    assert dupreview.review_history(conn) == {"checked": 2, "applied": 1, "skipped": 1}
    assert dict(conn.execute("SELECT id,status FROM dup_pairs")) == {yes: "market", no: "history_skipped"}
    assert dupreview.pairs(conn)["counts"]["open"] == 0
