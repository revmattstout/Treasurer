import json
import urllib.parse
from datetime import datetime, timezone

import pytest

from treasurer import simplefin
from treasurer.db import connect, get_setting
from test_simplefin import TOKEN, ts


class StaleBridge:
    """SimpleFIN still answering, but its data from the bank stopped on Dec 2."""
    def __init__(self):
        self.txns = [{"id": "a", "posted": ts("2026-11-28"), "amount": "-20.00", "description": "PUBLIX"},
                     {"id": "b", "posted": ts("2026-12-02"), "amount": "-30.00", "description": "HOME DEPOT"}]
        self.balance_date = ts("2026-12-02")

    def __call__(self, method, url, auth=None):
        if method == "POST":
            return 200, "https://u:p@beta-bridge.simplefin.org/simplefin"
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        lo, hi = int(q["start-date"]), int(q["end-date"])
        return 200, json.dumps({"errors": [], "accounts": [{
            "org": {"name": "Bank"}, "id": "ACC", "name": "Operating Checking", "balance": "1000.00",
            "balance-date": self.balance_date, "transactions": [t for t in self.txns if lo <= t["posted"] < hi]}]})


@pytest.fixture
def bridge(monkeypatch):
    b = StaleBridge()
    monkeypatch.setattr(simplefin, "http", b)
    return b


def test_stale_bank_data_is_reported(app, client, bridge):
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE simplefin_accounts SET start_date='2026-11-20'")
    conn.commit()
    r = simplefin.sync(conn, app.secret_key, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert r["added"] == 2
    assert any("No new data from the bank" in e and "December 2" in e for e in r["errors"])
    assert "Operating Checking: 2 returned, newest 2026-12-02, bank data as of 2026-12-02" in r["details"]
    a = conn.execute("SELECT newest_txn, returned_count FROM simplefin_accounts").fetchone()
    assert tuple(a) == ("2026-12-02", 2)
    # Shown on the dashboard and the bank page
    assert b"Bank connection needs attention" in client.get("/").data
    page = client.get("/bank").data.decode()
    assert "No new data from the bank" in page and "newest transaction 2026-12-02" in page


def test_fresh_data_no_warning(app, client, bridge):
    bridge.balance_date = ts("2026-12-07")
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    r = simplefin.sync(conn, app.secret_key, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert not any("No new data" in e for e in r["errors"])
    assert get_setting(conn, "simplefin_last_error") == ""


def test_redownload_picks_up_late_arrivals(app, client, bridge):
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE simplefin_accounts SET start_date='2026-11-20'")
    conn.commit()
    simplefin.sync(conn, app.secret_key, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
    conn.execute("UPDATE simplefin_accounts SET last_synced='2026-12-20'")  # pretend it synced much later
    conn.commit()
    # A transaction appears at SimpleFIN with an old posted date (outside the normal overlap)
    bridge.txns.append({"id": "c", "posted": ts("2026-11-25"), "amount": "-12.00", "description": "SERVICE CHARGE"})
    later = datetime(2026, 12, 21, tzinfo=timezone.utc)
    assert simplefin.sync(conn, app.secret_key, now=later)["added"] == 0
    r = simplefin.sync(conn, app.secret_key, now=later, lookback_days=45)
    assert r["added"] == 1
    assert simplefin.sync(conn, app.secret_key, now=later, lookback_days=45)["added"] == 0  # no duplicates
