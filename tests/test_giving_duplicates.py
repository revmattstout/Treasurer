"""Same Planning Center payments uploaded twice: once with the platform picked
and once without, with different fee figures (reported from the live app)."""
import io

from treasurer import dedupe
from treasurer.db import connect

FIRST = """Received At,Person Name,Fund,Payment Method,Amount,Fee,Net
2026-12-03,Mattis Ahlgrimm,General,ach,475.00,0.00,475.00
2026-12-03,Heaven Poole,Rent,card,475.00,10.51,464.49
2026-12-02,David Cooper,Rent,ach,450.30,0.00,450.30
2026-12-01,Jeanne Lindsey,General,ach,100.00,0.30,99.70
"""
SECOND = """Received At,Person Name,Fund,Payment Method,Amount,Fee,Net
2026-12-04,Cristian Diego,Rent,ach,475.00,0.30,474.70
2026-12-03,Mattis Ahlgrimm,General,ach,475.00,0.30,474.70
2026-12-03,Heaven Poole,Rent,card,475.00,10.51,464.49
2026-12-02,David Cooper,Rent,ach,450.30,0.30,450.00
2026-12-01,Jeanne Lindsey,General,ach,100.00,0.30,99.70
"""


def upload(client, text, platform=""):
    return client.post("/upload/giving", data={"files": (io.BytesIO(text.encode()), "pc.csv"), "platform": platform},
                       content_type="multipart/form-data", follow_redirects=True)


def test_reupload_without_platform_is_not_duplicated(app, client):
    upload(client, FIRST, "Planning Center")
    r = upload(client, SECOND)  # platform not picked this time
    assert b"imported 0 gifts and 1 rent payments; 4 already on file" in r.data
    conn = connect(app.config["DATABASE"])
    assert conn.execute("SELECT COUNT(*) FROM donations").fetchone()[0] == 5
    # Fees refreshed from the newer file
    assert conn.execute("SELECT fee, net FROM donations WHERE donor='David Cooper'").fetchone()[:] == (0.30, 450.00)
    assert dedupe.giving_duplicates(conn) == []


def test_two_identical_payments_same_day_stay_two(app, client):
    text = "Date,Name,Fund,Amount\n2026-12-01,Ann Lee,General,25\n2026-12-01,Ann Lee,General,25\n"
    upload(client, text)
    upload(client, text)
    conn = connect(app.config["DATABASE"])
    assert conn.execute("SELECT COUNT(*) FROM donations").fetchone()[0] == 2
    assert dedupe.giving_duplicates(conn) == []


def test_cleanup_existing_duplicates_keeps_hand_changes(app, client):
    conn = connect(app.config["DATABASE"])
    # Recreate the live data: both uploads were stored (before this fix)
    for imp, (text, platform) in enumerate(((FIRST, "Planning Center"), (SECOND, None)), start=1):
        conn.execute("INSERT INTO imports(id, kind, filename) VALUES (?, 'giving', 'pc.csv')", (imp,))
        for i, line in enumerate(text.strip().splitlines()[1:]):
            d, name, fund, method, gross, fee, net = line.split(",")
            kind = "rent" if fund == "Rent" else "gift"
            conn.execute("INSERT INTO donations(date, donor, fund, method, gross, fee, net, platform, kind, import_id, "
                         "fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (d, name, fund, method, float(gross), float(fee), float(net), platform, kind, imp, f"{imp}-{i}"))
    # Mattis's first copy was switched to Rent by hand
    conn.execute("UPDATE donations SET kind='rent', kind_source='manual' WHERE donor='Mattis Ahlgrimm' AND import_id=1")
    conn.commit()
    groups = dedupe.giving_duplicates(conn)
    assert sorted(g["keep"]["donor"] for g in groups) == ["David Cooper", "Heaven Poole", "Jeanne Lindsey", "Mattis Ahlgrimm"]
    page = client.get("/duplicates").data.decode()
    assert "Online gifts and rent payments imported twice" in page and "Mattis Ahlgrimm" in page
    assert b"4 transactions appear twice" in client.get("/").data
    ids = [r["id"] for g in groups for r in g["remove"]]
    r = client.post("/duplicates", data={"what": "giving", "gift": ids}, follow_redirects=True)
    assert b"Removed 4 duplicate online payments" in r.data
    rows = conn.execute("SELECT donor, kind, kind_source FROM donations ORDER BY donor").fetchall()
    assert len(rows) == 5
    assert tuple(next(r for r in rows if r["donor"] == "Mattis Ahlgrimm")) == ("Mattis Ahlgrimm", "rent", "manual")
    assert dedupe.giving_duplicates(conn) == []
