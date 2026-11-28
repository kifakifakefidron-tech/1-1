import json

from app import config, dup_learning, dupreview, llm, offers, rules


def card(conn, street, house, *, price=4_500_000, unit="м²", text_house=None):
    amount = f"{price:,}".replace(",", " ")
    text = (f"{street}, {text_house or house}\n"
            f"2-комнатная квартира 54,8{unit}, этаж 5 из 10.\n"
            "Отдельная гардеробная справа от входа, окна во двор, остаётся мебель и техника.\n"
            f"Цена {amount} ₽")
    return conn.execute("""INSERT INTO listings(type,deal,rooms,area,floor,floors,street,house,price,
            title,fragment,phones,first_seen,last_seen) VALUES ('flat','sale',2,54.8,5,10,?,?,?,
            'Квартира',?,'["+79000000001"]',10,20)""", (street, house, price, text)).lastrowid


def pair(conn, a, b, *, returned=None):
    return conn.execute("""INSERT INTO dup_pairs(a,b,kind,score,created_at,returned_decision_at)
                           VALUES (?,?,'agent',1,1,?)""", (a, b, returned)).lastrowid


def test_notation_matches_across_streets_but_keeps_corpus_number(conn):
    for street in ("Евгении Жигуленко", "Маяковского"):
        a = card(conn, street, "11 к7")
        b = card(conn, street, "11, корп. 7", unit=" м2")
        other = card(conn, street, "11, корпус 8", unit=" м2")
        pid = pair(conn, a, b)
        different = pair(conn, a, other)
        comparison = {item["id"]: item for item in dupreview.pairs(conn)["pairs"]}
        assert comparison[pid]["same_address"] and comparison[pid]["same_text_notation"]
        assert not comparison[different]["same_address"] and not comparison[different]["same_text_notation"]
        assert offers.identity_conflict(dupreview._card(conn, a), dupreview._card(conn, other))
        assert dupreview.resolve_exact_repeats(conn, limit=-1, budget_s=None)["merged"] == 1
        assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (pid,)).fetchone()[0] == "repeat"
    assert rules.comparison_notation("Секция 2 к 7. Площадь 55,2м²") == "Секция 2 к 7. Площадь 55,2 м2"


def test_confirmed_price_gap_excludes_open_pairs_and_blocks_stale_actions(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    a = card(conn, "Домбайская", "59")
    b = card(conn, "Домбайская", "59", price=4_900_000)
    c = card(conn, "Домбайская", "59", price=4_899_999)
    excluded = pair(conn, a, b)
    eligible = pair(conn, a, c)
    data = dupreview.pairs(conn)
    assert data["price_excluded"] == 1 and [p["id"] for p in data["pairs"]] == [eligible]
    assert dupreview.ask_ai(conn, excluded)["stale"]
    assert dupreview.decide(conn, excluded, "repeat", user_id=1, keep_id=a)["stale"]
    assert dupreview._auto_review_ids(conn, 10) == [eligible]
    assert dupreview._exact_repeat_rows(conn, conn.execute("SELECT * FROM dup_pairs WHERE id=?", (excluded,)).fetchone()) is None
    conn.execute("UPDATE listings SET price_doubt=1 WHERE id=?", (b,))
    assert dupreview.open_count(conn) == 2


def test_approval_and_correction_teach_similar_pairs_without_street_tie(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    requested = []

    def model(system, payload, max_tokens):
        requested.append(json.loads(payload))
        return {"object": "same", "agent": "same", "confidence": 0.96}

    monkeypatch.setattr(llm, "ask_json", model)
    for i, street in enumerate(("Евгении Жигуленко", "Маяковского", "Домбайская")):
        a = card(conn, street, "11 к7")
        b = card(conn, street, "11, корп. 7", unit=" м2")
        pid = pair(conn, a, b)
        assert dupreview.ask_ai(conn, pid)["ai"]["verdict"] == "repeat"
        if i == 0:
            result = dupreview.decide(conn, pid, "repeat", user_id=7, keep_id=b, ai_feedback="accepted",
                                     lesson=dup_learning.lesson("Сокращения корпуса равнозначны при том же номере.", "address", True))
        elif i == 1:
            result = dupreview.decide(conn, pid, "diff", user_id=7, ai_feedback="rejected", seen_verdict="repeat",
                                     lesson=dup_learning.lesson("Это особый частный случай.", "", False))
        else:
            continue
        assert result["ok"]
    assert "похожие ручные решения" not in requested[0]
    for context in requested[1:]:
        notes = [example.get("пояснение") for example in context["похожие ручные решения"]]
        assert notes == ["Сокращения корпуса равнозначны при том же номере."]
    saved = [p["feedback"] for p in dupreview.pairs(conn, "done")["pairs"]]
    assert sorted(saved) == ["accepted", "rejected"]


def test_worker_waits_for_all_labels_and_then_uses_every_second_slot(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    for k, label in enumerate(dup_learning.LABELS, 1):
        n = 299 if label == "diff" else 300
        conn.executemany("""INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id)
                           VALUES (?,?,'agent',?,1,7)""", ((k * 10000, j + k * 10000 + 1, label) for j in range(n)))
    pending = [pair(conn, card(conn, f"Улица {i}", "59"), card(conn, f"Улица {i}", "59"), returned=1 if i == 4 else None)
               for i in range(5)]
    calls = []

    def model(system, payload, max_tokens):
        calls.append(json.loads(payload))
        return {"object": "same", "agent": "same", "confidence": 0.90 if len(calls) == 1 else 0.89}

    monkeypatch.setattr(llm, "ask_json", model)
    assert dupreview.auto_review(conn, learned=True) == {}
    assert not calls and not dup_learning.progress(conn)["ready"]
    conn.execute("INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id) VALUES (99000,99001,'agent','diff',1,7)")
    assert dup_learning.progress(conn)["ready"]
    assert dupreview.auto_review(conn, limit=1, learned=True)["applied"] == 1
    assert dupreview.auto_review(conn, limit=1, learned=True)["manual"] == 1
    assert dupreview.auto_review(conn, learned=True) == {}
    rows = conn.execute("""SELECT status,learning_slot,ai FROM dup_pairs WHERE id IN (?,?,?,?,?) ORDER BY id""", pending).fetchall()
    assert [tuple(r)[:2] for r in rows] == [("open", 0), ("repeat", 2), ("open", 0), ("open", 2), ("open", None)]
    assert "ниже 90%" in json.loads(rows[3]["ai"])["manual_reason"]
