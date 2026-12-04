import io

from treasurer.db import connect
from treasurer.reports import build_report
from conftest import sample


def load(client):
    return client.post("/upload/giving", data={"files": (io.BytesIO(sample("planning_center_sample.csv")), "pc.csv")},
                       content_type="multipart/form-data", follow_redirects=True)


def test_mark_general_fund_payment_as_rent(app, client):
    load(client)
    conn = connect(app.config["DATABASE"])
    # Sam Rivera paid $100 to "General Fund" but it was really rent
    d = conn.execute("SELECT * FROM donations WHERE donor='Sam Rivera'").fetchone()
    assert d["kind"] == "gift"
    before = build_report(conn, "2026-10")
    r = client.post(f"/donations/{d['id']}/kind", data={"kind": "rent"}, follow_redirects=True)
    assert b"now counts as rent" in r.data
    after = build_report(conn, "2026-10")
    assert after["rent"]["total"] == before["rent"]["total"] + 100
    assert after["giving"]["total"] == before["giving"]["total"] - 100
    assert after["summary"]["income"] == before["summary"]["income"]  # moved, not added
    assert "Sam Rivera" in [p["name"] for p in after["rent"]["by_payer"]]
    page = client.get("/donations").data.decode()
    assert "changed" in page and "undo" in page

    # Survives re-importing the same file and changing the rent fund names
    load(client)
    client.post("/settings", data={"action": "rent_funds", "rent_funds": "Rent, Housing"})
    assert conn.execute("SELECT kind FROM donations WHERE id=?", (d["id"],)).fetchone()[0] == "rent"

    # Undo goes back to sorting by fund
    client.post(f"/donations/{d['id']}/kind", data={"kind": "auto"})
    row = conn.execute("SELECT kind, kind_source FROM donations WHERE id=?", (d["id"],)).fetchone()
    assert tuple(row) == ("gift", None)


def test_mark_rent_fund_payment_as_gift(app, client):
    load(client)
    conn = connect(app.config["DATABASE"])
    d = conn.execute("SELECT id FROM donations WHERE donor='Avery Brooks'").fetchone()
    client.post(f"/donations/{d['id']}/kind", data={"kind": "gift"})
    rep = build_report(conn, "2026-10")
    assert "Avery Brooks" not in [p["name"] for p in rep["rent"]["by_payer"]]
