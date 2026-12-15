"""A student who hasn't moved in yet isn't reported as owing a deposit, but is
still tracked on the Housing tab."""
from datetime import date, timedelta

import pytest

from treasurer.db import connect
from treasurer.reports import build_report


@pytest.fixture
def conn(app):
    return connect(app.config["DATABASE"])


def room(conn, unit, rm="Room A"):
    return conn.execute("SELECT id FROM rooms WHERE unit=? AND room=?", (unit, rm)).fetchone()[0]


def test_future_resident_not_on_report_but_on_housing_tab(app, client, conn):
    today = date.today()
    later = (today + timedelta(days=20)).isoformat()
    earlier = (today - timedelta(days=3)).isoformat()
    conn.execute("INSERT INTO residents(name, room_id, move_in, deposit_due) VALUES ('Future Student', ?, ?, 475)",
                 (room(conn, "Unit 2"), later))
    conn.execute("INSERT INTO residents(name, room_id, move_in, deposit_due) VALUES ('Current Student', ?, ?, 475)",
                 (room(conn, "Unit 3"), earlier))
    conn.commit()
    month = today.strftime("%Y-%m")
    hs = build_report(conn, month)["housing"]
    assert hs["deposits_owed_names"] == ["Current Student"] and hs["deposits_owed"] == 1
    page = client.get(f"/reports/{month}").data.decode()
    assert "Current Student" in page and "Future Student" not in page
    # A past month's report doesn't list someone who moved in after it
    prev = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    if earlier[:7] == month:
        assert build_report(conn, prev)["housing"]["deposits_owed_names"] == []
    # Housing tab still tracks the deposit we're waiting on
    dep = client.get("/housing/deposits").data.decode()
    assert "Future Student" in dep and "waiting" in dep and f"moves in {later}" in dep
    assert "1 moving in later" in dep
    # Dashboard reminder counts only the student living here
    home = client.get("/").data.decode()
    assert "1 resident still owes a security deposit" in home
