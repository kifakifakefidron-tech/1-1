import gzip
import io
import sqlite3
from datetime import datetime, timedelta, timezone

from app import admin_digest, autolearn, config, db, dupreview, offers, wappi


def test_wappi_reads_gzip_and_plain_responses(monkeypatch):
    class Response(io.BytesIO):
        pass

    for encoding in ("gzip", ""):
        payload = b'{"messages": [1, 2]}'
        response = Response(gzip.compress(payload) if encoding else payload)
        response.headers = {"Content-Encoding": encoding}
        received = []

        def request(req, timeout):
            received.append(req.get_header("Accept-encoding"))
            return response

        monkeypatch.setattr(wappi.urllib.request, "urlopen", request)
        assert wappi._get("/test", {}, "test") == {"messages": [1, 2]}
        assert received == ["gzip"]


def test_background_selection_shares_groups_but_refreshes_after_ttl(tmp_path, monkeypatch):
    path = str(tmp_path / "groups.sqlite3")
    conn = sqlite3.connect(path)
    second = sqlite3.connect(path)
    other = sqlite3.connect(str(tmp_path / "other.sqlite3"))
    when = [100.0]
    builds = []

    def groups(connection):
        builds.append(connection)
        return ({1: (len(builds), 1)}, {})

    monkeypatch.setattr(dupreview, "_covered_background_snapshot", None)
    monkeypatch.setattr(dupreview, "time", type("Clock", (), {"monotonic": staticmethod(lambda: when[0])}))
    monkeypatch.setattr(offers, "review_group_ids", groups)
    try:
        first = dupreview._background_review_groups(conn)
        assert dupreview._background_review_groups(second) is first
        assert builds == [conn]
        when[0] += 11
        assert dupreview._background_review_groups(second) != first
        assert dupreview._background_review_groups(other) != first
        assert builds == [conn, second, other]
    finally:
        for connection in (conn, second, other):
            connection.close()


def test_admin_email_uses_two_slots_and_retries_without_losing_events(tmp_path, monkeypatch):
    path = str(tmp_path / "listings.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(config, "ALERT_EMAIL", "ops@example.test")
    monkeypatch.setattr(admin_digest.mailer, "available", lambda: True)
    connection = db.connect(path)
    connection.close()
    deliveries = []

    def send(to, subject, body, force):
        deliveries.append((to, subject, body, force))
        return len(deliveries) > 1

    monkeypatch.setattr(admin_digest.mailer, "send_text", send)
    msk = timezone(timedelta(hours=3))
    start = int(datetime(2026, 12, 5, 8, 50, tzinfo=msk).timestamp())
    morning = start + 600
    evening = morning + 10 * 3600
    assert not admin_digest.send_due(start)
    assert admin_digest.enqueue("sqlite:main", "База занята")
    assert admin_digest.enqueue("sqlite:main", "База занята")
    assert not admin_digest.send_due(morning)
    assert not admin_digest.send_due(morning + 60)
    assert admin_digest.send_due(morning + 300)
    assert "База занята · 2 раз" in deliveries[-1][2]
    assert not admin_digest.send_due(morning + 600)
    assert admin_digest.send_due(evening)
    assert "19:00" in deliveries[-1][1]
    assert "База занята" not in deliveries[-1][2]
    assert len(deliveries) == 3


def test_district_scan_leaves_identical_conflicts_in_place(conn, add, monkeypatch):
    report = add("Студия 25 м², ЖК Мозаика. 3,9 млн руб. 89187770000")
    listing = report["results"][0]["listing_id"]
    conn.execute("UPDATE listings SET district=NULL WHERE id=?", (listing,))
    conn.commit()

    def conflicting(connection, row, votes):
        assert not connection.in_transaction
        return [("Катюша", "map"), ("ФМР", "vote-cx")]

    monkeypatch.setattr(autolearn, "candidates", conflicting)
    assert autolearn.fill_districts(conn)["disputed"] == 1
    flags = conn.execute("SELECT place_conflict FROM listings WHERE id=?", (listing,)).fetchone()
    assert flags[0].startswith("votes:")
    changes = conn.total_changes
    assert autolearn.fill_districts(conn)["disputed"] == 1
    assert conn.total_changes == changes
