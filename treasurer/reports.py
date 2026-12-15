"""Monthly financial report calculations.

How the numbers fit together
----------------------------
* Online gifts are counted from the giving-platform records (gross amount, by
  fund). The lump-sum payout the platform later deposits in the bank is
  categorized "Online Giving Payout" and *not* counted again as income.
  Platform processing fees show up as an expense.
* Other deposits (cash/check deposits, grants, conference support...) are
  counted from the bank statement by category.
* Expenses come from bank withdrawals by category. A positive transaction
  given an expense category (a refund) reduces that category.
* Transfers between the ministry's own accounts are left out of both.
"""
import csv
import io
from calendar import monthrange
from collections import defaultdict
from datetime import date

from .categorize import rule_pattern_from_description
from .checks import GIFT_CATEGORY, SPLITTABLE, allocation as check_allocation
from .db import CREDITED, RENT_CATEGORY, get_setting, groups

UNCAT_IN = "Uncategorized deposits"
UNCAT_OUT = "Uncategorized withdrawals"
FEES_CATEGORY = "Bank & Processing Fees"


def month_bounds(month):
    y, m = map(int, month.split("-"))
    return date(y, m, 1).isoformat(), date(y, m, monthrange(y, m)[1]).isoformat()


def shift_month(month, delta):
    y, m = map(int, month.split("-"))
    idx = y * 12 + (m - 1) + delta
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def fiscal_year_start(month, start_month):
    y, m = map(int, month.split("-"))
    fy = y if m >= start_month else y - 1
    return f"{fy:04d}-{start_month:02d}"


def months_between(first, last):
    out, cur = [], first
    while cur <= last:
        out.append(cur)
        cur = shift_month(cur, 1)
    return out


def available_months(conn):
    rows = conn.execute(
        "SELECT DISTINCT substr(date,1,7) m FROM transactions "
        "UNION SELECT DISTINCT substr(date,1,7) FROM donations ORDER BY m DESC"
    ).fetchall()
    return [r["m"] for r in rows]


def _kinds(conn):
    return {r["name"]: r["kind"] for r in conn.execute("SELECT name, kind FROM categories")}


def period_totals(conn, start, end):
    """Income and expense totals by line for an inclusive date range."""
    kinds = _kinds(conn)
    income = defaultdict(float)     # line -> amount
    giving_by_fund = defaultdict(float)
    expense = defaultdict(float)
    payouts = transfers = 0.0
    deposits_in = deposits_out = 0.0   # security deposits received / refunded (held, not income)

    alloc = check_allocation(conn, start, end)
    for r in conn.execute(
        "SELECT id, category, amount FROM transactions WHERE date BETWEEN ? AND ?", (start, end)
    ):
        cat, amt = r["category"], r["amount"]
        if r["id"] in alloc and cat in SPLITTABLE and amt > 0:
            # A deposit we have check photos for: count each check as a gift
            # or rent; anything not covered by a photographed check (or checks
            # marked "other") stays with the deposit's own category.
            a = alloc[r["id"]]
            covered = a["gift"] + a["rent"] + a["deposit"] + a["other"]
            scale = min(1.0, amt / covered) if covered else 1.0
            income[GIFT_CATEGORY] += a["gift"] * scale
            income[RENT_CATEGORY] += a["rent"] * scale
            deposits_in += a["deposit"] * scale
            rest = amt - (a["gift"] + a["rent"] + a["deposit"]) * scale
            if rest > 0.004:
                income[cat or UNCAT_IN] += rest
            continue
        kind = kinds.get(cat)
        if kind == "payout":
            payouts += amt
        elif kind == "transfer":
            transfers += amt
        elif kind == "deposit":
            if amt >= 0:
                deposits_in += amt
            else:
                deposits_out += -amt
        elif kind == "income":
            income[cat] += amt
        elif kind in ("expense", "group"):
            expense[cat] += -amt
        elif amt >= 0:
            income[UNCAT_IN] += amt
        else:
            expense[UNCAT_OUT] += -amt

    online = conn.execute(
        # Rent and deposits count what the resident owed; a fee they chose to cover
        # paid that fee, so it's neither rent income nor a fee expense of ours
        f"SELECT kind, fund, SUM(CASE WHEN kind IN ('rent','deposit') THEN {CREDITED} ELSE gross END) gross, "
        "SUM(CASE WHEN kind IN ('rent','deposit') AND fee_covered=1 THEN 0 ELSE fee END) fee, "
        "SUM(net) net, COUNT(*) n "
        "FROM donations WHERE date BETWEEN ? AND ? GROUP BY kind, fund",
        (start, end),
    ).fetchall()
    fees = net = 0.0
    n_gifts = n_rent = 0
    rent_total = 0.0
    for g in online:
        # Fees and payouts cover gifts and rent alike (same platform)
        fees += g["fee"]
        net += g["net"]
        if g["kind"] == "rent":
            rent_total += g["gross"]
            n_rent += g["n"]
        elif g["kind"] == "deposit":
            deposits_in += g["gross"]
        else:
            giving_by_fund[g["fund"]] += g["gross"]
            n_gifts += g["n"]
    if rent_total:
        income[RENT_CATEGORY] += rent_total
    if fees:
        expense[FEES_CATEGORY] += fees
    donors = conn.execute(
        "SELECT COUNT(DISTINCT donor) FROM donations WHERE date BETWEEN ? AND ? "
        "AND kind = 'gift' AND donor != 'Anonymous'", (start, end)
    ).fetchone()[0]
    renters = conn.execute(
        "SELECT COUNT(DISTINCT donor) FROM donations WHERE date BETWEEN ? AND ? AND kind = 'rent'",
        (start, end)).fetchone()[0]

    online_total = sum(giving_by_fund.values())
    total_income = online_total + sum(income.values())
    total_expense = sum(expense.values())
    return {
        "giving_by_fund": dict(giving_by_fund),
        "online_giving_total": round(online_total, 2),
        "online_giving_fees": round(fees, 2),
        "online_giving_net": round(net, 2),
        "gift_count": n_gifts,
        "donor_count": donors,
        "rent_online_total": round(rent_total, 2),
        "rent_payment_count": n_rent,
        "rent_payer_count": renters,
        "other_income": dict(income),
        "expenses": dict(expense),
        "payouts_deposited": round(payouts, 2),
        "deposits_received": round(deposits_in, 2),
        "deposits_refunded": round(deposits_out, 2),
        "transfers_net": round(transfers, 2),
        "total_income": round(total_income, 2),
        "total_expense": round(total_expense, 2),
        "net": round(total_income - total_expense, 2),
    }


def bank_summary(conn, start, end):
    row = conn.execute(
        "SELECT SUM(CASE WHEN amount>0 THEN amount ELSE 0 END) deposits, "
        "SUM(CASE WHEN amount<0 THEN -amount ELSE 0 END) withdrawals, COUNT(*) n "
        "FROM transactions WHERE date BETWEEN ? AND ?", (start, end)
    ).fetchone()
    deposits, withdrawals = row["deposits"] or 0.0, row["withdrawals"] or 0.0
    # Balances are per account; add up the accounts whose statements give one.
    accounts = []
    for a in conn.execute(
        "SELECT COALESCE(account,'') acct, SUM(amount) change FROM transactions "
        "WHERE date BETWEEN ? AND ? GROUP BY acct ORDER BY acct", (start, end)
    ):
        last = conn.execute(
            "SELECT balance FROM transactions WHERE COALESCE(account,'')=? AND date BETWEEN ? AND ? "
            "AND balance IS NOT NULL ORDER BY date DESC, id DESC LIMIT 1", (a["acct"], start, end)
        ).fetchone()
        ending = last["balance"] if last else None
        accounts.append({
            "name": a["acct"] or "Primary account",
            "ending": ending,
            "beginning": round(ending - a["change"], 2) if ending is not None else None,
            "change": round(a["change"], 2),
        })
    known = [a for a in accounts if a["ending"] is not None]
    ending = round(sum(a["ending"] for a in known), 2) if known else None
    beginning = round(sum(a["beginning"] for a in known), 2) if known else None
    return {
        "deposits": round(deposits, 2), "withdrawals": round(withdrawals, 2),
        "transaction_count": row["n"], "beginning_balance": beginning, "ending_balance": ending,
        "accounts": accounts,
        "balance_incomplete": bool(known) and len(known) < len(accounts),
    }


def build_report(conn, month):
    start, end = month_bounds(month)
    prev = shift_month(month, -1)
    p_start, p_end = month_bounds(prev)
    fy_month = int(get_setting(conn, "fiscal_year_start_month", "1"))
    fy_first = fiscal_year_start(month, fy_month)
    fy_start = month_bounds(fy_first)[0]
    fy_months = len(months_between(fy_first, month))
    threshold = float(get_setting(conn, "receipt_required_over", "25") or 0)

    cur = period_totals(conn, start, end)
    prv = period_totals(conn, p_start, p_end)
    ytd = period_totals(conn, fy_start, end)
    budgets = {r["name"]: r["monthly_budget"] for r in
               conn.execute("SELECT name, monthly_budget FROM categories")}

    def lines(key):
        want = "expense" if key == "expenses" else "income"
        kinds = _kinds(conn)
        names = sorted(set(cur[key]) | set(prv[key]) | set(ytd[key]) |
                       {n for n, b in budgets.items() if b and kinds.get(n) == want} |
                       # Every line under a heading shows each month, paid or not
                       ({n for kids in groups(conn).values() for n in kids} if want == "expense" else set()))
        out = []
        for n in names:
            b = budgets.get(n)
            out.append({
                "name": n,
                "amount": round(cur[key].get(n, 0.0), 2),
                "prior": round(prv[key].get(n, 0.0), 2),
                "ytd": round(ytd[key].get(n, 0.0), 2),
                "budget": b,
                "ytd_budget": round(b * fy_months, 2) if b else None,
                # Better / (worse) than budget: more income, or less spending, is better
                "variance": (round(cur[key].get(n, 0.0) - b, 2) if want == "income"
                             else round(b - cur[key].get(n, 0.0), 2)) if b else None,
            })
        # Biggest first; a heading goes by its total
        return nest(conn, out, order=lambda x: -abs(x["amount"]))

    expense_rows = conn.execute(
        "SELECT t.id, t.date, t.description, t.amount, t.category, r.id AS receipt_id, "
        "COALESCE(c.receipt_required, 1) AS receipt_required "
        "FROM transactions t LEFT JOIN receipts r ON r.transaction_id = t.id "
        "LEFT JOIN categories c ON c.name = t.category "
        "WHERE t.date BETWEEN ? AND ? AND t.amount < 0 "
        "AND COALESCE(c.kind,'expense') = 'expense' ORDER BY t.date, t.id", (start, end)
    ).fetchall()
    # Categories marked "no receipt needed" in Settings (e.g. payroll) aren't flagged or counted
    needs_receipt = [r for r in expense_rows if r["receipt_required"]]
    missing = [dict(r) for r in needs_receipt if r["receipt_id"] is None and -r["amount"] >= threshold]
    payees = defaultdict(lambda: [0.0, 0])
    for r in expense_rows:
        p = payees[rule_pattern_from_description(r["description"])]
        p[0] += -r["amount"]
        p[1] += 1
    top_payees = sorted(({"name": k, "amount": round(v[0], 2), "count": v[1]}
                         for k, v in payees.items()), key=lambda x: -x["amount"])[:10]

    uncategorized = [dict(r) for r in conn.execute(
        "SELECT id, date, description, amount FROM transactions "
        "WHERE date BETWEEN ? AND ? AND category IS NULL ORDER BY date", (start, end))]
    unmatched_receipts = conn.execute(
        "SELECT COUNT(*) FROM receipts WHERE transaction_id IS NULL AND "
        "(date IS NULL OR date BETWEEN ? AND ?)", (start, end)).fetchone()[0]

    receipted = sum(1 for r in needs_receipt if r["receipt_id"] is not None)
    income_lines, expense_lines = lines("other_income"), lines("expenses")
    variance_totals = column_variance_totals(income_lines, expense_lines)
    return {
        "month": month,
        "period": {"start": start, "end": end},
        "prior_month": prev,
        "fiscal_year_start": fy_start,
        "summary": {
            "income": cur["total_income"], "expense": cur["total_expense"], "net": cur["net"],
            "prior_income": prv["total_income"], "prior_expense": prv["total_expense"],
            "prior_net": prv["net"],
            "ytd_income": ytd["total_income"], "ytd_expense": ytd["total_expense"],
            "ytd_net": ytd["net"],
            **budget_totals(conn),
            **variance_totals,
        },
        "giving": {
            "by_fund": [{"name": k, "amount": round(cur["giving_by_fund"].get(k, 0.0), 2),
                         "prior": round(prv["giving_by_fund"].get(k, 0.0), 2),
                         "ytd": round(ytd["giving_by_fund"].get(k, 0.0), 2)}
                        for k, v in sorted(ytd["giving_by_fund"].items(),
                                           key=lambda kv: -cur["giving_by_fund"].get(kv[0], 0))],
            "total": cur["online_giving_total"], "fees": cur["online_giving_fees"],
            "net": cur["online_giving_net"], "gifts": cur["gift_count"],
            "donors": cur["donor_count"],
            "average_gift": round(cur["online_giving_total"] / cur["gift_count"], 2)
            if cur["gift_count"] else 0,
            "payouts_deposited": cur["payouts_deposited"],
            "timing_difference": round(cur["online_giving_net"] - cur["payouts_deposited"], 2),
        },
        "rent": {
            "online_total": cur["rent_online_total"],
            "payments": cur["rent_payment_count"],
            "payers": cur["rent_payer_count"],  # online only; see by_payer for checks too
            # Includes any rent checks deposited at the bank and categorized as rent
            "total": round(cur["other_income"].get(RENT_CATEGORY, 0.0), 2),
            "prior": round(prv["other_income"].get(RENT_CATEGORY, 0.0), 2),
            "ytd": round(ytd["other_income"].get(RENT_CATEGORY, 0.0), 2),
            "by_payer": [dict(r) for r in conn.execute(
                "SELECT name, COUNT(*) AS payments, SUM(amount) AS amount, MAX(paid) AS last_paid, "
                "GROUP_CONCAT(DISTINCT how) AS how FROM ("
                f"  SELECT donor AS name, {CREDITED} AS amount, date AS paid, 'online' AS how FROM donations "
                "  WHERE kind='rent' AND date BETWEEN ? AND ? "
                "  UNION ALL "
                "  SELECT COALESCE(c.payer, 'Unknown'), c.amount, t.date, 'check' FROM checks c "
                "  JOIN transactions t ON t.id = c.transaction_id "
                "  WHERE c.kind='rent' AND c.amount IS NOT NULL AND t.date BETWEEN ? AND ?"
                "  UNION ALL "
                "  SELECT r.name, p.amount, t.date, 'bank deposit' FROM rent_payments p "
                "  JOIN residents r ON r.id = p.resident_id JOIN transactions t ON t.id = p.transaction_id "
                "  WHERE t.date BETWEEN ? AND ?"
                ") GROUP BY name ORDER BY name",
                (start, end, start, end, start, end))],
        },
        "checks": check_section(conn, start, end),
        "housing": housing_section(conn, month),
        "other_income": income_lines,
        "expenses": expense_lines,
        "bank": bank_summary(conn, start, end),
        "transfers_net": cur["transfers_net"],
        "receipts": {
            "threshold": threshold,
            "expense_count": len(needs_receipt),
            "exempt_categories": [r[0] for r in conn.execute(
                "SELECT name FROM categories WHERE kind='expense' AND receipt_required=0 ORDER BY name")],
            "receipted_count": receipted,
            "missing": missing,
            "missing_total": round(sum(-r["amount"] for r in missing), 2),
            "unmatched_receipts": unmatched_receipts,
        },
        "top_payees": top_payees,
        "bills": monthly_bills(conn, month),
        "uncategorized": uncategorized,
        "payout_suspects": [dict(t) for t in payout_suspects(conn, start, end)],
    }


def report_for_ai(report):
    """A trimmed copy of the report for the narrative prompt (no donor names)."""
    r = dict(report)
    # Category-level only: no individual purchases, donors or residents
    r["receipts"] = {k: v for k, v in report["receipts"].items() if k != "missing"}
    r["receipts"]["missing_count"] = len(report["receipts"]["missing"])
    r.pop("top_payees", None)
    r["payout_suspects"] = len(report.get("payout_suspects") or [])
    r["rent"] = {k: v for k, v in report["rent"].items() if k != "by_payer"}  # no resident names
    hs = report["housing"]
    r["housing"] = {k: hs[k] for k in ("expected", "occupied", "rooms", "paid_count", "behind_count", "owed",
                                       "deposits_received", "deposits_refunded", "deposits_held",
                                       "deposit_refunds_due", "deposits_owed")}
    c = report["checks"]
    r["checks"] = {k: c[k] for k in ("gift_total", "gift_count", "donor_count", "rent_total", "unmatched_count")}
    r["uncategorized_count"] = len(report["uncategorized"])
    r.pop("uncategorized", None)
    r["bills"] = [{k: b[k] for k in ("name", "status", "amount")} for b in report.get("bills") or []]
    return r


def report_csv_text(conn, month):
    rep = build_report(conn, month)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"{get_setting(conn, 'org_name')} — Monthly Report", month])
    w.writerow([])
    w.writerow(["Section", "Line", "This month", "Fiscal YTD", "Monthly budget", "Better / (worse)"])
    for f in rep["giving"]["by_fund"]:
        w.writerow(["Income: online giving", f["name"], f["amount"], f["ytd"], "", ""])
    blank = lambda v: "" if v is None else v
    for l in rep["other_income"]:
        w.writerow(["Income: other", l["name"], l["amount"], l["ytd"], l["budget"] or "", blank(l["variance"])])
    for l in rep["expenses"]:
        name = f'{l["parent"]}: {l["name"]}' if l.get("level") else l["name"]
        sec = "Expense: subtotal" if l.get("is_group") else "Expense"
        w.writerow([sec, name, l["amount"], l["ytd"], l["budget"] or "", blank(l["variance"])])
    s = rep["summary"]
    w.writerow(["Total", "Income", s["income"], s["ytd_income"], s["income_budget"] or "", blank(s["income_variance"])])
    w.writerow(["Total", "Expenses", s["expense"], s["ytd_expense"], s["expense_budget"] or "",
                blank(s["expense_variance"])])
    w.writerow(["Total", "Net", s["net"], s["ytd_net"], blank(s["net_budget"]), blank(s["net_variance"])])
    w.writerow([])
    w.writerow(["Transactions"])
    w.writerow(["Date", "Description", "Amount", "Category", "Receipt", "Notes"])
    for t in conn.execute(
            "SELECT t.*, r.id rid FROM transactions t LEFT JOIN receipts r ON r.transaction_id=t.id "
            "WHERE substr(t.date,1,7)=? ORDER BY t.date, t.id", (month,)):
        w.writerow([t["date"], t["description"], t["amount"], t["category"] or "Uncategorized",
                    "yes" if t["rid"] else "", t["notes"] or ""])
    if rep["bills"]:
        w.writerow([])
        w.writerow(["Monthly bills"])
        w.writerow(["Bill", "Status", "Paid", "Dates"])
        for b in rep["bills"]:
            w.writerow([b["name"], b["status"], b["amount"] if b["payments"] else "",
                        ", ".join(p["date"] for p in b["payments"])])
    ck = rep["checks"]
    if ck["deposited"] or ck["unmatched"]:
        w.writerow([])
        w.writerow(["Deposited checks"])
        w.writerow(["Deposit date", "From", "Check #", "Memo", "Counts as", "Amount", "Bank deposit"])
        for c in ck["deposited"]:
            w.writerow([c["deposit_date"], c["payer"] or "Unknown", c["check_number"] or "", c["memo"] or "",
                        c["kind"], c["amount"], f'{c["deposit_description"]} {c["deposit_amount"]}'])
        for c in ck["unmatched"]:
            w.writerow([c["received_date"], c["payer"] or "Unknown", c["check_number"] or "", c["memo"] or "",
                        c["kind"], c["amount"], "not matched yet"])
    return buf.getvalue()


def check_section(conn, start, end):
    """Checks deposited in the period (by bank deposit date), plus photos
    sent in the period whose deposit hasn't been found yet."""
    rows = [dict(r) for r in conn.execute(
        "SELECT c.id, c.batch_id, c.payer, c.amount, c.check_number, c.memo, c.kind, c.check_date, "
        "t.date AS deposit_date, t.description AS deposit_description, t.amount AS deposit_amount "
        "FROM checks c JOIN transactions t ON t.id = c.transaction_id "
        "WHERE t.date BETWEEN ? AND ? ORDER BY t.date, c.id", (start, end))]
    unmatched = [dict(r) for r in conn.execute(
        "SELECT c.id, c.batch_id, c.payer, c.amount, c.check_number, c.memo, c.kind, c.check_date, "
        "b.received_date FROM checks c JOIN check_batches b ON b.id = c.batch_id "
        "WHERE c.transaction_id IS NULL AND b.received_date BETWEEN ? AND ? ORDER BY b.received_date, c.id",
        (start, end))]
    gifts = [r for r in rows if r["kind"] == "gift" and r["amount"] is not None]
    by_donor = {}
    for g in gifts:
        name = g["payer"] or "Unknown"
        d = by_donor.setdefault(name, {"name": name, "amount": 0.0, "checks": 0})
        d["amount"] += g["amount"]
        d["checks"] += 1
    return {
        "deposited": rows,
        "unmatched": unmatched,
        "unmatched_count": len(unmatched),
        "gift_total": round(sum(g["amount"] for g in gifts), 2),
        "gift_count": len(gifts),
        "donor_count": len({g["payer"] for g in gifts if g["payer"]}),
        "by_donor": sorted(({**d, "amount": round(d["amount"], 2)} for d in by_donor.values()),
                           key=lambda d: (-d["amount"], d["name"])),
        "rent_total": round(sum(r["amount"] for r in rows if r["kind"] == "rent" and r["amount"]), 2),
    }


def housing_section(conn, month):
    """Rent status for the month (counting payments received to date), and
    security deposits (held for residents, not income)."""
    from .housing import deposits_overview, rent_roll
    roll = rent_roll(conn, month)
    dep = deposits_overview(conn)
    # Only students who had moved in by the end of the report month (and by
    # today) are reported as owing a deposit
    cutoff = min(month_bounds(month)[1], date.today().isoformat())
    owed = [r for r in dep["owed"] if r["move_in"] <= cutoff]
    totals = period_totals(conn, *month_bounds(month))
    return {
        "deposits_received": totals["deposits_received"], "deposits_refunded": totals["deposits_refunded"],
        "deposits_held": dep["held_total"], "deposits_held_count": dep["held_count"],
        "deposit_refunds_due": len(dep["refunds_due"]), "deposits_owed": len(owed),
        "deposits_owed_names": [r["name"] for r in owed],
        "refunds_due_names": [r["name"] for r in dep["refunds_due"]],
        "expected": roll["expected"], "occupied": roll["occupied"], "rooms": roll["rooms"],
        "paid_count": roll["paid_count"], "behind_count": len(roll["behind"]), "owed": roll["owed"],
        "behind": [{"name": b["name"], "unit": b["unit"], "room": b["room"], "status": b["status"],
                    "owed": round(-b["balance"], 2), "paid_in_month": b["paid_in_month"]} for b in roll["behind"]],
        "start": roll["start"],
    }


def payout_suspects(conn, start=None, end=None):
    """Bank deposits that look like giving-platform payouts (Stripe, Planning
    Center...) but are counted as income or left uncategorized. The gifts and
    rent inside a payout are already counted from the giving records, so
    counting the deposit too would count that money twice."""
    pats = [r[0].upper() for r in conn.execute(
        "SELECT r.pattern FROM rules r JOIN categories c ON c.name=r.category WHERE c.kind='payout'")]
    if not pats:
        return []
    sql = ("SELECT t.* FROM transactions t LEFT JOIN categories c ON c.name=t.category "
           "WHERE t.amount > 0 AND (t.category IS NULL OR c.kind='income')")
    params = []
    if start:
        sql += " AND t.date >= ?"
        params.append(start)
    if end:
        sql += " AND t.date <= ?"
        params.append(end)
    return [t for t in conn.execute(sql + " ORDER BY t.date", params).fetchall()
            if any(p in (t["description"] or "").upper() for p in pats)]


def budget_totals(conn, months=1, annual=False):
    """Budget totals: income, expenses, and net (budgeted income minus budgeted
    expenses). Monthly budgets x `months`, or with annual=True each category's
    annual budget x months/12. None when nothing is budgeted."""
    from .db import annual_budget
    sums = {"income": 0.0, "expense": 0.0}
    any_budget = False
    for c in conn.execute("SELECT kind, monthly_budget, annual_budget FROM categories "
                          "WHERE kind IN ('income','expense')"):
        b = (annual_budget(c) or 0.0) * months / 12 if annual else (c["monthly_budget"] or 0.0) * months
        if b:
            any_budget = True
            sums[c["kind"]] += b
    if not any_budget:
        return {"income_budget": None, "expense_budget": None, "net_budget": None}
    inc, exp = round(sums["income"], 2), round(sums["expense"], 2)
    return {"income_budget": inc, "expense_budget": exp, "net_budget": round(inc - exp, 2)}


NOT_SPLIT = "not split"


def nest(conn, lines, order=None):
    """Put subcategory lines under their heading. Returns a flat list: the
    heading line (is_group, its numbers the sum of its lines) followed by its
    lines (level 1, in the heading's order). Other lines are unchanged.
    Totals must add up top-level lines only (see top_level)."""
    grp = groups(conn)
    parent_of = {k: g for g, kids in grp.items() for k in kids}
    units, members = [], {}
    for l in lines:
        g = parent_of.get(l["name"]) or (l["name"] if l["name"] in grp else None)
        if g is None:
            units.append(("line", l))
            continue
        if g not in members:
            members[g] = []
            units.append(("group", g))
        members[g].append(l)
    out = []
    keyed = []
    for kind, u in units:
        if kind == "line":
            keyed.append((u, [u]))
            continue
        kids = sorted(members[u], key=lambda l: grp[u].index(l["name"]) if l["name"] in grp[u] else 999)
        kids = [{**k, "level": 1, "parent": u, "name": f"{u} ({NOT_SPLIT})" if k["name"] == u else k["name"]}
                for k in kids]
        head = {"name": u, "is_group": True, "level": 0}
        for key in kids[0]:
            if key in ("name", "level", "parent"):
                continue
            vals = [k.get(key) for k in kids]
            if key == "by_month":
                head[key] = [round(sum(x), 2) for x in zip(*vals)]
            elif all(isinstance(v, (int, float)) or v is None for v in vals) and not isinstance(vals[0], bool):
                nums = [v for v in vals if v is not None]
                head[key] = round(sum(nums), 2) if nums else None
        keyed.append((head, [head] + kids))
    if order:
        keyed.sort(key=lambda k: order(k[0]))
    for _, rows in keyed:
        out.extend(rows)
    return out


def top_level(lines):
    """Lines that count toward totals: everything but the lines under a heading."""
    return [l for l in lines if not l.get("level")]


def monthly_bills(conn, month):
    """Bills expected every month (Settings: Monthly bill) and whether each was
    paid this month."""
    start, end = month_bounds(month)
    today = date.today().isoformat()
    out = []
    for c in conn.execute("SELECT name FROM categories WHERE monthly_bill=1 AND kind='expense' "
                          "ORDER BY COALESCE(parent, name), parent IS NOT NULL, name COLLATE NOCASE"):
        paid = [dict(r) for r in conn.execute(
            "SELECT date, -amount AS amount, description FROM transactions WHERE category=? AND amount < 0 "
            "AND date BETWEEN ? AND ? ORDER BY date", (c["name"], start, end))]
        last = conn.execute("SELECT MAX(date) FROM transactions WHERE category=? AND amount < 0 AND date < ?",
                            (c["name"], start)).fetchone()[0]
        status = "paid" if paid else ("not yet" if end >= today else "not paid")
        out.append({"name": c["name"], "status": status, "payments": paid,
                    "amount": round(sum(p["amount"] for p in paid), 2), "last_paid": last})
    return out


def column_variance_totals(income_lines, expense_lines):
    """Totals of the Better / (worse) column: the sum of each budgeted line's
    variance (income: actual - budget; expenses: budget - actual), and the net
    of the two. None where nothing is budgeted."""
    def total(lines):
        v = [l["variance"] for l in top_level(lines) if l.get("variance") is not None]
        return round(sum(v), 2) if v else None
    inc, exp = total(income_lines), total(expense_lines)
    net = None if inc is None and exp is None else round((inc or 0.0) + (exp or 0.0), 2)
    return {"income_variance": inc, "expense_variance": exp, "net_variance": net}
