"""Summers used to be half price (through summer 2026). A summer payment made
before rent tracking starts pays that summer month instead of becoming a credit."""
import pytest

from treasurer import housing
from treasurer.db import connect, set_setting

TODAY = "2026-12-04"


@pytest.fixture
def conn(app):
    c = connect(app.config["DATABASE"])
    rid = c.execute("SELECT id FROM rooms WHERE unit='Unit 1' AND room='Room A'").fetchone()[0]
    c.execute("INSERT INTO residents(name, room_id, move_in) VALUES ('Addeline Wright', ?, '2025-08-15')", (rid,))
    c.commit()
    return c


def pay(c, d, amt, key):
    c.execute("INSERT INTO donations(date, gross, fee, net, donor, fund, kind, fingerprint) "
              "VALUES (?,?,0,?, 'Addeline Wright', 'Rent', 'rent', ?)", (d, amt, amt, key))
    c.commit()


def row(c, month="2026-12"):
    return next(r for r in housing.rent_roll(c, month, today=TODAY)["rows"] if r["name"] == "Addeline Wright")


def test_july_half_rent_pays_july_not_credit(conn):
    set_setting(conn, "rent_tracking_start", "2026-08")
    pay(conn, "2026-07-02", 187.5, "jul")
    for i, m in enumerate(("08", "09", "10", "11", "12")):
        pay(conn, f"2026-{m}-01", 375, f"m{i}")
    r = row(conn)
    assert r["balance"] == 0 and r["status"] == "paid"
    jul = next(m for m in r["months"] if m["month"] == "2026-07")
    assert jul["rent"] == 187.5 and jul["status"] == "paid"


def test_july_payment_when_tracking_starts_in_july(conn):
    set_setting(conn, "rent_tracking_start", "2026-07")
    pay(conn, "2026-07-02", 187.5, "jul")
    for i, m in enumerate(("08", "09", "10", "11", "12")):
        pay(conn, f"2026-{m}-01", 375, f"m{i}")
    assert row(conn)["balance"] == 0


def test_full_rent_in_late_july_is_early_august(conn):
    set_setting(conn, "rent_tracking_start", "2026-08")
    pay(conn, "2026-07-28", 375, "early")
    for i, m in enumerate(("09", "10", "11", "12")):
        pay(conn, f"2026-{m}-01", 375, f"m{i}")
    r = row(conn)
    assert r["balance"] == 0
    assert "2026-07" not in [m["month"] for m in r["months"]]


def test_summer_after_policy_ends_is_full_price(conn):
    set_setting(conn, "rent_tracking_start", "2026-08")
    r = housing.rent_roll(conn, "2027-07", today="2027-07-10")["rows"][0]
    assert r["due_this_month"] == 375


def test_policy_setting(conn):
    set_setting(conn, "summer_half_months", "05,06,07")
    assert housing.is_half_price("2026-05", housing.summer_policy(conn))
    set_setting(conn, "summer_half_through", "")
    assert not housing.is_half_price("2026-06", housing.summer_policy(conn))


def test_rent_page_saves_policy(app, client, conn):
    assert b"Half-price summer months" in client.get("/housing/rent").data
    client.post("/housing/rent", data={"action": "summer_policy", "months": ["06", "07", "08"], "through": "2025"})
    assert housing.summer_policy(conn) == ({"06", "07", "08"}, 2025)
