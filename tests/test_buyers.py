"""Запросы покупателей: разбор пожеланий, сохранение из чата, сведение с объектами."""
import time

from app import buyers, ingest


def test_parse_request():
    p = buyers.parse_request("Куплю 1-2к квартиру в ФМР или ЮМР до 6,5 млн, срочно! 89181112233")
    assert p["rooms_mask"] == 0b110 and p["price_max"] == 6_500_000 and p["districts"] == ["ФМР", "ЮМР"]
    assert p["phones"] == ["+79181112233"] and p["deal"] == "sale" and p["type"] == "flat"
    assert buyers.parse_request("Ищу студию или 1к в ЖК Мозаика до 5 млн")["rooms_mask"] == 0b11
    r = buyers.parse_request("Сниму 1к до 30 тыс")
    assert r["deal"] == "rent" and r["price_max"] == 30_000
    assert buyers.parse_request("Запрос: 3к от 8 до 12 млн")["price_min"] == 8_000_000


def test_request_saved_and_matched(conn, add):
    lid = add("2-к квартира 58 м², 7/16 эт., ФМР, ЖК Мозаика. 6,2 млн руб. 89181112233")["results"][0]["listing_id"]
    r = add("Куплю 2к в ФМР до 6,5 млн, наличка. 89184445566")
    assert r["kind"] == "request"
    assert add("Куплю 2к в ФМР до 6,5 млн, наличка. 89184445566")["status"] == "repost"
    row = conn.execute("SELECT * FROM buyer_requests").fetchone()
    assert row["seen_count"] == 2
    o = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone())
    found = buyers.for_listing(conn, o, with_contacts=False)
    assert len(found) == 1 and "phones" not in found[0] and "4445566" not in found[0]["text"]
    assert buyers.for_listing(conn, {**o, "price": 9_000_000}, False) == []   # дороже бюджета
    feed = buyers.feed(conn, True)
    assert feed["total"] == 1 and feed["items"][0]["phones"] == ["+79184445566"]


def test_request_uses_text_phone_before_the_senders_number(conn):
    text = "Куплю 2к в ФМР до 6,5 млн, наличка"
    unlisted = ingest.add_message(conn, source="tg", text=text, sender="79181112233@lid")
    assert ingest.process_message(conn, unlisted, use_llm=False)["kind"] == "request"
    assert buyers.feed(conn, True)["total"] == 0

    with_sender = ingest.add_message(conn, source="wa", text=text, sender="79181112233@c.us", msg_id="with-sender")
    ingest.process_message(conn, with_sender, use_llm=False)
    with_contact = ingest.add_message(conn, source="tg", text=text + ". Звонить 8 (918) 444-55-66",
                                      sender="79181112233")
    ingest.process_message(conn, with_contact, use_llm=False)
    items = buyers.feed(conn, True)["items"]
    assert {tuple(row["phones"]) for row in items} == {("+79181112233",), ("+79184445566",)}


def test_legacy_requests_without_a_contact_do_not_count_or_use_a_page_slot(conn):
    now = int(time.time())
    sql = """INSERT INTO buyer_requests(text, deal, type, phones, first_seen, last_seen)
             VALUES (?, 'sale', 'flat', ?, ?, ?)"""
    old_contact = conn.execute(sql, ("Куплю квартиру, звонить +7 (918) 123-45-67", "[]", now - 2, now - 2)).lastrowid
    no_contact = conn.execute(sql, ("Куплю квартиру, пишите в чат", "[null]", now - 1, now - 1)).lastrowid
    conn.execute(sql, ("Нужна квартира", "bad json", now, now))
    conn.execute(sql, ("Куплю квартиру, звонить +7 (918) 888-88-88", "[]", now, now))
    conn.execute("INSERT INTO banned(kind,key,ts) VALUES ('phone','+79188888888',?)", (now,))

    feed = buyers.feed(conn, True, first=no_contact, size=1)
    assert feed["total"] == feed["new_24h"] == feed["pages"] == 1
    assert [(r["id"], r["phones"], r["pinned"]) for r in feed["items"]] == [(old_contact, ["+79181234567"], False)]
    summary = buyers.summary(conn, None)
    assert summary["total"] == 1 and summary["latest"][0]["phones_count"] == 1
    assert "+7" not in summary["latest"][0]["text"]


def _user(conn, email):
    return conn.execute("INSERT INTO users (email, created) VALUES (?, 0)", (email,)).lastrowid


def test_agent_publishes_request_and_owner_notified(conn, add):
    """19.10: агент публикует запрос клиента → подтверждённый агент с подходящим объектом получает «под ваш объект есть покупатель»."""
    from app import clients
    lid = add("2-к квартира 58 м², 7/16 эт., ФМР, ЖК Мозаика. 6,2 млн руб. 89181112233")["results"][0]["listing_id"]
    owner, buyer_agent = _user(conn, "own@x.ru"), _user(conn, "agent@x.ru")
    conn.execute("INSERT INTO agent_phones (phone, user_id, verified_at) VALUES ('+79181112233', ?, 0)", (owner,))
    cid = clients.save(conn, buyer_agent, {"name": "Анна Иванова", "phone": "+79990001122", "kind": "buyer",
                                           "rooms": [2], "districts": ["ФМР"], "budget_max": "6,5"})["client"]["id"]
    c = clients.detail(conn, buyer_agent, cid)["client"]
    assert buyers.publish(conn, buyer_agent, c).get("need_verify")       # без подтверждённого номера — нельзя
    conn.execute("INSERT INTO agent_phones (phone, user_id, verified_at) VALUES ('+79185550000', ?, 0)", (buyer_agent,))
    res = buyers.publish(conn, buyer_agent, c, "Срочно, наличные. Звонить 89997776655")
    assert res["ok"] and "Анна" not in res["text"] and "99900" not in res["text"] and "7776655" not in res["text"]
    assert "ФМР" in res["text"] and "2 комн." in res["text"]
    assert buyers.publish(conn, buyer_agent, c)["id"] == res["id"]       # повтор — тот же запрос, продлён
    assert buyers.notify_matches(conn) == 1
    n = conn.execute("SELECT * FROM notices WHERE user_id = ? AND kind = 'buyer'", (owner,)).fetchone()
    assert n["listing_id"] == lid and "покупатель" in n["title"]
    assert not conn.execute("SELECT 1 FROM notices WHERE user_id = ? AND kind = 'buyer'", (buyer_agent,)).fetchone()
    assert buyers.notify_matches(conn) == 0                              # второй раз не шлём
    feed = buyers.feed(conn, True)
    item = [i for i in feed["items"] if i["source"] == "agent"][0]
    assert item["phones"] == ["+79185550000"]                            # контакт — агента, не клиента
    assert buyers.published(conn, buyer_agent, cid)
    assert buyers.unpublish(conn, buyer_agent, cid) and buyers.published(conn, buyer_agent, cid) is None
    seller = clients.save(conn, buyer_agent, {"name": "Пётр", "kind": "seller"})["client"]["id"]
    assert "error" in buyers.publish(conn, buyer_agent, clients.detail(conn, buyer_agent, seller)["client"])


def test_listings_with_po_zaprosu_are_not_requests():
    """19.10 (Артём): «сейф / прайс по запросу», портянки объектов, «продам» — объявления, а не запросы покупателей."""
    from app import rules
    yes = ["Куплю 2к в ФМР до 6,5 млн, наличка. 89184445566", "Запрос! 1к ЮМР до 5 млн", "Есть клиент на 2к в центре до 8 млн",
           "Запросы: 1) 2к до 5 млн 2) 1к ФМР до 4 млн", "Запрос: 2к 50-60 м2, 3-9 этаж, ФМР, до 7 млн", "Нужна 2к в аренду ФМР до 40 тыс"]
    no = ["Продам 2к 50 м2 3/9 эт ФМР 6,5 млн. Сейф по запросу",
          "1к 38 м2 5/9 эт ЖК Самолёт 4,5 млн\n\n2к 55 м2 7/16 эт ФМР 7 млн\n\nСейф, прайс по запросу",
          "Квартира 40 м2, 3/9. Цена по вашему запросу. Подберу под любой запрос",
          "Студия 25 м2 2/5 эт Гидрострой. Прайс - по запросу. Ищу покупателя", "Сдам 1к, 30 тыс + КУ. Запрос на фото в лс"]
    assert all(rules.is_buyer_request(t) for t in yes), [t for t in yes if not rules.is_buyer_request(t)]
    assert not any(rules.is_buyer_request(t) for t in no), [t for t in no if rules.is_buyer_request(t)]
