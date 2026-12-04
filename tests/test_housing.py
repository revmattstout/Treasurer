import io

import pytest

from treasurer import housing
from treasurer.db import connect

TODAY = "2026-12-04"


@pytest.fixture
def conn(app):
    return connect(app.config["DATABASE"])


def room(conn, unit, rm):
    return conn.execute("SELECT id FROM rooms WHERE unit=? AND room=?", (unit, rm)).fetchone()[0]


def resident(conn, name, unit, rm, move_in, move_out=None, other=None):
    conn.execute("INSERT INTO residents(name, room_id, move_in, move_out, other_names) VALUES (?,?,?,?,?)",
                 (name, room(conn, unit, rm), move_in, move_out, other))
    conn.commit()


def online_rent(conn, name, d, amt, fp):
    conn.execute("INSERT INTO donations(date, gross, fee, net, donor, fund, kind, fingerprint) "
                 "VALUES (?,?,0,?,?, 'Rent', 'rent', ?)", (d, amt, amt, name, fp))
    conn.commit()


def status(conn, month):
    return {r["name"]: r for r in housing.rent_roll(conn, month, today=TODAY)["rows"]}


def test_default_layout(conn):
    rooms = housing.rooms(conn)
    assert len(rooms) == 15
    assert sum(1 for r in rooms if r["rent"] == 375) == 3 and sum(1 for r in rooms if r["rent"] == 475) == 12
    assert [(r["unit"], r["room"]) for r in rooms] == [(f"Unit {u}", f"Room {x}") for u in range(1, 6) for x in "ABC"]
    assert all(r["rent"] == 375 for r in rooms if r["unit"] == "Unit 1")


def test_upgrade_from_first_layout(tmp_path):
    """A site seeded with the first layout (Units 2-4 with Rooms A-D) is
    converted, keeping any room that already has a resident."""
    from treasurer.db import _OLD_DEFAULT_ROOMS, connect, init_db
    c = connect(str(tmp_path / "old.sqlite3"))
    init_db(c)
    c.execute("DELETE FROM rooms")
    c.execute("DELETE FROM settings WHERE key='rooms_layout_v2'")
    for i, (u, r, rent) in enumerate(sorted(_OLD_DEFAULT_ROOMS)):
        c.execute("INSERT INTO rooms(unit, room, rent, sort) VALUES (?,?,?,?)", (u, r, rent, i))
    d3 = c.execute("SELECT id FROM rooms WHERE unit='Unit 3' AND room='Room D'").fetchone()[0]
    c.execute("INSERT INTO residents(name, room_id, move_in) VALUES ('Kept Student', ?, '2026-09-01')", (d3,))
    c.commit()
    init_db(c)
    rooms = {(r["unit"], r["room"]) for r in c.execute("SELECT unit, room FROM rooms")}
    assert ("Unit 5", "Room C") in rooms and ("Unit 2", "Room D") not in rooms and ("Unit 4", "Room D") not in rooms
    assert ("Unit 3", "Room D") in rooms  # has a resident, so kept
    init_db(c)  # runs once only
    assert len(list(c.execute("SELECT 1 FROM rooms WHERE unit='Unit 5'"))) == 3


def test_monthly_payer(conn):
    resident(conn, "Avery Brooks", "Unit 2", "Room A", "2026-08-15")
    for i, m in enumerate(["08", "09", "10", "11"]):
        online_rent(conn, "Avery Brooks", f"2026-{m}-02", 475, f"a{i}")
    s = status(conn, "2026-11")["Avery Brooks"]
    assert s["status"] == "paid" and s["paid_through"] == "2026-11" and s["balance"] == 0
    d = status(conn, "2026-12")["Avery Brooks"]
    assert d["status"] == "unpaid" and d["balance"] == -475


def test_lump_sum_covers_later_months(conn):
    resident(conn, "Jordan Lee", "Unit 1", "Room A", "2026-08-15")
    online_rent(conn, "Jordan Lee", "2026-08-10", 375 * 5, "j1")  # Aug-Dec paid up front
    for m in ("2026-08", "2026-10", "2026-12"):
        r = status(conn, m)["Jordan Lee"]
        assert r["status"] == "paid" and r["paid_through"] == "2026-12"
    assert status(conn, "2026-10")["Jordan Lee"]["balance"] == 375 * 2  # paid ahead
    assert status(conn, "2027-01")["Jordan Lee"]["status"] == "unpaid"


def test_partial_and_parent_and_check_and_cash(conn):
    resident(conn, "Riley Patel", "Unit 3", "Room B", "2026-11-01", other="Raj Patel")
    online_rent(conn, "Raj Patel", "2026-11-01", 300, "r1")              # parent pays online
    conn.execute("INSERT INTO rent_payments(resident_id, date, amount, note) "
                 "SELECT id, '2026-11-20', 100, 'cash' FROM residents WHERE name='Riley Patel'")
    conn.commit()
    r = status(conn, "2026-11")["Riley Patel"]
    assert r["status"] == "partial" and r["partial_amount"] == 400 and r["balance"] == -75
    # A photographed rent check for the rest
    conn.execute("INSERT INTO check_batches(original_name, stored_name, received_date) VALUES ('c','c','2026-11-25')")
    conn.execute("INSERT INTO checks(batch_id, payer, amount, kind) VALUES (last_insert_rowid(), 'Riley Patel', 75, 'rent')")
    conn.commit()
    assert status(conn, "2026-11")["Riley Patel"]["status"] == "paid"


def test_move_out_stops_rent_and_roster_by_date(conn):
    resident(conn, "Morgan Davis", "Unit 4", "Room C", "2026-08-15", move_out="2026-10-31")
    resident(conn, "Sam Rivera", "Unit 4", "Room C", "2026-11-01")
    assert "Morgan Davis" not in status(conn, "2026-11")
    assert housing.roster(conn, "2026-10-15")[room(conn, "Unit 4", "Room C")]["name"] == "Morgan Davis"
    assert housing.roster(conn, "2026-11-15")[room(conn, "Unit 4", "Room C")]["name"] == "Sam Rivera"


def test_unmatched_payments_and_linking(app, client, conn):
    resident(conn, "Casey Nguyen", "Unit 2", "Room C", "2026-11-01")
    online_rent(conn, "Pat Nguyen", "2026-11-03", 475, "p1")
    assert [p["name"] for p in housing.unmatched_payments(conn, since="2026-01-01")] == ["Pat Nguyen"]
    rid = conn.execute("SELECT id FROM residents").fetchone()[0]
    client.post("/housing/rent?month=2026-11", data={"action": "assign_name", "resident_id": rid, "name": "Pat Nguyen"})
    assert housing.unmatched_payments(conn, since="2026-01-01") == []
    assert status(conn, "2026-11")["Casey Nguyen"]["status"] == "paid"


def test_pages(app, client, conn):
    r = client.post("/housing", data={"action": "assign", "room_id": room(conn, "Unit 1", "Room B"),
                                      "name": "Taylor Kim", "move_in": "2026-11-01"}, follow_redirects=True)
    assert b"Taylor Kim added" in r.data
    page = client.get("/housing?as_of=2026-11-15").data.decode()
    assert "Unit 1" in page and "Room B:" in page and "Taylor Kim" in page and "375/mo" in page and "Vacant" in page
    assert "1 of 15 rooms filled" in page
    rent = client.get("/housing/rent?month=2026-11").data.decode()
    assert "Taylor Kim" in rent and "not paid" in rent
    rid = conn.execute("SELECT id FROM residents").fetchone()[0]
    client.post("/housing/rent?month=2026-11", data={"action": "record", "resident_id": rid,
                                                     "date": "2026-11-05", "amount": "375", "note": "cash"})
    assert "✓ paid" in client.get("/housing/rent?month=2026-11").data.decode()
    client.post("/housing", data={"action": "move_out", "id": rid, "move_out": "2026-11-30"})
    assert "Taylor Kim" not in client.get("/housing?as_of=2026-12-05").data.decode().split("Past residents")[0]


def test_report_and_board_pdf(app, client, conn):
    import pdfplumber
    from treasurer.board_pdf import build_board_pdf
    resident(conn, "Hannah Behindrent", "Unit 2", "Room B", "2026-10-01")
    resident(conn, "Paula Paidup", "Unit 5", "Room A", "2026-10-01")
    online_rent(conn, "Paula Paidup", "2026-10-01", 475, "pp1")
    page = client.get("/reports/2026-10").data.decode()
    assert "Rent status" in page and "Hannah Behindrent" in page and "1 of 2 residents are paid up" in page
    pdf, pages = build_board_pdf(conn, "2026-10", "VSU Wesley Foundation")
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        text = "\n".join(p.extract_text() or "" for p in doc.pages)
    assert pages <= 2 and "Rooms filled" in text and "2 of 15" in text
    assert "Hannah" not in text and "Paula" not in text
