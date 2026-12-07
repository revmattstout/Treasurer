import io

import pytest

from treasurer import housing
from treasurer.db import connect, init_db
from treasurer.reports import build_report, period_totals

TODAY = "2026-12-07"


@pytest.fixture
def conn(app):
    return connect(app.config["DATABASE"])


def room(conn, unit, rm="Room A"):
    return conn.execute("SELECT id FROM rooms WHERE unit=? AND room=?", (unit, rm)).fetchone()[0]


def status(conn, name):
    return next(r for r in housing.deposits_overview(conn, TODAY)["rows"] if r["name"] == name)


def test_existing_residents_marked_paid_on_upgrade(app, conn):
    conn.execute("INSERT INTO residents(name, room_id, move_in) VALUES ('Old Timer', ?, '2025-08-15')", (room(conn, "Unit 2"),))
    conn.execute("DELETE FROM settings WHERE key='deposits_v1'")
    conn.commit()
    init_db(conn)
    s = status(conn, "Old Timer")
    assert s["status"] == "held" and s["due"] == 475 and s["prepaid"]


def test_new_resident_pays_deposit_online(app, client, conn):
    client.post("/housing", data={"action": "assign", "room_id": room(conn, "Unit 1"), "name": "New Student",
                                  "move_in": "2026-12-01"})
    s = status(conn, "New Student")
    assert s["due"] == 375 and s["status"] == "owed"
    assert b"1 resident still owes a security deposit" in client.get("/").data
    conn.execute("INSERT INTO donations(date, gross, fee, net, donor, fund, kind, fingerprint) VALUES "
                 "('2026-12-01', 375, 8.36, 366.64, 'New Student', 'General', 'gift', 'd1')")
    conn.execute("INSERT INTO donations(date, gross, fee, net, donor, fund, kind, fingerprint) VALUES "
                 "('2026-12-02', 375, 8.36, 366.64, 'New Student', 'Rent', 'rent', 'r1')")
    conn.commit()
    did = conn.execute("SELECT id FROM donations WHERE fingerprint='d1'").fetchone()[0]
    r = client.post(f"/donations/{did}/kind", data={"kind": "deposit"}, follow_redirects=True)
    assert b"now counts as a security deposit" in r.data
    assert status(conn, "New Student")["status"] == "held"
    # Rent isn't paid by the deposit, and the deposit isn't income or giving
    roll = {x["name"]: x for x in housing.rent_roll(conn, "2026-12", today=TODAY)["rows"]}
    assert roll["New Student"]["status"] == "paid" and roll["New Student"]["total_paid"] == 375
    rep = build_report(conn, "2026-12")
    assert rep["summary"]["income"] == 375  # only the rent
    assert rep["giving"]["total"] == 0 and rep["housing"]["deposits_received"] == 375
    assert rep["housing"]["deposits_held"] == 375
    page = client.get("/donations").data.decode()
    assert "Security deposit" in page and "held, not income" in page


def test_move_out_refund_due_then_partial_refund(app, client, conn):
    conn.execute("INSERT INTO residents(name, room_id, move_in, move_out, deposit_due, deposit_prepaid) "
                 "VALUES ('Leaving Student', ?, '2026-01-10', '2026-11-30', 475, 1)", (room(conn, "Unit 3"),))
    conn.commit()
    s = status(conn, "Leaving Student")
    assert s["status"] == "refund due" and s["held"] == 475
    page = client.get("/housing/deposits").data.decode()
    assert "Refunds due (moved out)" in page and "Leaving Student" in page
    assert b"1 security deposit refund due" in client.get("/").data
    rid = conn.execute("SELECT id FROM residents WHERE name='Leaving Student'").fetchone()[0]
    client.post("/housing/deposits", data={"action": "refund", "resident_id": rid, "date": "2026-12-05",
                                           "amount": "425", "note": "$50 kept for a broken blind"})
    s = status(conn, "Leaving Student")
    assert s["status"] == "refunded" and s["kept"] == 50 and s["held"] == 0
    assert "50.00 kept" in client.get("/housing/deposits").data.decode()


def test_bank_deposit_and_refund_check_not_income_or_expense(app, client, conn):
    conn.execute("INSERT INTO residents(name, room_id, move_in, deposit_due) VALUES ('Check Payer', ?, '2026-12-01', 475)",
                 (room(conn, "Unit 4"),))
    conn.execute("INSERT INTO transactions(date, amount, description, category, fingerprint) VALUES "
                 "('2026-12-03', 475, 'Mobile Deposit', 'Security Deposits', 'b1')")
    conn.execute("INSERT INTO transactions(date, amount, description, category, fingerprint) VALUES "
                 "('2026-12-05', -475, 'CHECK 1050', 'Security Deposits', 'b2')")
    conn.commit()
    t = period_totals(conn, "2026-12-01", "2026-12-31")
    assert t["total_income"] == 0 and t["total_expense"] == 0
    assert (t["deposits_received"], t["deposits_refunded"]) == (475, 475)
    tx = conn.execute("SELECT id FROM transactions WHERE fingerprint='b1'").fetchone()[0]
    rid = conn.execute("SELECT id FROM residents WHERE name='Check Payer'").fetchone()[0]
    client.post(f"/rent-deposits/{tx}/assign", data={"resident_id": rid})  # defaults to deposit by category
    assert status(conn, "Check Payer")["status"] == "held"
    roll = {x["name"]: x for x in housing.rent_roll(conn, "2026-12", today=TODAY)["rows"]}
    assert roll["Check Payer"]["total_paid"] == 0  # not counted as rent


def test_deposit_fund_and_check_memo_detected(app, client, conn):
    client.post("/upload/giving", data={"files": (io.BytesIO(
        b"Date,Name,Fund,Amount\n2026-12-01,Ann Lee,Security Deposit,475\n2026-12-01,Ann Lee,Rent,475\n"), "pc.csv")},
        content_type="multipart/form-data")
    kinds = dict(conn.execute("SELECT fund, kind FROM donations").fetchall())
    assert kinds == {"Security Deposit": "deposit", "Rent": "rent"}
    from treasurer.checks import guess_kind
    assert guess_kind(conn, "Somebody", "security deposit") == "deposit"


def test_upgrade_ignores_residents_already_moved_out(app, conn):
    conn.execute("INSERT INTO residents(name, room_id, move_in, move_out) VALUES ('Long Gone', ?, '2024-08-15', '2025-05-10')",
                 (room(conn, "Unit 5"),))
    conn.execute("DELETE FROM settings WHERE key='deposits_v1'")
    conn.commit()
    init_db(conn)
    assert status(conn, "Long Gone")["status"] == "none"
    assert housing.deposits_overview(conn, TODAY)["refunds_due"] == []
