"""When a resident covers the processing fee, the extra pays the fee: it isn't
rent income and doesn't give them a credit."""
import io
from datetime import datetime, timezone

from treasurer import housing, planning_center as pco
from treasurer.db import connect, infer_fee_covered
from treasurer.reports import build_report, period_totals
from test_planning_center_sync import api, donation  # noqa: F401 (fixture)


def resident(conn, name, unit="Unit 2"):
    room = conn.execute("SELECT id FROM rooms WHERE unit=? AND room='Room A'", (unit,)).fetchone()[0]
    conn.execute("INSERT INTO residents(name, room_id, move_in) VALUES (?, ?, '2026-10-01')", (name, room))
    conn.commit()


def status(conn, name, month="2026-12"):
    return next(r for r in housing.rent_roll(conn, month, today="2026-12-20")["rows"] if r["name"] == name)


def test_planning_center_covered_fee_not_credited(app, client, api):
    conn = connect(app.config["DATABASE"])
    resident(conn, "Cristian Diego")
    # $475 rent each month, fee covered: $485.75 charged, $10.75 fee
    api.donations = [donation(str(i), 48575, -1075, f"2026-{m}-03T12:00:00Z", person="p2",
                              desigs=[(f"d{i}", 48575, -1075, "900001")]) for i, m in enumerate(("10", "11", "12"))]
    for d, _ in api.donations:
        d["attributes"]["fee_covered"] = True
    client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET",
                                          "start": "2026-10-01"})
    pco.sync(conn, app.secret_key, now=datetime(2026, 12, 6, tzinfo=timezone.utc))
    led = status(conn, "Cristian Diego")
    assert led["status"] == "paid" and led["balance"] == 0.0     # no $32.25 credit
    assert led["total_paid"] == 1425.0
    assert "fee too" in led["payments"][0]["how"]
    t = period_totals(conn, "2026-12-01", "2026-12-31")
    assert t["other_income"]["Student Housing Rent"] == 475.0
    assert t["online_giving_fees"] == 0.0                         # the resident paid it
    assert t["online_giving_net"] == 475.0                        # matches the payout
    rep = build_report(conn, "2026-12")
    assert rep["rent"]["by_payer"][0]["amount"] == 475.0


def test_fee_not_covered_still_counts_full_rent(app, client, api):
    conn = connect(app.config["DATABASE"])
    resident(conn, "Cristian Diego")
    api.donations = [donation("1", 47500, -1050, "2026-12-03T12:00:00Z", person="p2",
                              desigs=[("d1", 47500, -1050, "900001")])]
    client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET",
                                          "start": "2026-12-01"})
    pco.sync(conn, app.secret_key, now=datetime(2026, 12, 6, tzinfo=timezone.utc))
    t = period_totals(conn, "2026-12-01", "2026-12-31")
    assert t["other_income"]["Student Housing Rent"] == 475.0 and t["online_giving_fees"] == 10.5


def test_uploaded_payments_inferred(app):
    conn = connect(app.config["DATABASE"])
    rows = [("2026-11-03", 485.24, 10.24, "rent"),   # covered: $475.00 after fees
            ("2026-11-04", 475.00, 10.53, "rent"),   # not covered
            ("2026-11-05", 102.50, 2.50, "gift")]    # gifts left as given
    for i, (d, g, f, k) in enumerate(rows):
        conn.execute("INSERT INTO donations(date, gross, fee, net, donor, fund, kind, fingerprint) "
                     "VALUES (?,?,?,?,?,?,?,?)", (d, g, f, round(g - f, 2), f"P{i}", "Rent", k, f"x{i}"))
    infer_fee_covered(conn)
    assert [r[0] for r in conn.execute("SELECT fee_covered FROM donations ORDER BY id")] == [1, None, None]


def test_upgrade_redownloads_planning_center(app):
    from treasurer.db import init_db, set_setting, get_setting
    conn = connect(app.config["DATABASE"])
    set_setting(conn, "pco_synced_through", "2026-12-01T00:00:00")
    conn.commit()
    conn.execute("ALTER TABLE donations DROP COLUMN fee_covered")
    init_db(conn)
    assert get_setting(conn, "pco_synced_through") is None
