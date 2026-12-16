"""Year-end report for the annual financial records.

Covers one fiscal year (Settings → fiscal year start; calendar year by
default). Built from the same calculations as the monthly reports, so the
twelve monthly figures add up to the annual ones.

  * year_data()   the figures
  * year_pdf()    landscape PDF: summary and statement of activities vs prior
                  year and budget, month-by-month table, giving / housing /
                  cash / record-keeping summaries. Categories only: no
                  individual donors, residents or purchases.
  * year_csv()    every transaction of the year with its category, plus each
                  deposited check and who wrote it (detail for the records)
"""
import csv
import io
import os
from datetime import date

from .db import annual_budget, get_setting
from .reports import (UNCAT_IN, UNCAT_OUT, available_months, bank_summary, budget_totals, column_variance_totals,
                      month_bounds, months_between, nest, period_totals, shift_month)


def fiscal_years(conn):
    """[(first_month, label)] for every fiscal year with data, newest first."""
    start_month = int(get_setting(conn, "fiscal_year_start_month", "1") or 1)
    starts = set()
    for m in available_months(conn):
        y, mo = map(int, m.split("-"))
        fy = y if mo >= start_month else y - 1
        starts.add(f"{fy:04d}-{start_month:02d}")
    return [(s, year_label(s)) for s in sorted(starts, reverse=True)]


def year_label(first):
    last = shift_month(first, 11)
    if first.endswith("-01"):
        return first[:4]
    return f"FY {first[:4]}–{last[2:4]}"  # e.g. FY 2026–27


def year_data(conn, first):
    months = months_between(first, shift_month(first, 11))
    start, end = month_bounds(months[0])[0], month_bounds(months[-1])[1]
    prior_first = shift_month(first, -12)
    p_start, p_end = month_bounds(prior_first)[0], month_bounds(shift_month(prior_first, 11))[1]
    with_data = set(available_months(conn))
    last_with_data = max([m for m in months if m in with_data], default=None)
    year = period_totals(conn, start, end)
    prior = period_totals(conn, p_start, p_end)
    monthly = {m: period_totals(conn, *month_bounds(m)) for m in months}
    cats = conn.execute("SELECT name, kind, monthly_budget, annual_budget FROM categories WHERE kind IN ('income','expense') "
                        "ORDER BY name").fetchall()

    complete = end < date.today().isoformat()
    # Compare with the budget for the months so far while the year is in progress
    budget_months = 12 if complete or not last_with_data else months.index(last_with_data) + 1

    def lines(key, kind):
        names = [c["name"] for c in cats if c["kind"] == kind]
        extra = sorted(set(year[key]) | set(prior[key]) - set(names), key=lambda n: n in (UNCAT_IN, UNCAT_OUT))
        # The year's budget (Settings: annual budget, default monthly x 12), or its
        # share for the months so far while the year is in progress
        budgets = {c["name"]: annual_budget(c) for c in cats}
        out = []
        for n in names + [e for e in extra if e not in names]:
            b = budgets.get(n)
            amt = round(year[key].get(n, 0.0), 2)
            bud = round(b * budget_months / 12, 2) if b else None
            out.append({"name": n, "amount": amt, "prior": round(prior[key].get(n, 0.0), 2),
                        "budget": bud, "annual": round(b, 2) if b else None,
                        "variance": (round(amt - bud, 2) if kind == "income" else round(bud - amt, 2)) if b else None,
                        "by_month": [round(monthly[m][key].get(n, 0.0), 2) for m in months]})
        # Subcategories under their heading (Facilities & Utilities)
        return nest(conn, out, order=lambda l: (l["name"] in (UNCAT_IN, UNCAT_OUT), l["name"]))

    funds = sorted(set(year["giving_by_fund"]) | set(prior["giving_by_fund"]))
    giving_lines = [{"name": f"Online giving: {f}", "amount": round(year["giving_by_fund"].get(f, 0.0), 2),
                     "prior": round(prior["giving_by_fund"].get(f, 0.0), 2), "budget": None, "annual": None, "variance": None,
                     "by_month": [round(monthly[m]["giving_by_fund"].get(f, 0.0), 2) for m in months]}
                    for f in funds]
    income_lines = giving_lines + lines("other_income", "income")
    expense_lines = lines("expenses", "expense")
    bank = bank_summary(conn, start, end)
    month_end = []
    for m in months:
        b = bank_summary(conn, *month_bounds(m))
        month_end.append({"month": m, "ending": b["ending_balance"], "deposits": b["deposits"],
                          "withdrawals": b["withdrawals"]})

    # Checks deposited this year (by deposit date) and rent
    ck = conn.execute(
        "SELECT c.kind, COUNT(*) n, SUM(c.amount) amt, COUNT(DISTINCT c.payer) payers FROM checks c "
        "JOIN transactions t ON t.id = c.transaction_id WHERE t.date BETWEEN ? AND ? AND c.amount IS NOT NULL "
        "GROUP BY c.kind", (start, end)).fetchall()
    checks = {r["kind"]: dict(r) for r in ck}
    rent_name = "Student Housing Rent"
    rent_by_month = [round(monthly[m]["other_income"].get(rent_name, 0.0), 2) for m in months]

    # Receipts for the year (categories that need them)
    rows = conn.execute(
        "SELECT t.amount, r.id rid FROM transactions t LEFT JOIN receipts r ON r.transaction_id = t.id "
        "LEFT JOIN categories c ON c.name = t.category WHERE t.date BETWEEN ? AND ? AND t.amount < 0 "
        "AND COALESCE(c.kind,'expense') = 'expense' AND COALESCE(c.receipt_required, 1) = 1",
        (start, end)).fetchall()
    threshold = float(get_setting(conn, "receipt_required_over", "25") or 0)
    missing = [r for r in rows if r["rid"] is None and -r["amount"] >= threshold]

    return {
        "first": first, "label": year_label(first), "months": months,
        "period": {"start": start, "end": end},
        "complete": complete,
        "budget_months": budget_months,
        "budget_totals": budget_totals(conn, budget_months, annual=True),
        "annual_totals": budget_totals(conn, 12, annual=True),   # the whole year's budget
        "through": last_with_data,
        "summary": {"income": year["total_income"], "expense": year["total_expense"], "net": year["net"],
                    "prior_income": prior["total_income"], "prior_expense": prior["total_expense"],
                    "prior_net": prior["net"]},
        "income": income_lines,
        "expenses": expense_lines,
        "variance_totals": column_variance_totals(income_lines, expense_lines),
        "monthly_totals": [{"income": monthly[m]["total_income"], "expense": monthly[m]["total_expense"],
                            "net": monthly[m]["net"]} for m in months],
        "bank": bank, "month_end": month_end,
        "giving": {"online_total": year["online_giving_total"], "gifts": year["gift_count"],
                   "fees": year["online_giving_fees"], "payouts": year["payouts_deposited"],
                   "check_gifts": round((checks.get("gift") or {}).get("amt") or 0.0, 2),
                   "check_count": (checks.get("gift") or {}).get("n") or 0,
                   "donors": conn.execute("SELECT COUNT(DISTINCT donor) FROM donations WHERE kind='gift' AND "
                                          "date BETWEEN ? AND ? AND donor != 'Anonymous'", (start, end)).fetchone()[0],
                   "prior_online_total": prior["online_giving_total"]},
        "rent": {"total": round(sum(rent_by_month), 2), "prior": round(prior["other_income"].get(rent_name, 0.0), 2),
                 "by_month": rent_by_month,
                 "payers": conn.execute("SELECT COUNT(DISTINCT donor) FROM donations WHERE kind='rent' AND "
                                        "date BETWEEN ? AND ?", (start, end)).fetchone()[0]},
        "receipts": {"needed": len(rows), "with_receipt": sum(1 for r in rows if r["rid"]),
                     "missing": len(missing), "missing_total": round(sum(-r["amount"] for r in missing), 2),
                     "threshold": threshold},
        "transfers_net": year["transfers_net"],
    }


# ---------------------------------------------------------------- CSV

def year_csv(conn, first):
    d = year_data(conn, first)
    org = get_setting(conn, "org_name", "VSU Wesley Foundation")
    buf = io.StringIO()
    w = csv.writer(buf)
    full = d["budget_months"] == 12   # in progress: also the budget for the months so far
    blank = lambda v: "" if v is None else v
    buds = lambda annual, to_date: [blank(annual)] + ([] if full else [blank(to_date)])
    w.writerow([f"{org} — Year-end report", d["label"], f"{d['period']['start']} to {d['period']['end']}"])
    w.writerow([])
    w.writerow(["Section", "Line"] + [date.fromisoformat(m + "-01").strftime("%b %Y") for m in d["months"]] +
               ["Year total", "Prior year", "Annual budget"] +
               ([] if full else [f"Budget to date ({d['budget_months']} mo)"]) + ["Better / (worse)"])
    for sec, rows in (("Income", d["income"]), ("Expense", d["expenses"])):
        for l in rows:
            name = f'{l["parent"]}: {l["name"]}' if l.get("level") else l["name"]
            w.writerow([sec + (": subtotal" if l.get("is_group") else ""), name] + l["by_month"] + [l["amount"], l["prior"]] +
                      buds(l.get("annual"), l["budget"]) + [blank(l["variance"])])
    s = d["summary"]
    bt, vt, at = d["budget_totals"], d["variance_totals"], d["annual_totals"]
    w.writerow(["Total", "Income"] + [t["income"] for t in d["monthly_totals"]] +
               [s["income"], s["prior_income"]] + buds(at["income_budget"], bt["income_budget"]) + [blank(vt["income_variance"])])
    w.writerow(["Total", "Expenses"] + [t["expense"] for t in d["monthly_totals"]] +
               [s["expense"], s["prior_expense"]] + buds(at["expense_budget"], bt["expense_budget"]) + [blank(vt["expense_variance"])])
    w.writerow(["Total", "Net"] + [t["net"] for t in d["monthly_totals"]] +
               [s["net"], s["prior_net"]] + buds(at["net_budget"], bt["net_budget"]) + [blank(vt["net_variance"])])
    w.writerow(["Bank", "Month-end balance"] + [m["ending"] if m["ending"] is not None else "" for m in d["month_end"]])
    w.writerow([])
    w.writerow(["Transactions"])
    w.writerow(["Date", "Account", "Description", "Amount", "Category", "Receipt", "Notes"])
    for t in conn.execute(
            "SELECT t.*, r.id rid FROM transactions t LEFT JOIN receipts r ON r.transaction_id=t.id "
            "WHERE t.date BETWEEN ? AND ? ORDER BY t.date, t.id", (d["period"]["start"], d["period"]["end"])):
        w.writerow([t["date"], t["account"] or "", t["description"], t["amount"], t["category"] or "Uncategorized",
                    "yes" if t["rid"] else "", t["notes"] or ""])
    w.writerow([])
    w.writerow(["Online gifts and rent payments"])
    w.writerow(["Date", "Name", "Fund", "Counts as", "Gross", "Fee", "Net"])
    for g in conn.execute("SELECT * FROM donations WHERE date BETWEEN ? AND ? ORDER BY date, id",
                          (d["period"]["start"], d["period"]["end"])):
        w.writerow([g["date"], g["donor"], g["fund"], g["kind"], g["gross"], g["fee"], g["net"]])
    w.writerow([])
    w.writerow(["Deposited checks"])
    w.writerow(["Deposit date", "From", "Check #", "Memo", "Counts as", "Amount"])
    for c in conn.execute(
            "SELECT c.*, t.date dep FROM checks c JOIN transactions t ON t.id=c.transaction_id "
            "WHERE t.date BETWEEN ? AND ? ORDER BY t.date, c.id", (d["period"]["start"], d["period"]["end"])):
        w.writerow([c["dep"], c["payer"] or "Unknown", c["check_number"] or "", c["memo"] or "", c["kind"], c["amount"]])
    return buf.getvalue()


# ---------------------------------------------------------------- PDF

def year_pdf(conn, first, logo_path=None):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)
    from .board_pdf import BRAND, INK, LINE, MUTED, RED, SHADE, money

    d = year_data(conn, first)
    org = get_setting(conn, "org_name", "VSU Wesley Foundation")
    page = landscape(LETTER)
    margin = 0.5 * inch
    width = page[0] - 2 * margin
    body = ParagraphStyle("b", fontName="Helvetica", fontSize=9, leading=11.5, textColor=INK)
    small = ParagraphStyle("s", parent=body, fontSize=7.5, leading=9.5, textColor=MUTED)
    h2 = ParagraphStyle("h2", parent=body, fontName="Helvetica-Bold", fontSize=12, leading=15, spaceBefore=6, spaceAfter=3)
    title = ParagraphStyle("t", parent=body, fontName="Helvetica-Bold", fontSize=17, leading=21)
    s = d["summary"]
    status = "" if d["complete"] else (f" · <b>year in progress: figures through "
                                        f"{date.fromisoformat(d['through'] + '-01').strftime('%B %Y')}</b>"
                                        if d["through"] else " · no data yet")
    story = []

    head_text = [Paragraph(org, ParagraphStyle("o", parent=body, textColor=MUTED)),
                 Paragraph(f"Year-End Financial Report: {d['label']}", title),
                 Paragraph(f"{d['period']['start']} to {d['period']['end']} · cash basis · prepared "
                           f"{date.today().isoformat()}{status}", small)]
    if logo_path and os.path.exists(logo_path):
        head = Table([[Image(logo_path, 0.8 * inch, 0.8 * inch, mask="auto"), head_text]],
                     colWidths=[0.95 * inch, None], hAlign="LEFT")
    else:
        head = Table([[head_text]], hAlign="LEFT")
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [head, Spacer(1, 4)]

    def tile(label, v, sub, red=False):
        return [Paragraph(label, small),
                Paragraph(f"<b>{money(v)}</b>", ParagraphStyle("v", parent=body, fontSize=14, leading=17,
                                                                textColor=RED if red else INK)),
                Paragraph(sub, small)]
    b = d["bank"]
    tiles = Table([[tile("Income for the year", s["income"], f"prior year {money(s['prior_income'])}"),
                    tile("Expenses for the year", s["expense"], f"prior year {money(s['prior_expense'])}"),
                    tile("Net income (loss)", s["net"], f"prior year {money(s['prior_net'])}", s["net"] < 0),
                    tile("Bank balance, start of year", b["beginning_balance"], "all accounts"),
                    tile("Bank balance, end of year", b["ending_balance"], "all accounts")]],
                  colWidths=[width / 5] * 5, hAlign="LEFT")
    tiles.setStyle(TableStyle([("BOX", (i, 0), (i, 0), 0.6, LINE) for i in range(5)] +
                              [("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(tiles)

    # Statement of activities: year vs prior year vs budget
    has_budget = any(l["budget"] for l in d["income"] + d["expenses"])
    full = d["budget_months"] == 12   # in progress: also the budget for the months so far
    bud_cols = ["Annual budget"] + ([] if full else [f"Budget to date ({d['budget_months']} mo)"])
    hdr = ["", "This year", "Prior year", "Change"] + (bud_cols + ["Better / (worse)"] if has_budget else [])
    var_col = len(hdr) - 1
    rows, st = [hdr], []

    def section(label):
        rows.append([label] + [""] * (len(hdr) - 1))
        st.extend([("BACKGROUND", (0, len(rows) - 1), (-1, len(rows) - 1), SHADE),
                   ("FONTNAME", (0, len(rows) - 1), (-1, len(rows) - 1), "Helvetica-Bold")])

    def line(name, amt, prior, budget=None, var=None, bold=False, rule=False, annual=None):
        r = [name, money(amt), money(prior), money(round(amt - prior, 2))]
        if has_budget:
            r += [money(annual) if annual is not None else ""]
            if not full:
                r += [money(budget) if budget is not None else ""]
            r += [money(var) if var is not None else ""]
        rows.append(r)
        i = len(rows) - 1
        if bold:
            st.append(("FONTNAME", (0, i), (-1, i), "Helvetica-Bold"))
        if rule:
            st.append(("LINEABOVE", (0, i), (-1, i), 0.9, INK))
        if var is not None and var < 0:
            st.append(("TEXTCOLOR", (var_col, i), (var_col, i), RED))

    section("Income")
    for l in d["income"]:
        line(l["name"], l["amount"], l["prior"], l["budget"], l["variance"], annual=l.get("annual"))
    bt, vt, at = d["budget_totals"], d["variance_totals"], d["annual_totals"]
    line("Total income", s["income"], s["prior_income"], bt["income_budget"], vt["income_variance"],
         bold=True, rule=True, annual=at["income_budget"])
    section("Expenses")
    for l in d["expenses"]:
        line(l["name"], l["amount"], l["prior"], l["budget"], l["variance"], bold=l.get("is_group", False),
             annual=l.get("annual"))
        if l.get("level"):
            st.append(("LEFTPADDING", (0, len(rows) - 1), (0, len(rows) - 1), 14))
    line("Total expenses", s["expense"], s["prior_expense"], bt["expense_budget"], vt["expense_variance"],
         bold=True, rule=True, annual=at["expense_budget"])
    line("Net income (loss)", s["net"], s["prior_net"], bt["net_budget"], vt["net_variance"], bold=True, rule=True,
         annual=at["net_budget"])
    first_col = 3.2 * inch
    soa = Table(rows, colWidths=[first_col] + [(width - first_col) / (len(hdr) - 1)] * (len(hdr) - 1),
                repeatRows=1, hAlign="LEFT")
    soa.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"), ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("LEADING", (0, 0), (-1, -1), 9.2), ("TEXTCOLOR", (0, 0), (-1, -1), INK),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, 0), 7.5),
        ("TEXTCOLOR", (0, 0), (-1, 0), MUTED), ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.6, LINE), ("LINEBELOW", (0, 1), (-1, -1), 0.3, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 1.1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.1),
    ] + st))
    story += [Paragraph("Statement of activities", h2), soa]

    # Month by month
    story.append(PageBreak())
    mlabels = [date.fromisoformat(m + "-01").strftime("%b") for m in d["months"]]
    mrows, mst = [["", *mlabels, "Total"]], []

    def mline(name, vals, total, bold=False, rule=False):
        mrows.append([name] + [f"{v:,.0f}" if v else "–" for v in vals] + [f"{total:,.0f}"])
        i = len(mrows) - 1
        if bold:
            mst.append(("FONTNAME", (0, i), (-1, i), "Helvetica-Bold"))
        if rule:
            mst.append(("LINEABOVE", (0, i), (-1, i), 0.8, INK))

    def msection(label):
        mrows.append([label] + [""] * 13)
        mst.extend([("BACKGROUND", (0, len(mrows) - 1), (-1, len(mrows) - 1), SHADE),
                    ("FONTNAME", (0, len(mrows) - 1), (-1, len(mrows) - 1), "Helvetica-Bold")])

    msection("Income")
    for l in d["income"]:
        if l["amount"] or any(l["by_month"]):
            mline(l["name"], l["by_month"], l["amount"])
    mline("Total income", [t["income"] for t in d["monthly_totals"]], s["income"], bold=True, rule=True)
    msection("Expenses")
    for l in d["expenses"]:
        if l["amount"] or any(l["by_month"]):
            mline(l["name"], l["by_month"], l["amount"], bold=l.get("is_group", False))
            if l.get("level"):
                mst.append(("LEFTPADDING", (0, len(mrows) - 1), (0, len(mrows) - 1), 12))
    mline("Total expenses", [t["expense"] for t in d["monthly_totals"]], s["expense"], bold=True, rule=True)
    mline("Net", [t["net"] for t in d["monthly_totals"]], s["net"], bold=True, rule=True)
    mrows.append(["Bank balance, month end"] + [f"{m['ending']:,.0f}" if m["ending"] is not None else "–"
                                                 for m in d["month_end"]] + [""])
    mst.append(("TEXTCOLOR", (0, len(mrows) - 1), (-1, len(mrows) - 1), MUTED))
    name_w = 2.1 * inch
    mt = Table(mrows, colWidths=[name_w] + [(width - name_w) / 13] * 13, repeatRows=1, hAlign="LEFT")
    mt.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"), ("FONTSIZE", (0, 0), (-1, -1), 7.2),
        ("LEADING", (0, 0), (-1, -1), 8.6), ("TEXTCOLOR", (0, 0), (-1, -1), INK),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("TEXTCOLOR", (0, 0), (-1, 0), MUTED),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("LINEBELOW", (0, 0), (-1, 0), 0.6, LINE),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, LINE), ("BACKGROUND", (-1, 1), (-1, -1), colors.HexColor("#f6f7f9")),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ] + mst))
    story += [Paragraph("Month by month (whole dollars)", h2), mt]

    # Summaries
    def kv(title_text, pairs):
        data = [[Paragraph(f"<b>{title_text}</b>", body), ""]] + [[Paragraph(k, body), Paragraph(v, ParagraphStyle(
            "r", parent=body, alignment=2))] for k, v in pairs]
        w = (width - 0.5 * inch) / 3
        t = Table(data, colWidths=[w * 0.62, w * 0.38])
        t.setStyle(TableStyle([("SPAN", (0, 0), (1, 0)), ("LINEBELOW", (0, 0), (-1, 0), 0.6, INK),
                               ("LINEBELOW", (0, 1), (-1, -1), 0.3, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
        return t
    g, rent, rc = d["giving"], d["rent"], d["receipts"]
    giving = [("Online giving", money(g["online_total"])), ("Prior year online giving", money(g["prior_online_total"])),
              ("Online gifts", f"{g['gifts']} from {g['donors']} donors"),
              ("Gifts by check (matched to deposits)", money(g["check_gifts"])),
              ("Checks", str(g["check_count"])), ("Online payment fees", money(-g["fees"])),
              ("Platform payouts deposited", money(g["payouts"]))]
    housing = [("Rent collected", money(rent["total"])), ("Prior year", money(rent["prior"])),
               ("Residents paying online", str(rent["payers"])),
               ("Best month", money(max(rent["by_month"]) if rent["by_month"] else 0))]
    records = [("Bank deposits", money(b["deposits"])), ("Bank withdrawals", money(-b["withdrawals"])),
               ("Transfers between accounts (net)", money(d["transfers_net"])),
               ("Withdrawals with a receipt", f"{rc['with_receipt']} of {rc['needed']}"),
               (f"Missing receipts ({money(rc['threshold'])}+)", f"{rc['missing']} · {money(rc['missing_total'])}")]
    grid = Table([[kv("Giving", giving), kv("Student housing", housing), kv("Cash & records", records)]],
                 colWidths=[(width) / 3] * 3, hAlign="LEFT")
    grid.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [Spacer(1, 6), KeepTogether([Paragraph("Summary", h2), grid]),
              Spacer(1, 6), Paragraph(
                  "Cash basis. Online gifts are counted from giving-platform records at their gross amount; platform "
                  "payouts deposited in the bank are not counted again. Gifts by check are included in “Donations - "
                  "Cash &amp; Check”; rent in “Student Housing Rent”. Transaction-level detail (including donors) is in "
                  "the accompanying spreadsheet kept by the treasurer.", small)]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=margin, rightMargin=margin, topMargin=0.45 * inch,
                            bottomMargin=0.5 * inch, title=f"{org} Year-End Report {d['label']}",
                            author=f"{org} Treasurer")

    def footer(canvas, docx):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(margin, 0.3 * inch, f"{org} · Year-End Financial Report · {d['label']}")
        canvas.drawRightString(page[0] - margin, 0.3 * inch, f"Page {docx.page}")
        canvas.setFillColor(BRAND)
        canvas.rect(0, page[1] - 0.12 * inch, page[0], 0.12 * inch, stroke=0, fill=1)
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
