import io

from treasurer.db import connect
from treasurer.year_end import year_data
from conftest import sample


def save(client, conn, **budgets):
    """budgets: name -> (monthly, annual) strings, as typed in Settings."""
    form = {"action": "budgets"}
    for (name,) in conn.execute("SELECT name FROM categories"):
        form[f"receipt_{name}"] = "on"
    for name, (m, a) in budgets.items():
        form[f"budget_{name}"], form[f"annual_{name}"] = m, a
    client.post("/settings", data=form)


def row(conn, name):
    return conn.execute("SELECT monthly_budget, annual_budget FROM categories WHERE name=?", (name,)).fetchone()


def test_annual_defaults_to_monthly_times_12_and_can_be_set(app, client):
    conn = connect(app.config["DATABASE"])
    save(client, conn, **{"Food & Fellowship": ("250", ""), "Retreats & Travel": ("100", "3000"),
                          "Insurance": ("310", "3720.00")})
    assert tuple(row(conn, "Food & Fellowship")) == (250, None)    # follows monthly
    assert tuple(row(conn, "Retreats & Travel")) == (100, 3000)    # set by hand
    assert tuple(row(conn, "Insurance")) == (310, None)            # = monthly x 12, so still follows
    page = client.get("/settings").data.decode()
    food = page.split('name="annual_Food &amp; Fellowship"')[1].split(">")[0]
    assert 'value="3000.00"' in food and 'data-custom=""' in food
    retreat = page.split('name="annual_Retreats &amp; Travel"')[1].split("</td>")[0]
    assert 'value="3000.00"' in retreat and "custom" in retreat
    # Changing the monthly budget moves a default annual budget, not a custom one
    save(client, conn, **{"Food & Fellowship": ("300", "3000.00"), "Retreats & Travel": ("150", "3000.00")})
    assert tuple(row(conn, "Food & Fellowship")) == (300, 3000)  # 3000 typed while monthly became 300 -> custom
    save(client, conn, **{"Food & Fellowship": ("300", ""), "Retreats & Travel": ("150", "3000.00")})
    assert tuple(row(conn, "Food & Fellowship")) == (300, None)  # cleared -> back to monthly x 12
    assert tuple(row(conn, "Retreats & Travel")) == (150, 3000)


def test_year_end_uses_annual_budget(app, client):
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv")},
                content_type="multipart/form-data")
    conn = connect(app.config["DATABASE"])
    save(client, conn, **{"Food & Fellowship": ("250", "2400"), "Staff & Payroll": ("2400", "")})
    d = year_data(conn, "2026-01")
    m = d["budget_months"]
    food = next(l for l in d["expenses"] if l["name"] == "Food & Fellowship")
    payroll = next(l for l in d["expenses"] if l["name"] == "Staff & Payroll")
    assert food["budget"] == round(2400 * m / 12, 2)          # the annual amount chosen
    assert payroll["budget"] == round(2400 * 12 * m / 12, 2)  # monthly x 12
    assert d["budget_totals"]["expense_budget"] == round(food["budget"] + payroll["budget"], 2)
