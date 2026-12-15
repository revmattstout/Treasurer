from treasurer.db import connect


def add(c, d, desc, amt, cat):
    c.execute("INSERT INTO transactions(date, description, amount, category, fingerprint) VALUES (?,?,?,?,?)",
              (d, desc, amt, cat, desc + d))


def test_filter_by_category_and_heading(app, client):
    c = connect(app.config["DATABASE"])
    add(c, "2026-12-02", "GEORGIA POWER", -210.0, "Electric Bill")
    add(c, "2026-12-03", "SPECTRUM", -80.0, "Internet")
    add(c, "2026-12-04", "KROGER", -45.0, None)
    c.commit()
    page = client.get("/transactions?cat=Electric+Bill").get_data(as_text=True)
    assert "GEORGIA POWER" in page and "SPECTRUM" not in page and "1 transaction</b>" in page
    page = client.get("/transactions?cat=Facilities+%26+Utilities").get_data(as_text=True)
    assert "GEORGIA POWER" in page and "SPECTRUM" in page and "KROGER" not in page
    assert "2 transactions</b>" in page and "290.00" in page
    page = client.get("/transactions").get_data(as_text=True)
    assert "KROGER" in page and "All of Facilities &amp; Utilities" in page
