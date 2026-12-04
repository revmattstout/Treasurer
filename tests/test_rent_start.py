"""Returning residents whose move-in predates the app's payment records
(reported from the live app: paid students shown as 'not paid' with
thousands owed)."""
import pytest

from treasurer import housing
from treasurer.db import connect, set_setting

TODAY = "2026-12-04"


@pytest.fixture
def conn(app):
    c = connect(app.config["DATABASE"])
    for name, unit, move_in in (("Addeline Wright", "Unit 1", "2025-08-15"),
                                ("David Cooper", "Unit 2", "2024-08-15"),
                                ("William Njoku", "Unit 3", "2026-08-15")):
        rid = c.execute("SELECT id FROM rooms WHERE unit=? AND room='Room A'", (unit,)).fetchone()[0]
        c.execute("INSERT INTO residents(name, room_id, move_in) VALUES (?,?,?)", (name, rid, move_in))
    for i, (name, d, amt) in enumerate((("Addeline Wright", "2026-12-01", 375), ("David Cooper", "2026-12-02", 475))):
        c.execute("INSERT INTO donations(date, gross, fee, net, donor, fund, kind, fingerprint) "
                  "VALUES (?,?,0,?,?, 'Rent', 'rent', ?)", (d, amt, amt, name, f"p{i}"))
    c.commit()
    return c


def roll(conn, month="2026-12"):
    return {r["name"]: r for r in housing.rent_roll(conn, month, today=TODAY)["rows"]}


def test_payment_counts_for_the_current_month(conn):
    assert housing.tracking_start(conn) == "2026-12"   # earliest rent payment on record
    r = roll(conn)
    assert r["Addeline Wright"]["status"] == "paid" and r["Addeline Wright"]["balance"] == 0
    assert r["David Cooper"]["status"] == "paid"
    assert r["William Njoku"]["status"] == "unpaid" and r["William Njoku"]["balance"] == -475  # Dec only


def test_opening_balance(conn):
    conn.execute("UPDATE residents SET opening_balance=750 WHERE name='Addeline Wright'")  # owed from before
    conn.execute("UPDATE residents SET opening_balance=-475 WHERE name='William Njoku'")   # had paid ahead
    conn.commit()
    r = roll(conn)
    a = r["Addeline Wright"]
    assert a["status"] == "unpaid" and a["balance"] == -750  # her $375 went to the old balance first
    assert r["William Njoku"]["status"] == "paid" and r["William Njoku"]["balance"] == 0


def test_chosen_start_month_and_details(app, client, conn):
    client.post("/housing/rent?month=2026-12", data={"action": "tracking_start", "start": "2026-11"})
    assert housing.tracking_start(conn) == "2026-11"
    r = roll(conn)
    assert r["Addeline Wright"]["status"] == "unpaid" and r["Addeline Wright"]["paid_through"] == "2026-11"
    page = client.get("/housing/rent?month=2026-12").data.decode()
    assert "Rent is counted from <b>November 2026</b>" in page and "Months charged" in page
    assert "Payments credited" in page and "2026-12-01" in page
    client.post("/housing/rent?month=2026-12", data={"action": "tracking_start", "start": ""})
    assert housing.tracking_start(conn) == "2026-12"


def test_opening_balance_saved_from_edit_form(app, client, conn):
    rid = conn.execute("SELECT id, name, move_in FROM residents WHERE name='William Njoku'").fetchone()
    client.post("/housing", data={"action": "edit_resident", "id": rid["id"], "name": rid["name"],
                                  "move_in": rid["move_in"], "opening_balance": "-475.00"})
    assert conn.execute("SELECT opening_balance FROM residents WHERE id=?", (rid["id"],)).fetchone()[0] == -475
