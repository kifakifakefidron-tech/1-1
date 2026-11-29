import json
import time

from app import accounts, config, db, dedupe, dup_learning, dupreview, llm, offers, rules


def card(conn, street, house, *, price=4_500_000, unit="м²", text_house=None):
    amount = f"{price:,}".replace(",", " ")
    text = (f"{street}, {text_house or house}\n"
            f"2-комнатная квартира 54,8{unit}, этаж 5 из 10.\n"
            "Отдельная гардеробная справа от входа, окна во двор, остаётся мебель и техника.\n"
            f"Цена {amount} ₽")
    return conn.execute("""INSERT INTO listings(type,deal,rooms,area,floor,floors,street,house,price,
            title,fragment,phones,first_seen,last_seen) VALUES ('flat','sale',2,54.8,5,10,?,?,?,
            'Квартира',?,'["+79000000001"]',10,20)""", (street, house, price, text)).lastrowid


def pair(conn, a, b, *, returned=None, user_id=None):
    return conn.execute("""INSERT INTO dup_pairs(a,b,kind,score,created_at,returned_decision_at,user_id)
                           VALUES (?,?,'agent',1,1,?,?)""", (a, b, returned, user_id)).lastrowid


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
    assert data["price_excluded"] == 1 and data["ai_waiting"] == 1 and data["pairs"] == []
    assert dupreview.ask_ai(conn, excluded)["stale"]
    assert dupreview.decide(conn, excluded, "repeat", user_id=1, keep_id=a)["stale"]
    assert dupreview._auto_review_ids(conn, 10) == [eligible]
    assert dupreview._exact_repeat_rows(conn, conn.execute("SELECT * FROM dup_pairs WHERE id=?", (excluded,)).fetchone()) is None
    conn.execute("UPDATE listings SET price_doubt=1 WHERE id=?", (b,))
    assert dupreview.pairs(conn)["ai_waiting"] == 2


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


def test_worker_checks_entire_queue_before_training_milestone(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    streets = ("Артюшкова", "Домбайская", "Маяковского", "Зиповская", "Дальняя")
    pending = [pair(conn, card(conn, street, "59"), card(conn, street, "59"),
                    returned=1 if i == 4 else None, user_id=7 if i == 4 else None)
               for i, street in enumerate(streets)]
    conn.executemany("UPDATE dup_pairs SET learning_slot=0 WHERE id=?", ((pending[0],), (pending[2],)))
    calls = []

    def model(system, payload, max_tokens):
        calls.append(json.loads(payload))
        return {"object": "same", "agent": "same", "confidence": 0.75 if len(calls) in (1, 3) else 0.7499}

    monkeypatch.setattr(llm, "ask_json", model)
    assert not dup_learning.progress(conn)["ready"]
    assert dupreview.pairs(conn)["ai_waiting"] == 4
    assert dupreview.ask_ai(conn, pending[2])["ai"]["confidence"] == 0.75
    assert dupreview.auto_review(conn, limit=1, learned=True)["applied"] == 1
    assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (pending[2],)).fetchone()[0] == "repeat"
    assert len(calls) == 1
    assert dupreview.auto_review(conn, limit=1, learned=True)["manual"] == 1
    rest = dupreview.auto_review(conn, learned=True)
    assert rest["applied"] == 1 and rest["manual"] == 1 and len(calls) == 4
    assert dupreview.auto_review(conn, learned=True) == {}
    rows = conn.execute("""SELECT status,learning_slot,ai FROM dup_pairs WHERE id IN (?,?,?,?,?) ORDER BY id""", pending).fetchall()
    assert [tuple(r)[:2] for r in rows] == [("open", 2), ("repeat", 2), ("repeat", 2), ("open", 2), ("open", None)]
    assert all("ниже 75%" in json.loads(rows[i]["ai"])["manual_reason"] for i in (0, 3))
    assert any(p["id"] == pending[4] and p["manual_override"] for p in dupreview.pairs(conn)["pairs"])


def test_correction_to_uncertain_hint_guides_next_automatic_decision(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    left = card(conn, "Жигуленко", "11 к7")
    right = card(conn, "Жигуленко", "11 корп. 7", unit=" м2")
    pid = pair(conn, left, right)
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {"object": "different", "confidence": 0.74})
    assert dupreview.auto_review(conn, learned=True)["manual"] == 1
    note = "Обозначение корпуса может отличаться. Сверяем его номер."
    assert dupreview.decide(conn, pid, "repeat", user_id=7, keep_id=right, ai_feedback="rejected",
                            seen_verdict="diff", lesson=dup_learning.lesson(note, "address", True))["ok"]

    def model(system, payload, max_tokens):
        examples = json.loads(payload)["похожие ручные решения"]
        assert examples[0]["пояснение"] == note
        return {"object": "same", "agent": "same", "confidence": 0.75}

    monkeypatch.setattr(llm, "ask_json", model)
    new_pair = pair(conn, card(conn, "Домбайская", "11 к7"), card(conn, "Домбайская", "11 корп. 7", unit=" м2"))
    assert not dup_learning.progress(conn)["ready"]
    assert dupreview.auto_review(conn, learned=True)["applied"] == 1
    assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (new_pair,)).fetchone()[0] == "repeat"


def test_slow_new_pairs_do_not_block_ready_automatic_decisions(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    saved = pair(conn, card(conn, "Артюшкова", "59"), card(conn, "Артюшкова", "59"))
    earlier = pair(conn, card(conn, "Домбайская", "59"), card(conn, "Домбайская", "59"))
    recent = pair(conn, card(conn, "Маяковского", "59"), card(conn, "Маяковского", "59"))
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {
        "object": "same", "agent": "same", "confidence": 0.90,
    })
    assert dupreview.ask_ai(conn, saved)["ai"]["confidence"] == 0.90
    elapsed = [0]
    calls = []

    def model(system, payload, max_tokens):
        elapsed[0] += 9
        calls.append(json.loads(payload)["объявления"][0]["street"])
        return {"object": "different", "confidence": 0.72}

    monkeypatch.setattr(dupreview.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(llm, "ask_json", model)
    stats = dupreview.auto_review(conn, learned=True, newest_first=True, budget_s=8)
    assert stats["applied"] == stats["manual"] == 1
    assert calls == ["Маяковского"] and dupreview.pairs(conn)["ai_waiting"] == 1
    assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (saved,)).fetchone()[0] == "repeat"
    assert [item["id"] for item in dupreview.pairs(conn)["pairs"]] == [recent]

    pair(conn, card(conn, "Зиповская", "59"), card(conn, "Зиповская", "59"))
    assert dupreview.auto_review(conn, learned=True, newest_first=False, budget_s=8)["manual"] == 1
    assert calls == ["Маяковского", "Домбайская"]
    assert {item["id"] for item in dupreview.pairs(conn)["pairs"]} == {recent, earlier}
    summary = dupreview.pairs(conn, limit=0)
    assert summary["pairs"] == [] and summary["ai_auto"] == summary["ai_recent"] == 1
    conn.execute("UPDATE dup_pairs SET decided_at=? WHERE id=?", (int(time.time()) - 3601, saved))
    summary = dupreview.pairs(conn, limit=0)
    assert summary["ai_auto"] == 1 and summary["ai_recent"] == 0


def test_matching_checked_copy_is_applied_after_an_older_protection_hold(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    old, fresh = (card(conn, "Домбайская", "59") for _ in range(2))
    conn.execute("UPDATE listings SET admin_fixed=1 WHERE id=?", (old,))
    conn.execute("UPDATE listings SET first_seen=40,last_seen=40 WHERE id=?", (fresh,))
    pid = pair(conn, old, fresh)
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {
        "object": "same", "agent": "same", "confidence": 0.95,
    })
    ai = dupreview.ask_ai(conn, pid)["ai"]
    ai.update(applied=False, background_review_version=2, manual_reason=dupreview._PROTECTED_REPEAT_REASON)
    conn.execute("UPDATE dup_pairs SET ai=?,learning_slot=2 WHERE id=?", (json.dumps(ai), pid))

    def unexpected_request(*args, **kwargs):
        raise AssertionError("Сохранённый ответ должен применяться без нового запроса.")

    monkeypatch.setattr(llm, "ask_json", unexpected_request)
    assert dupreview.pairs(conn)["ai_waiting"] == 1
    assert dupreview.auto_review(conn, learned=True)["applied"] == 1
    row = conn.execute("SELECT status,keep_id,drop_id,ai FROM dup_pairs WHERE id=?", (pid,)).fetchone()
    assert tuple(row)[:3] == ("repeat", fresh, old)
    assert json.loads(row["ai"])["confidence"] == 0.95
    assert tuple(conn.execute("SELECT is_active,admin_fixed FROM listings WHERE id=?", (fresh,)).fetchone()) == (1, 1)

    assert dupreview.undo_card_merge(conn, fresh, pid, 7)["ok"]
    assert [tuple(row) for row in conn.execute("SELECT is_active,admin_fixed FROM listings ORDER BY id")] == [(1, 1), (1, 0)]


def test_exact_repeats_leave_edited_card_to_deepseek_and_keep_it_for_undo(conn, monkeypatch):
    first, second = (card(conn, "Домбайская", "59") for _ in range(2))
    conn.execute("UPDATE listings SET admin_fixed=1 WHERE id=?", (first,))
    conn.execute("UPDATE listings SET first_seen=40,last_seen=40 WHERE id=?", (second,))
    merged_id = pair(conn, first, second)

    reviewed, copy = (card(conn, "Артюшкова", "27") for _ in range(2))
    conn.execute("UPDATE listings SET admin_fixed=1,admin_fields=? WHERE id=?", ('{"floor":5}', reviewed))
    edited_id = pair(conn, reviewed, copy)
    assert dupreview.resolve_exact_repeats(conn, limit=-1, budget_s=None)["merged"] == 1
    assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (edited_id,)).fetchone()[0] == "open"
    assert conn.execute("SELECT admin_fixed FROM listings WHERE id=?", (second,)).fetchone()[0] == 1

    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {
        "object": "same", "agent": "same", "confidence": 0.98,
    })
    assert dupreview.auto_review(conn, learned=True)["applied"] == 1
    assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (edited_id,)).fetchone()[0] == "repeat"
    assert tuple(conn.execute("SELECT is_active,merged_into,admin_fields FROM listings WHERE id=?", (reviewed,)).fetchone()) == (
        0, copy, '{"floor":5}',
    )

    conn.execute("UPDATE listings SET district=?,admin_fixed=1 WHERE id=?", ("Новый район", second))
    assert dupreview.undo_card_merge(conn, second, merged_id, 7)["ok"]
    assert tuple(conn.execute("SELECT is_active,admin_fixed,district FROM listings WHERE id=?", (second,)).fetchone()) == (
        1, 1, "Новый район",
    )


def test_bulk_restored_pairs_return_to_background_review(conn, monkeypatch):
    from tools import restore_dup_reviews

    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(dup_learning, "REQUIRED", 1)
    conn.executemany("""INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id)
        VALUES (?,?,'agent',?,1,7)""", ((100 + i, 200 + i, label) for i, label in enumerate(dup_learning.LABELS)))

    def returned(street):
        left, right = (card(conn, street, "59") for _ in range(2))
        conn.execute("UPDATE listings SET phones=? WHERE id=?", ('["+79000000002"]', right))
        pid = pair(conn, left, right)
        assert dupreview.decide(conn, pid, "diff")["ok"]
        conn.execute("UPDATE dup_pairs SET learning_slot=2,ai=?,decided_at=? WHERE id=?",
                     (json.dumps({"verdict": "diff", "applied": True}), int(time.time()) - 60, pid))
        return pid, left, right

    high, left, right = returned("Ростовское шоссе")
    low, _, _ = returned("Домбайская")
    assert restore_dup_reviews.restore(conn, 72)["returned"] == {"diff": 2}
    manual = pair(conn, card(conn, "Зиповская", "59"), card(conn, "Зиповская", "59"))
    assert dupreview.decide(conn, manual, "diff", user_id=7)["ok"]
    assert dupreview.decide(conn, manual, "reopen", user_id=7)["ok"]
    calls = []
    scores = iter((0.90, 0.74))

    def model(*args, **kwargs):
        confidence = next(scores)
        calls.append(confidence)
        return {"object": "same", "agent": "different", "confidence": confidence}

    monkeypatch.setattr(llm, "ask_json", model)
    assert dupreview.ask_ai(conn, high)["ai"]["verdict"] == "market"
    queued = dupreview.pairs(conn)
    assert queued["ai_waiting"] == 2 and [item["id"] for item in queued["pairs"]] == [manual]
    stats = dupreview.auto_review(conn, learned=True)
    assert stats["applied"] == stats["manual"] == 1 and calls == [0.90, 0.74]
    assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (high,)).fetchone()[0] == "market"
    assert conn.execute("SELECT SUM(is_active) FROM listings WHERE id IN (?,?)", (left, right)).fetchone()[0] == 2
    queue = dupreview.pairs(conn)
    assert [item["id"] for item in queue["pairs"]] == [manual, low]
    assert [item["manual_override"] for item in queue["pairs"]] == [True, False]
    assert queue["pairs"][1]["ai"]["manual_reason"] == "Уверенность DeepSeek ниже 75%."
    assert dupreview.auto_review(conn, learned=True) == {}


def test_agreement_counts_the_saved_hint_for_each_reviewer(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {"object": "different", "confidence": 0.95})
    ids = []
    for i, (user_id, seen) in enumerate(((7, "diff"), (7, ""), (8, "diff"))):
        a = card(conn, f"Улица {i}", "60")
        b = card(conn, f"Улица {i}", "59")
        pid = pair(conn, a, b)
        ids.append(pid)
        assert dupreview.ask_ai(conn, pid)["ai"]["verdict"] == "diff"
        assert dupreview.decide(conn, pid, "diff", user_id=user_id, seen_verdict=seen)["ok"]
    conn.execute("UPDATE dup_pairs SET ai=? WHERE id=?", (json.dumps({"verdict": "repeat"}), ids[0]))
    conn.execute("""INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id,ai)
        VALUES (99000,99001,'agent','diff',1,7,'{"verdict":"repeat"}')""")

    queue = dupreview.pairs(conn, "done", reviewer_id=7)
    assert queue["training"]["counts"] == {"repeat": 0, "diff": 3, "market": 0}
    assert queue["ai_review"] == {"compared": 2, "agreed": 1}
    assert dupreview.pairs(conn, "done", reviewer_id=8)["ai_review"] == {"compared": 1, "agreed": 1}


def test_rechecks_pairs_held_at_old_threshold_including_price_updates(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(dup_learning, "REQUIRED", 1)
    conn.executemany("""INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id)
        VALUES (?,?,'agent',?,1,7)""", ((100 + i, 200 + i, label) for i, label in enumerate(dup_learning.LABELS)))
    scores = iter((0.89, 0.75, 0.7499, 0.76))
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {
        "object": "same", "agent": "same", "confidence": next(scores),
    })
    held = []
    for street, reason, version in (
        ("Домбайская", "Уверенность DeepSeek ниже 90%.", None),
        ("Маяковского", "Уверенность DeepSeek ниже 80%.", 1),
        ("Дальняя", "Уверенность DeepSeek должна быть выше 84%.", 1),
    ):
        pid = pair(conn, card(conn, street, "59"), card(conn, street, "59"))
        held.append(pid)
        ai = dupreview.ask_ai(conn, pid)["ai"]
        ai.update(manual_reason=reason, applied=False, background_review_version=version)
        conn.execute("UPDATE dup_pairs SET learning_slot=2,ai=? WHERE id=?", (json.dumps(ai), pid))
    queued = dupreview.pairs(conn)
    assert queued["ai_waiting"] == 2
    assert [item["id"] for item in queued["pairs"]] == [held[2]]
    assert queued["pairs"][0]["ai"]["manual_reason"] == "Уверенность DeepSeek ниже 75%."
    assert dupreview.auto_review(conn, learned=True)["applied"] == 2
    assert [item["status"] for item in conn.execute("SELECT status FROM dup_pairs WHERE id IN (?,?,?) ORDER BY id", held)] == [
        "repeat", "repeat", "open",
    ]

    old, fresh = aviator(conn, 5_000_000, 10), aviator(conn, 4_700_000, 20)
    price = pair(conn, old, fresh, returned=1)
    ai = dupreview.ask_ai(conn, price)["ai"]
    ai.update(manual_reason="Для автообновления цены нужна уверенность DeepSeek от 90%.",
              applied=False, background_review_version=1, price_checked=4)
    conn.execute("UPDATE dup_pairs SET learning_slot=2,ai=? WHERE id=?", (json.dumps(ai), price))
    assert dupreview.auto_review(conn, learned=True)["applied"] == 1
    assert tuple(conn.execute("SELECT status,kind,keep_id FROM dup_pairs WHERE id=?", (price,)).fetchone()) == (
        "repeat", "auto_price_revision", fresh,
    )
    assert dupreview.auto_review(conn, learned=True) == {}


def test_worker_applies_new_saved_hint_to_a_previously_held_pair(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(dup_learning, "REQUIRED", 1)
    conn.executemany("""INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id)
        VALUES (?,?,'agent',?,1,7)""", ((100 + i, 200 + i, label) for i, label in enumerate(dup_learning.LABELS)))
    scores = iter((0.7499, 0.75))
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {
        "object": "same", "agent": "same", "confidence": next(scores),
    })
    a = card(conn, "Домбайская", "59")
    b = card(conn, "Домбайская", "59")
    pid = pair(conn, a, b)
    assert dupreview.auto_review(conn, learned=True)["manual"] == 1
    assert dupreview.auto_review(conn, learned=True) == {}

    conn.execute("UPDATE listings SET fragment=fragment || ? WHERE id IN (?,?)",
                 ("\nЗакрытый двор.", a, b))
    assert dupreview.ask_ai(conn, pid)["ai"]["confidence"] == 0.75
    assert conn.execute("SELECT learning_slot FROM dup_pairs WHERE id=?", (pid,)).fetchone()[0] == 2
    assert dupreview.auto_review(conn, learned=True)["applied"] == 1
    assert dupreview.auto_review(conn, learned=True) == {}


def test_confident_cached_pair_skips_manual_queue_even_during_api_pause(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(dup_learning, "REQUIRED", 1)
    conn.executemany("""INSERT INTO dup_pairs(a,b,kind,status,created_at,user_id)
        VALUES (?,?,'agent',?,1,7)""", ((100 + i, 200 + i, label) for i, label in enumerate(dup_learning.LABELS)))
    high_a, high_b = (card(conn, "Маяковского", "59") for _ in range(2))
    conn.execute("UPDATE listings SET fragment=? WHERE id=?",
                 ("Маяковского, 59. Двушка. Переделана кухня, балкон без остекления. Выход на север.", high_b))
    high = pair(conn, high_a, high_b)
    low = pair(conn, card(conn, "Домбайская", "59"), card(conn, "Домбайская", "59"))
    human = pair(conn, card(conn, "Артюшкова", "59"), card(conn, "Артюшкова", "59"), returned=1, user_id=7)

    scores = iter((0.75, 0.7499))
    calls = []

    def model(*args, **kwargs):
        score = next(scores)
        calls.append(score)
        return {"object": "different", "confidence": score}

    monkeypatch.setattr(llm, "ask_json", model)
    assert dupreview.ask_ai(conn, high)["ai"]["confidence"] == 0.75
    dupreview.record_review_action(conn, 1, "manual", "repeat", {}, user_id=7)
    db.set_state(conn, dupreview._AI_RETRY_AT, str(time.time() + 300))

    before = dupreview.pairs(conn)
    assert [item["id"] for item in before["pairs"]] == [human]
    assert before["ai_waiting"] == 2 and before["counts"]["open"] == 1
    assert dupreview.auto_review(conn, learned=True)["applied"] == 1
    assert calls == [0.75]
    assert dupreview.pairs(conn, "done")["pairs"][0]["id"] == high
    assert dupreview.pairs(conn)["ai_waiting"] == 1

    db.set_state(conn, dupreview._AI_RETRY_AT, "0")
    assert dupreview.auto_review(conn, learned=True)["manual"] == 1
    after = dupreview.pairs(conn)
    assert [item["id"] for item in after["pairs"]] == [human, low]
    assert after["ai_waiting"] == 0 and after["counts"]["open"] == 2 and after["ai_auto"] == 1


def test_ready_deepseek_decisions_are_applied_as_saved_and_join_offer_groups(conn, monkeypatch):
    from app import offer_scan

    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    a, b, c = (card(conn, "Домбайская", str(house)) for house in (5, 7, 9))
    conn.execute("UPDATE listings SET floor=9,phones=? WHERE id=?", ('["+79000000002"]', b))
    conn.execute("UPDATE listings SET floor=12,phones=? WHERE id=?", ('["+79000000003"]', c))
    market = pair(conn, a, b, returned=20, user_id=7)
    linked = pair(conn, b, c)
    older, fresh = aviator(conn, 5_000_000, 10), aviator(conn, 4_700_000, 20)
    conn.execute("UPDATE listings SET floor=8,price_doubt=1,last_seen=50 WHERE id=?", (older,))
    repeat = pair(conn, older, fresh)
    left, right = (card(conn, "Маяковского", "59") for _ in range(2))
    different = pair(conn, left, right)
    low = pair(conn, card(conn, "Дальняя", "92"), card(conn, "Дальняя", "93"))

    responses = iter((
        {"verdict": "market", "confidence": 0.95, "question": "Уточните этаж."},
        {"verdict": "linked", "confidence": 0.75},
        {"verdict": "repeat", "confidence": 0.95, "change": "price_only"},
        {"verdict": "diff", "confidence": 0.97},
        {"verdict": "diff", "confidence": 0.74},
    ))
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: next(responses))
    expected = dict(zip((market, linked, repeat, different, low), ("market", "linked", "repeat", "diff", "open")))
    for pid in expected:
        ai = dupreview.ask_ai(conn, pid)["ai"]
        ai.update(applied=False, background_review_version=3, manual_reason="Есть расхождение в характеристиках квартиры.")
        conn.execute("UPDATE dup_pairs SET ai=?,learning_slot=2 WHERE id=?", (json.dumps(ai), pid))
    assert not dupreview.pairs(conn, limit=0, current=market)["current_manual"]
    assert dupreview.pairs(conn, limit=0, current=low)["current_manual"]
    assert not dupreview.apply_verified_offer(conn, a, b, ["Номер квартиры"], 10)
    rows = conn.execute("SELECT * FROM listings WHERE id IN (?,?) ORDER BY id", (b, c)).fetchall()
    assert offer_scan._save(conn, *rows, "Фотографии", False) is None
    assert dupreview.resolve_exact_repeats(conn, limit=-1, budget_s=None)["merged"] == 0
    assert dupreview.auto_review(conn, learned=True, cached_only=True)["applied"] == 4
    assert dict(conn.execute("SELECT id,status FROM dup_pairs")) == expected
    assert set(r["id"] for r in offers.groups(conn)[c]) == {a, b, c}
    conn.execute("UPDATE listings SET floor=16 WHERE id=?", (c,))
    dupreview.recheck_changed(conn)
    assert set(r["id"] for r in offers.groups(conn)[a]) == {a, b, c}
    assert tuple(conn.execute("SELECT status,kind,keep_id FROM dup_pairs WHERE id=?", (repeat,)).fetchone()) == (
        "repeat", "auto_price_revision", fresh,
    )
    assert dupreview.pairs(conn, limit=0)["ai_auto"] == 4


def aviator(conn, price, ts, *, text_edit=None):
    amount = f"{price:,}".replace(",", " ")
    text = ("ЖК Авиатор\n1-комнатная квартира, 38 м², этаж 12/17.\n"
            "Потолки 2,85 м, один собственник, вся сумма в ДКП. "
            "Остаются мебель и техника. Два выхода на лоджию.\n"
            f"Цена {amount} ₽")
    if text_edit:
        text = text.replace(*text_edit)
    lid = conn.execute("""INSERT INTO listings(type,deal,rooms,area,floor,floors,complex,price,
        title,fragment,phones,first_seen,last_seen) VALUES ('flat','sale',1,38,12,17,'Авиатор',?,
        'Квартира',?,'["+79000000001"]',?,?)""", (price, text, ts, ts)).lastrowid
    conn.execute("INSERT INTO listing_events(listing_id,ts,price,fragment_hash) VALUES (?,?,?,?)",
                 (lid, ts, price, dedupe.fragment_hash(text)))
    return lid


def test_auto_price_revision_uses_fresh_source_before_training_ready(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    calls = []

    def model(system, payload, max_tokens):
        calls.append(json.loads(payload))
        return {"object": "same", "agent": "same", "change": "price_only", "confidence": 0.75}

    monkeypatch.setattr(llm, "ask_json", model)
    old = aviator(conn, 5_000_000, 10)
    fresh = aviator(conn, 4_700_000, 20, text_edit=("Два выхода", "Есть два выхода"))
    conn.execute("UPDATE listings SET last_seen=30 WHERE id=?", (old,))
    pid = pair(conn, old, fresh)
    conn.execute("UPDATE dup_pairs SET status='unconfirmed' WHERE id=?", (pid,))
    user = accounts.upsert_email_user(conn, "favorite@example.test")
    conn.execute("INSERT INTO favorites(user_id,listing_id,created) VALUES (?,?,1)", (user["id"], old))
    assert not dup_learning.progress(conn)["ready"]

    assert dupreview.auto_price_review(conn) == {"checked": 1, "updated": 1, "retry": 0}
    assert dupreview.auto_price_review(conn) == {}
    assert len(calls) == 1
    result = conn.execute("SELECT status,kind,keep_id,ai FROM dup_pairs WHERE id=?", (pid,)).fetchone()
    assert tuple(result)[:3] == ("repeat", "auto_price_revision", fresh)
    assert json.loads(result["ai"])["keep_version_ts"] == 20
    assert tuple(conn.execute("SELECT is_active,price FROM listings WHERE id=?", (fresh,)).fetchone()) == (1, 4_700_000)
    assert conn.execute("SELECT merged_into FROM listings WHERE id=?", (old,)).fetchone()[0] == fresh
    assert conn.execute("SELECT listing_id FROM favorites WHERE user_id=?", (user["id"],)).fetchone()[0] == fresh


def test_auto_price_revision_holds_low_confidence_and_changes_to_property(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    for confidence, edit, reason in (
        (0.7499, None, "75%"),
        (0.99, ("2,85 м", "2,90 м"), "числовые данные"),
        (0.99, ("Остаются мебель и техника", "Квартира без мебели и техники"), "условия"),
    ):
        monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {
            "object": "same", "agent": "same", "change": "price_only", "confidence": confidence,
        })
        a = aviator(conn, 5_000_000, 10)
        b = aviator(conn, 4_700_000, 20, text_edit=edit)
        pid = pair(conn, a, b)
        result = dupreview.review_price_ai(conn, pid)
        assert not result.get("price_updated") and reason in result["ai"]["manual_reason"]
        assert conn.execute("SELECT status FROM dup_pairs WHERE id=?", (pid,)).fetchone()[0] == "open"
        conn.execute("UPDATE listings SET is_active=0 WHERE id IN (?,?)", (a, b))
    a = aviator(conn, 5_000_000, 10)
    pair(conn, a, aviator(conn, 4_600_000, 20))
    pair(conn, a, aviator(conn, 4_700_000, 20), returned=1, user_id=7)
    assert dupreview.auto_price_review(conn) == {}


def test_reviewer_answer_updates_hint_and_teaches_after_confirmation(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    question = "У обеих квартир окна выходят во двор?"
    asked = []

    def model(system, payload, max_tokens):
        context = json.loads(payload)
        asked.append(context)
        if len(asked) == 1:
            return {"object": "unknown", "agent": "same", "confidence": 0.65, "question": question}
        return {"object": "same", "agent": "same", "confidence": 0.95}

    monkeypatch.setattr(llm, "ask_json", model)
    a = card(conn, "Домбайская", "59")
    b = card(conn, "Домбайская", "59", unit=" м2")
    pid = pair(conn, a, b, user_id=7)
    assert dupreview.review_price_ai(conn, pid)["ai"]["question"] == question
    assert not dupreview.answer_question(conn, pid, 7, "Другой вопрос?", "Да")["ok"]
    answer = "Да, проверил. Окна обеих квартир выходят во двор."
    saved = dupreview.answer_question(conn, pid, 7, question, answer)
    assert saved["ok"] and saved["answers"][0]["answer"] == answer
    assert dupreview.answer_question(conn, pid, 7, question, answer) == saved
    assert dupreview.pairs(conn)["pairs"][0]["ai"] is None

    revised = dupreview.review_price_ai(conn, pid)
    assert revised["ai"]["verdict"] == "repeat" and not revised["ai"].get("question")
    assert asked[-1]["ответы администратора по этой паре"] == [{"вопрос": question, "ответ": answer}]
    assert dupreview.review_price_ai(conn, pid) == revised
    assert dupreview.decide(conn, pid, "repeat", user_id=7, keep_id=b, ai_feedback="accepted")["ok"]
    assert dupreview.pairs(conn, "done")["pairs"][0]["answers"] == saved["answers"]

    other = pair(conn, card(conn, "Маяковского", "59"), card(conn, "Маяковского", "59"))
    dupreview.review_price_ai(conn, other)
    assert answer in json.dumps(asked[-1]["похожие ручные решения"], ensure_ascii=False)


def test_uncertain_hint_asks_about_a_concrete_difference(conn, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(llm, "ask_json", lambda *args, **kwargs: {"object": "unknown", "confidence": 0.6})
    a = card(conn, "Домбайская", "59")
    b = card(conn, "Домбайская", "59")
    conn.execute("UPDATE listings SET floor=6 WHERE id=?", (b,))
    result = dupreview.review_price_ai(conn, pair(conn, a, b))
    assert result["ai"]["question"] == "На каком этаже находится объект в каждом объявлении?"
