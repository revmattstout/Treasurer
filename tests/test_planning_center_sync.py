import io
import urllib.parse
from datetime import datetime, timezone

import pytest

from treasurer import planning_center as pco
from treasurer.db import connect, get_setting


def donation(did, cents, fee, received, status="succeeded", refunded=False, person="p1", desigs=None):
    desigs = desigs or [(f"d{did}", cents, fee, "454985")]
    return ({"type": "Donation", "id": did,
             "attributes": {"amount_cents": cents, "fee_cents": fee, "received_at": received, "payment_method": "ach",
                            "payment_status": status, "refunded": refunded, "updated_at": received},
             "relationships": {"person": {"data": {"type": "Person", "id": person} if person else None},
                               "designations": {"data": [{"type": "Designation", "id": x[0]} for x in desigs]}}},
            [{"type": "Designation", "id": x[0], "attributes": {"amount_cents": x[1], "fee_cents": x[2]},
              "relationships": {"fund": {"data": {"type": "Fund", "id": x[3]}}}} for x in desigs])


class FakePCO:
    def __init__(self):
        self.donations = []
        self.people = {"p1": ("Jeanne", "Lindsey"), "p2": ("Cristian", "Diego"), "p3": ("Riley", "Patel")}
        self.calls = []
        self.good = ("APPID", "SECRET")
        self.org = "VSU Wesley Foundation"

    def __call__(self, url, auth):
        self.calls.append(url)
        if tuple(auth) != self.good:
            raise pco.PCOError("Planning Center rejected the application ID or secret.")
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path in ("/giving/v2", "/people/v2"):
            return {"data": {"type": "Organization", "attributes": {"name": self.org}}}
        if u.path == "/giving/v2/funds":
            return {"data": [{"type": "Fund", "id": "454985", "attributes": {"name": "General"}},
                             {"type": "Fund", "id": "454986", "attributes": {"name": "Missions"}},
                             {"type": "Fund", "id": "900001", "attributes": {"name": "Rent"}}], "links": {}}
        if u.path.startswith("/giving/v2/people/"):
            first, last = self.people[u.path.rsplit("/", 1)[1]]
            return {"data": {"type": "Person", "attributes": {"first_name": first, "last_name": last}}}
        if u.path == "/giving/v2/donations":
            rows = self.donations
            if "where[received_at][gte]" in q:
                rows = [r for r in rows if r[0]["attributes"]["received_at"] >= q["where[received_at][gte]"]]
            if "where[updated_at][gte]" in q:
                rows = [r for r in rows if r[0]["attributes"]["updated_at"] >= q["where[updated_at][gte]"]]
            return {"data": [r[0] for r in rows], "included": [i for r in rows for i in r[1]], "links": {}}
        raise AssertionError(url)


@pytest.fixture
def api(monkeypatch):
    f = FakePCO()
    monkeypatch.setattr(pco, "http_get", f)
    return f


def test_connect_rejects_bad_token_and_stores_encrypted(app, client, api):
    r = client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "WRONG"},
                    follow_redirects=True)
    assert b"rejected the application ID or secret" in r.data
    client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET",
                                          "start": "2026-11-01"})
    conn = connect(app.config["DATABASE"])
    stored = get_setting(conn, "pco_credentials")
    assert stored and "SECRET" not in stored
    assert pco.credentials(conn, app.secret_key) == ("APPID", "SECRET")
    assert "✓ Connected" in client.get("/planning-center").data.decode()


def test_sync_imports_succeeded_gifts_by_fund(app, client, api):
    api.donations = [
        donation("1", 4400, -30, "2026-12-01T15:52:28Z"),                                   # Jeanne, General
        donation("2", 47703, -30, "2026-12-05T12:12:59Z", status="pending", person="p2"),   # not cleared yet
        donation("3", 10000, -320, "2026-12-02T03:30:00Z", person="p3",                     # split, evening (ET)
                 desigs=[("d3a", 7500, -240, "900001"), ("d3b", 2500, -80, "454986")]),
    ]
    client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET",
                                          "start": "2026-11-01"})
    conn = connect(app.config["DATABASE"])
    r = pco.sync(conn, app.secret_key, now=datetime(2026, 12, 6, tzinfo=timezone.utc))
    assert r["added"] == 3
    rows = {(x["donor"], x["fund"]): x for x in conn.execute("SELECT * FROM donations")}
    j = rows[("Jeanne Lindsey", "General")]
    assert (j["date"], j["gross"], j["fee"], j["net"], j["kind"]) == ("2026-12-01", 44.0, 0.30, 43.70, "gift")
    rent = rows[("Riley Patel", "Rent")]
    assert rent["date"] == "2026-12-01" and rent["gross"] == 75.0 and rent["kind"] == "rent"  # local date
    assert rows[("Riley Patel", "Missions")]["gross"] == 25.0
    assert not any(k[0] == "Cristian Diego" for k in rows)  # pending
    people_calls = [c for c in api.calls if "/people/" in c]
    assert len(people_calls) == 2  # each person looked up once


def test_pending_then_succeeded_refunds_and_manual_kind_kept(app, client, api):
    api.donations = [donation("2", 47500, -30, "2026-12-05T12:12:59Z", status="pending", person="p2"),
                     donation("1", 4400, -30, "2026-12-01T15:52:28Z")]
    client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET",
                                          "start": "2026-11-01"})
    conn = connect(app.config["DATABASE"])
    pco.sync(conn, app.secret_key, now=datetime(2026, 12, 6, tzinfo=timezone.utc))
    # The treasurer marks Jeanne's gift as rent
    jid = conn.execute("SELECT id FROM donations WHERE donor='Jeanne Lindsey'").fetchone()[0]
    client.post(f"/donations/{jid}/kind", data={"kind": "rent"})
    # Two days later: Cristian's ACH cleared, Jeanne's gift was edited
    api.donations[0][0]["attributes"].update(payment_status="succeeded", updated_at="2026-12-07T12:00:00Z")
    api.donations[1][0]["attributes"]["updated_at"] = "2026-12-07T13:00:00Z"
    r = pco.sync(conn, app.secret_key, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert r["added"] == 1 and r["updated"] == 1
    assert conn.execute("SELECT kind, kind_source FROM donations WHERE id=?", (jid,)).fetchone()[:] == ("rent", "manual")
    # Then Cristian's payment is refunded
    api.donations[0][0]["attributes"].update(refunded=True, updated_at="2026-12-09T09:00:00Z")
    r = pco.sync(conn, app.secret_key, now=datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert r["removed"] == 1
    assert conn.execute("SELECT COUNT(*) FROM donations WHERE donor='Cristian Diego'").fetchone()[0] == 0


def test_adopts_gifts_already_uploaded_from_export(app, client, api):
    client.post("/upload/giving", data={"files": (io.BytesIO(
        b"Received At,Person Name,Fund,Amount,Fee,Net\n2026-12-01,Jeanne Lindsey,General,44.00,0.30,43.70\n"),
        "pc.csv"), "platform": "Planning Center"}, content_type="multipart/form-data")
    api.donations = [donation("1", 4400, -30, "2026-12-01T15:52:28Z")]
    client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET",
                                          "start": "2026-11-01"})
    conn = connect(app.config["DATABASE"])
    r = pco.sync(conn, app.secret_key, now=datetime(2026, 12, 6, tzinfo=timezone.utc))
    assert (r["added"], r["adopted"]) == (0, 1)
    assert conn.execute("SELECT COUNT(*), MIN(fingerprint) FROM donations").fetchone()[:] == (1, "pco:d1")


def test_resident_payment_flagged_on_giving_page(app, client, api):
    conn = connect(app.config["DATABASE"])
    room = conn.execute("SELECT id FROM rooms WHERE unit='Unit 2' AND room='Room A'").fetchone()[0]
    conn.execute("INSERT INTO residents(name, room_id, move_in) VALUES ('Cristian Diego', ?, '2026-12-01')", (room,))
    conn.commit()
    api.donations = [donation("2", 47500, -30, "2026-12-05T12:12:59Z", person="p2")]
    client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET",
                                          "start": "2026-11-01"})
    pco.sync(conn, app.secret_key, now=datetime(2026, 12, 6, tzinfo=timezone.utc))
    page = client.get("/donations").data.decode()
    assert "Cristian Diego" in page and ">resident</span>" in page


def test_token_from_another_organization_imports_nothing_until_confirmed(app, client, api):
    """A login that belongs to both a church (Mosaic UMC) and the Wesley Foundation
    can create a token in the wrong organization; its donors must not be imported."""
    api.org = "Mosaic UMC"
    api.donations = [donation("1", 4400, -30, "2026-12-01T15:52:28Z")]
    r = client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET",
                                              "start": "2026-11-01"}, follow_redirects=True)
    assert "the token belongs to “Mosaic UMC”".encode() in r.data
    page = client.get("/planning-center").data.decode()
    assert "Check the organization before syncing" in page and "Mosaic UMC" in page
    conn = connect(app.config["DATABASE"])
    with pytest.raises(pco.PCOError, match="Mosaic UMC"):
        pco.sync(conn, app.secret_key)
    assert conn.execute("SELECT COUNT(*) FROM donations").fetchone()[0] == 0
    assert not [c for c in api.calls if "/donations" in c]  # never even asked for Mosaic's donations
    # Background sync records it for the dashboard instead of importing
    pco.run_if_due(conn, app.secret_key, lambda m: None)
    assert b"Planning Center connection needs attention" in client.get("/").data
    # Explicit confirmation allows syncing (for an organization with a different name)
    client.post("/planning-center", data={"action": "confirm_org"})
    assert pco.sync(conn, app.secret_key, now=datetime(2026, 12, 6, tzinfo=timezone.utc))["added"] == 1


def test_wesley_token_needs_no_confirmation(app, client, api):
    client.post("/planning-center", data={"action": "connect", "app_id": "APPID", "secret": "SECRET"})
    page = client.get("/planning-center").data.decode()
    assert "Connected to VSU Wesley Foundation" in page and "Check the organization" not in page
