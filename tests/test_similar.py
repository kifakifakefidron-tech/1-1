from app import properties, similar
from .conftest import NOW


def _listing(conn, **changes):
    fields = {"type": "flat", "deal": "sale", "source": "chat", "title": "Квартира",
              "area": 50, "price": 10_000_000, "street": "Тестовая", "house": "30",
              "lat": 45.04, "lon": 39.01, "geo_status": "ok", "first_seen": NOW, "last_seen": NOW}
    fields.update(changes)
    return conn.execute(f"INSERT INTO listings({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
                        tuple(fields.values())).lastrowid


def test_similar_prioritizes_house_then_distance_and_filters_both_ranges(conn):
    origin = _listing(conn, house="30 корпус 1")
    same_house = _listing(conn, house="30к1", lat=None, lon=None, area=65, price=7_000_000)
    near = _listing(conn, house="32", lat=45.041, area=35, price=13_000_000, type="new")
    farther = _listing(conn, house="34", lat=45.043)
    _listing(conn, house="30к2", area=65.01)
    _listing(conn, house="30к3", price=6_999_999)
    _listing(conn, area=34.99)
    _listing(conn, price=13_000_001)
    _listing(conn, price_doubt=1)
    _listing(conn, deal="rent")
    _listing(conn, type="house")
    _listing(conn, is_active=0)
    _listing(conn, geo_status="approx", geo_src="map-district")
    _listing(conn, house="30к1", settlement="Другой город", lat=None, lon=None)

    items = similar.for_listing(conn, origin)
    assert [r["id"] for r in items] == [same_house, near, farther]
    assert items[0]["same_house"] and not items[1]["same_house"]
    assert 100 < items[1]["distance_m"] < items[2]["distance_m"]


def test_strely_is_promoted_only_from_first_thirty(conn):
    origin = _listing(conn)
    ids = [
        _listing(conn, house=str(100 + i), lat=45.04 + 0.001 * i,
                 source="feed" if i in (5, 9, 31) else "chat",
                 ext_id=f"feed:{i}" if i in (5, 9, 31) else None)
        for i in range(1, 33)
    ]
    items = similar.for_listing(conn, origin)
    assert len(items) == 30 and items[0]["strely"]
    assert [r["id"] for r in items] == [ids[4]] + ids[:4] + ids[5:30]


def test_similar_excludes_current_group_and_hidden_and_collapses_other_groups(conn):
    origin = _listing(conn)
    current_peer = _listing(conn)
    overview = _listing(conn, house="32", lat=45.041)
    overview_peer = _listing(conn, house="32", lat=45.041)
    hidden = _listing(conn, house="33", lat=45.042)
    alias = _listing(conn, is_active=0, hidden_reason="dup_repeat", merged_into=origin)
    conn.executemany("""INSERT INTO dup_pairs(a,b,kind,status,user_id,created_at,decided_at)
        VALUES (?,?,'offer_peer','market',1,?,?)""",
        [(origin, current_peer, NOW, NOW), (overview, overview_peer, NOW, NOW)])
    conn.execute("INSERT INTO users(id,created) VALUES (1,?)", (NOW,))
    conn.execute("INSERT INTO hidden_listings(user_id,listing_id,ts) VALUES (1,?,?)", (hidden, NOW))
    conn.commit()

    # Та же группа исключается сразу после решения и после обновления идентификаторов.
    assert [r["id"] for r in similar.for_listing(conn, alias, hide_user=1)] == [overview]
    properties.refresh(conn, now=NOW + 1, force=True)
    assert [r["id"] for r in similar.for_listing(conn, origin, hide_user=1)] == [overview]
    assert [r["id"] for r in similar.for_listing(conn, origin)] == [overview, hidden]


def test_similar_uses_known_house_point_and_marks_distance_from_complex(conn):
    origin = _listing(conn, lat=None, lon=None)
    in_house = _listing(conn, lat=None, lon=None)
    nearby = _listing(conn, house="31", lat=45.045, geo_src="feed-cx")
    assert [r["id"] for r in similar.for_listing(conn, origin)] == [in_house]
    conn.execute("INSERT INTO osm_addr VALUES ('тестовая','Тестовая','30','',45.04,39.01)")
    results = similar.for_listing(conn, origin)
    assert [r["id"] for r in results] == [in_house, nearby]
    assert results[1]["approximate"] and results[1]["distance_m"] > 500


def test_similar_excludes_an_applied_pair_even_when_groups_are_separate(conn):
    origin = _listing(conn, floor=3)
    confirmed = _listing(conn, floor=4)
    tentative = _listing(conn, house="32")
    conn.execute("""INSERT INTO dup_pairs(a,b,kind,status,user_id,ai,created_at,decided_at)
        VALUES (?,?,'offer_review','market',0,'{"applied":true,"trusted":true}',?,?)""",
        (origin, confirmed, NOW, NOW))
    conn.commit()
    properties.refresh(conn, now=NOW + 1, force=True)
    identities = properties.ids_for(conn, [origin, confirmed])
    assert identities[origin] != identities[confirmed]
    assert [item["id"] for item in similar.for_listing(conn, origin)] == [tentative]
