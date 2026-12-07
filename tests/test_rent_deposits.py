import pytest

from treasurer import housing
from treasurer.db import connect

TODAY = "2026-12-04"


@pytest.fixture
def conn(app):
    c = connect(app.config["DATABASE"])
    for name, unit in (("Jordan Lee", "Unit 2"), ("Ann Lee", "Unit 3")):
        rid = c.execute("SELECT id FROM rooms WHERE unit=? AND room='Room A'", (unit,)).fetchone()[0]
        c.execute("INSERT INTO residents(name, room_id, move_in) VALUES (?,?, '2026-11-01')", (name, rid))
    c.execute("INSERT INTO transactions(date, amount, description, category, fingerprint) "
              "VALUES ('2026-11-05', 950, 'Deposit', 'Student Housing Rent', 'd1')")
    c.execute("INSERT INTO transactions(date, amount, description, category, fingerprint) "
              "VALUES ('2026-11-06', 25, 'Deposit', 'Donations - Cash & Check', 'd2')")
    c.commit()
    return c


def rid(conn, name):
    return conn.execute("SELECT id FROM residents WHERE name=?", (name,)).fetchone()[0]


def tx(conn):
    return conn.execute("SELECT id FROM transactions WHERE fingerprint='d1'").fetchone()[0]


def test_rent_deposit_listed_and_split_between_students(app, client, conn):
    page = client.get("/donations").data.decode()
    assert "Rent and security deposits paid at the bank" in page and "$950.00" in page and "not assigned" in page
    assert "$25.00" not in page.split("Online payments")[0]  # only rent-categorized deposits
    r = client.post(f"/rent-deposits/{tx(conn)}/assign", data={"resident_id": rid(conn, "Jordan Lee"), "amount": "475"},
                    follow_redirects=True)
    assert b"475.00 of that deposit now counts as Jordan Lee" in r.data
    client.post(f"/rent-deposits/{tx(conn)}/assign", data={"resident_id": rid(conn, "Ann Lee"), "amount": "475.00"})
    roll = {r["name"]: r for r in housing.rent_roll(conn, "2026-11", today=TODAY)["rows"]}
    assert roll["Jordan Lee"]["status"] == "paid" and roll["Ann Lee"]["status"] == "paid"
    assert "fully assigned" in client.get("/donations").data.decode()
    # Can't assign more than the deposit
    r = client.post(f"/rent-deposits/{tx(conn)}/assign", data={"resident_id": rid(conn, "Ann Lee"), "amount": "1"},
                    follow_redirects=True)
    assert b"already fully assigned" in r.data or b"left to assign" in r.data
    # Names appear in the report's rent list; income isn't counted twice
    from treasurer.reports import build_report
    rep = build_report(conn, "2026-11")
    assert {p["name"] for p in rep["rent"]["by_payer"]} == {"Jordan Lee", "Ann Lee"}
    assert {l["name"]: l["amount"] for l in rep["other_income"]}["Student Housing Rent"] == 950.0


def test_check_photo_part_is_not_double_counted(app, client, conn):
    conn.execute("INSERT INTO check_batches(original_name, stored_name, received_date) VALUES ('c','c','2026-11-05')")
    conn.execute("INSERT INTO checks(batch_id, payer, amount, kind, transaction_id) "
                 "VALUES (last_insert_rowid(), 'Jordan Lee', 475, 'rent', ?)", (tx(conn),))
    conn.commit()
    dep = housing.rent_deposits(conn)[0]
    assert dep["remaining"] == 475.0
    client.post(f"/rent-deposits/{tx(conn)}/assign", data={"resident_id": rid(conn, "Ann Lee")})  # default = rest
    roll = {r["name"]: r for r in housing.rent_roll(conn, "2026-11", today=TODAY)["rows"]}
    assert roll["Jordan Lee"]["total_paid"] == 475 and roll["Ann Lee"]["total_paid"] == 475


def test_unassign_and_rent_status_notice(app, client, conn):
    assert "isn’t assigned to a resident yet" in client.get("/housing/rent?month=2026-11").data.decode()
    client.post(f"/rent-deposits/{tx(conn)}/assign", data={"resident_id": rid(conn, "Jordan Lee")})
    pid = conn.execute("SELECT id FROM rent_payments").fetchone()[0]
    client.post(f"/rent-payments/{pid}/delete")
    assert housing.rent_deposits(conn)[0]["remaining"] == 950.0


def test_assignment_survives_duplicate_merge(app, conn):
    from treasurer import dedupe
    housing.assign_deposit(conn, tx(conn), rid(conn, "Jordan Lee"), 950)
    conn.execute("INSERT INTO transactions(date, amount, description, account, fingerprint) "
                 "VALUES ('2026-11-05', 950, 'DEPOSIT', NULL, 'sfin:x')")
    conn.commit()
    keep = conn.execute("SELECT id FROM transactions WHERE fingerprint='sfin:x'").fetchone()[0]
    dedupe.merge(conn, keep, tx(conn))
    conn.commit()
    assert conn.execute("SELECT transaction_id FROM rent_payments").fetchone()[0] == keep
