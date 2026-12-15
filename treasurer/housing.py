"""Student house: who lives in which room, and whether their rent is paid.

Rent is tracked as a running balance per resident:
  * Each month a resident lives in a room (any part of the month), that
    room's monthly rent is due.
  * Every rent payment from them counts toward it, in order, from their
    first month. So a lump sum at the start of the semester covers as many
    months as it pays for, and those months show as paid.
  * Payments are found by name: online payments counted as rent (Planning
    Center), photographed rent checks, and payments recorded by hand (cash,
    Venmo). A resident's "other names" (e.g. a parent who pays) count too.
"""
from datetime import date, timedelta

from .db import CREDITED
from .reports import month_bounds, shift_month

EARLY_PAYMENT_DAYS = 45   # payments this long before move-in still count (deposits / first month)


def _names(s):
    return {n.strip().lower() for n in (s or "").split(",") if n.strip()}


def month_of(d):
    return d[:7]


def months_between(first, last):
    out, m = [], first
    while m <= last:
        out.append(m)
        m = shift_month(m, 1)
    return out


def rooms(conn):
    return conn.execute("SELECT * FROM rooms ORDER BY sort, unit, room").fetchall()


def roster(conn, on=None):
    """{room_id: resident row} for who lives where on a given day."""
    on = on or date.today().isoformat()
    out = {}
    for r in conn.execute("SELECT * FROM residents WHERE move_in <= ? AND (move_out IS NULL OR move_out >= ?) "
                          "ORDER BY move_in", (on, on)):
        out[r["room_id"]] = r
    return out


def people(conn):
    """Residents grouped by person (the same name across room changes)."""
    groups = {}
    for r in conn.execute("SELECT r.*, rm.unit, rm.room, rm.rent FROM residents r JOIN rooms rm ON rm.id = r.room_id "
                          "ORDER BY r.move_in, r.id"):
        groups.setdefault(r["name"].strip().lower(), []).append(r)
    return groups


def _all_names(stays):
    names = set()
    for s in stays:
        names |= {s["name"].strip().lower()} | _names(s["other_names"])
    return names


def payments(conn, stays):
    """Every rent payment for this person: [{date, amount, how}], oldest first."""
    names = _all_names(stays)
    earliest = (date.fromisoformat(min(s["move_in"] for s in stays)) - timedelta(days=EARLY_PAYMENT_DAYS)).isoformat()
    out = []
    for d in conn.execute(f"SELECT date, {CREDITED} AS amount, fee_covered, fee, donor FROM donations "
                          "WHERE kind='rent' AND date >= ?", (earliest,)):
        if (d["donor"] or "").strip().lower() in names:
            out.append({"date": d["date"], "amount": round(d["amount"], 2),
                        "how": f"online (paid {d['fee']:,.2f} fee too)" if d["fee_covered"] else "online"})
    for c in conn.execute(
            "SELECT c.amount, c.payer, COALESCE(t.date, b.received_date) AS date FROM checks c "
            "JOIN check_batches b ON b.id = c.batch_id LEFT JOIN transactions t ON t.id = c.transaction_id "
            "WHERE c.kind='rent' AND c.amount IS NOT NULL"):
        if (c["payer"] or "").strip().lower() in names and c["date"] >= earliest:
            out.append({"date": c["date"], "amount": c["amount"], "how": "check"})
    ids = [s["id"] for s in stays]
    for p in conn.execute(f"SELECT date, amount, note FROM rent_payments WHERE COALESCE(kind,'rent')='rent' "
                          f"AND resident_id IN ({','.join('?' * len(ids))})", ids):
        out.append({"date": p["date"], "amount": p["amount"], "how": p["note"] or "recorded by hand"})
    return sorted(out, key=lambda p: p["date"])


def tracking_start(conn):
    """First month rent is charged in the app. Months before it aren't charged,
    because the app has no payment records for them (otherwise returning
    residents look like they owe for every month since they first moved in,
    and new payments get used up on those months). Set on the Rent status
    page; by default the month of the earliest rent payment on record."""
    from .db import get_setting
    chosen = get_setting(conn, "rent_tracking_start")
    if chosen:
        return chosen
    firsts = [r[0] for r in conn.execute(
        "SELECT MIN(date) FROM donations WHERE kind='rent' UNION ALL "
        "SELECT MIN(COALESCE(t.date, b.received_date)) FROM checks c JOIN check_batches b ON b.id=c.batch_id "
        "LEFT JOIN transactions t ON t.id=c.transaction_id WHERE c.kind='rent' UNION ALL "
        "SELECT MIN(date) FROM rent_payments UNION ALL "
        "SELECT MIN(date) FROM transactions WHERE category='Student Housing Rent' AND amount > 0") if r[0]]
    if firsts:
        return month_of(min(firsts))
    first_move_in = conn.execute("SELECT MIN(move_in) FROM residents").fetchone()[0]
    return month_of(first_move_in) if first_move_in else date.today().strftime("%Y-%m")


def summer_policy(conn):
    """Summers when residents paid half rent: (months like {"06", "07"}, last
    year it applied). The policy ended after that summer."""
    from .db import get_setting
    months = {m.strip().zfill(2) for m in (get_setting(conn, "summer_half_months", "06,07") or "").split(",")
              if m.strip().isdigit()}
    through = get_setting(conn, "summer_half_through", "2026") or ""
    return months, int(through) if through.isdigit() else None


def is_half_price(month, policy):
    months, through = policy or (set(), None)
    return through is not None and month[5:7] in months and int(month[:4]) <= through


def rent_for(month, rent, policy):
    return round(rent / 2, 2) if is_half_price(month, policy) else rent


def _stay_in(stays, month):
    for s in stays:
        if month_of(s["move_in"]) <= month and (not s["move_out"] or month_of(s["move_out"]) >= month):
            return s
    return None


def summer_months_paid(stays, pays, start, policy):
    """Half-price summer months before rent tracking starts in which this person
    lived here and paid rent (less than a full month's rent, so it isn't an early
    payment for the next month). Those months are charged so the payment goes
    toward them instead of becoming a credit. {month: amount paid in it}"""
    out = {}
    for p in pays:
        m = month_of(p["date"])
        s = _stay_in(stays, m)
        if m < start and s and is_half_price(m, policy) and p["amount"] < s["rent"] - 0.004:
            out[m] = round(out.get(m, 0.0) + p["amount"], 2)
    return out


def dues(stays, through_month, start_month=None, policy=None, extra_months=()):
    """[(month, rent, stay)] for every month owed up to through_month (summer
    months at half price while that policy applied)."""
    out = []
    for s in stays:
        first = max(month_of(s["move_in"]), start_month or "0000-00")
        last = month_of(s["move_out"]) if s["move_out"] else through_month
        for m in months_between(first, min(last, through_month)):
            out.append((m, rent_for(m, s["rent"], policy), s))
    have = {m for m, _, _ in out}
    extra = extra_months if isinstance(extra_months, dict) else {m: None for m in extra_months}
    for m in sorted(set(extra) - have):
        s = _stay_in(stays, m)
        if s and m <= through_month:
            # Before rent tracking, a summer month is charged what was paid toward it
            # (up to the half-price rent): it uses up that payment without making
            # up a debt the app has no records for
            r = rent_for(m, s["rent"], policy)
            out.append((m, r if extra[m] is None else min(r, extra[m]), s))
    return sorted(out, key=lambda x: x[0])


def ledger(conn, stays, month, today=None, start=None):
    """Rent status of one person for `month`, counting payments made to date.

    Payments are applied to the oldest month owed first (after any opening
    balance), so a lump sum covers later months and a late payment catches up
    an earlier month before the current one."""
    today = today or date.today().isoformat()
    start = start or tracking_start(conn)
    policy = summer_policy(conn)
    all_pays = [p for p in payments(conn, stays) if p["date"] <= today]
    summer = summer_months_paid(stays, all_pays, start, policy)
    # Payments made long before rent tracking starts belong to months that aren't
    # charged (except summer months the person paid for, which are charged)
    cutoff = (date.fromisoformat(start + "-01") - timedelta(days=EARLY_PAYMENT_DAYS)).isoformat()
    pays = [p for p in all_pays if p["date"] >= cutoff or month_of(p["date"]) in summer]
    paid = round(sum(p["amount"] for p in pays), 2)
    opening = round(sum((s["opening_balance"] or 0) for s in stays), 2)  # + owed / - credit at the start
    # Dues far enough ahead to show how far a lump sum reaches
    horizon = max(month, month_of(today))
    horizon_end = max([horizon] + [month_of(s["move_out"]) for s in stays if s["move_out"]])
    all_dues = dues(stays, shift_month(horizon_end, 12), start, policy, summer)
    remaining = round(paid - opening, 2)  # an opening balance owed is paid off first; a credit adds
    paid_through, partial = None, 0.0
    status_by_month, months = {}, []
    for m, rent, _ in all_dues:
        if remaining >= rent - 0.004:
            applied, st = rent, "paid"
            paid_through = m
        elif remaining > 0.004:
            applied, st = remaining, "partial"
            partial = remaining
        else:
            applied, st = 0.0, "unpaid"
        remaining = round(max(remaining - applied, 0.0), 2) if remaining > 0 else remaining
        status_by_month[m] = st
        months.append({"month": m, "rent": rent, "applied": round(applied, 2), "status": st})
    due_to_date = round(sum(r for m, r, _ in all_dues if m <= month) + opening, 2)
    this_month = [(r, s) for m, r, s in all_dues if m == month]
    lo, hi = month_bounds(month)
    return {
        "name": stays[-1]["name"],
        "stays": stays,
        "due_this_month": round(sum(r for r, _ in this_month), 2),
        "lives_here": bool(this_month),
        "status": status_by_month.get(month, "n/a"),
        "partial_amount": round(partial, 2) if status_by_month.get(month) == "partial" else 0.0,
        "paid_through": paid_through,
        "total_paid": paid,
        "opening_balance": opening,
        "balance": round(paid - due_to_date, 2),          # + credit / - owed, through this month
        "paid_in_month": round(sum(p["amount"] for p in pays if lo <= p["date"] <= hi), 2),
        "payments": pays,
        "months": [m for m in months if m["month"] <= max(month, month_of(today))],
        "start": start,
    }


def rent_roll(conn, month, today=None):
    """Everyone who owes rent in `month`, with their status, plus totals."""
    rows = []
    start = tracking_start(conn)
    for key, stays in people(conn).items():
        led = ledger(conn, stays, month, today, start)
        if led["lives_here"]:
            stay = next(s for s in reversed(stays) if month_of(s["move_in"]) <= month and
                        (not s["move_out"] or month_of(s["move_out"]) >= month))
            led["unit"], led["room"], led["rent"], led["resident_id"] = stay["unit"], stay["room"], stay["rent"], stay["id"]
            rows.append(led)
    order = {r["id"]: i for i, r in enumerate(rooms(conn))}
    rows.sort(key=lambda r: order.get(r["stays"][-1]["room_id"], 0))
    behind = [r for r in rows if r["status"] in ("unpaid", "partial")]
    room_count = len(rooms(conn))
    return {
        "month": month,
        "rows": rows,
        "expected": round(sum(r["due_this_month"] for r in rows), 2),
        "paid_count": sum(1 for r in rows if r["status"] == "paid"),
        "behind": behind,
        "owed": round(sum(-r["balance"] for r in rows if r["balance"] < 0), 2),
        "occupied": len(rows),
        "rooms": room_count,
        "start": start,
    }


def unmatched_payments(conn, since=None):
    """Rent payments whose name doesn't belong to any resident (so they can be assigned)."""
    since = since or (date.today() - timedelta(days=200)).isoformat()
    known = set()
    for stays in people(conn).values():
        known |= _all_names(stays)
    out = []
    for d in conn.execute(f"SELECT date, ROUND({CREDITED}, 2) AS amount, donor AS name FROM donations "
                          "WHERE kind='rent' AND date >= ? "
                          "ORDER BY date DESC", (since,)):
        if (d["name"] or "").strip().lower() not in known:
            out.append({**dict(d), "how": "online"})
    for c in conn.execute(
            "SELECT COALESCE(t.date, b.received_date) AS date, c.amount, c.payer AS name FROM checks c "
            "JOIN check_batches b ON b.id=c.batch_id LEFT JOIN transactions t ON t.id=c.transaction_id "
            "WHERE c.kind='rent' AND c.amount IS NOT NULL ORDER BY date DESC"):
        if c["date"] >= since and (c["name"] or "").strip().lower() not in known:
            out.append({**dict(c), "how": "check"})
    return sorted(out, key=lambda p: p["date"], reverse=True)


def add_other_name(conn, resident_id, name):
    r = conn.execute("SELECT other_names FROM residents WHERE id=?", (resident_id,)).fetchone()
    names = [n.strip() for n in (r["other_names"] or "").split(",") if n.strip()]
    if name.strip().lower() not in {n.lower() for n in names}:
        names.append(name.strip())
    conn.execute("UPDATE residents SET other_names=? WHERE id=?", (", ".join(names), resident_id))


# ---------------------------------------------------------------- rent deposited at the bank

def rent_deposits(conn, start=None, end=None):
    """Bank deposits categorized Student Housing Rent, with how much of each is
    already accounted for (photographed rent checks, assignments to residents)."""
    from .db import RENT_CATEGORY
    sql = "SELECT * FROM transactions WHERE category IN (?, 'Security Deposits') AND amount > 0"
    params = [RENT_CATEGORY]
    if start:
        sql += " AND date >= ?"
        params.append(start)
    if end:
        sql += " AND date <= ?"
        params.append(end)
    out = []
    for t in conn.execute(sql + " ORDER BY date DESC, id DESC", params).fetchall():
        checks = conn.execute("SELECT payer, amount, kind FROM checks WHERE transaction_id=? AND kind IN "
                              "('rent','deposit') AND amount IS NOT NULL", (t["id"],)).fetchall()
        assigned = conn.execute(
            "SELECT p.id, p.amount, p.kind, r.name FROM rent_payments p JOIN residents r ON r.id = p.resident_id "
            "WHERE p.transaction_id=? ORDER BY p.id", (t["id"],)).fetchall()
        covered = round(sum(c["amount"] for c in checks) + sum(a["amount"] for a in assigned), 2)
        out.append({"tx": t, "checks": checks, "assigned": assigned,
                    "remaining": round(max(t["amount"] - covered, 0.0), 2)})
    return out


def assign_deposit(conn, tx_id, resident_id, amount=None, kind=None):
    """Count all or part of a bank deposit as a resident's rent payment or
    security deposit (default: by the deposit's category)."""
    dep = next((d for d in rent_deposits(conn) if d["tx"]["id"] == tx_id), None)
    if dep is None:
        raise ValueError("That deposit isn't categorized as Student Housing Rent or Security Deposits.")
    if kind not in ("rent", "deposit"):
        kind = "deposit" if dep["tx"]["category"] == "Security Deposits" else "rent"
    amount = dep["remaining"] if amount is None else round(abs(amount), 2)
    if amount <= 0:
        raise ValueError("This deposit is already fully assigned.")
    if amount > dep["remaining"] + 0.005:
        raise ValueError(f"Only {dep['remaining']:,.2f} of this deposit is left to assign.")
    conn.execute("INSERT INTO rent_payments(resident_id, date, amount, note, transaction_id, kind) "
                 "VALUES (?,?,?,?,?,?)", (resident_id, dep["tx"]["date"], amount, "bank deposit", tx_id, kind))
    return amount


# ---------------------------------------------------------------- security deposits

def deposit_payments(conn, stays):
    """Security deposit payments for a person: online payments counted as a
    deposit, photographed deposit checks, and recorded/assigned deposits."""
    names = _all_names(stays)
    earliest = (date.fromisoformat(min(s["move_in"] for s in stays)) - timedelta(days=120)).isoformat()
    out = []
    for d in conn.execute(f"SELECT date, {CREDITED} AS amount, donor FROM donations "
                          "WHERE kind='deposit' AND date >= ?", (earliest,)):
        if (d["donor"] or "").strip().lower() in names:
            out.append({"date": d["date"], "amount": round(d["amount"], 2), "how": "online"})
    for c in conn.execute(
            "SELECT c.amount, c.payer, COALESCE(t.date, b.received_date) AS date FROM checks c "
            "JOIN check_batches b ON b.id = c.batch_id LEFT JOIN transactions t ON t.id = c.transaction_id "
            "WHERE c.kind='deposit' AND c.amount IS NOT NULL"):
        if (c["payer"] or "").strip().lower() in names and c["date"] >= earliest:
            out.append({"date": c["date"], "amount": c["amount"], "how": "check"})
    ids = [s["id"] for s in stays]
    for p in conn.execute(f"SELECT date, amount, note FROM rent_payments WHERE kind='deposit' AND resident_id IN "
                          f"({','.join('?' * len(ids))})", ids):
        out.append({"date": p["date"], "amount": p["amount"], "how": p["note"] or "recorded by hand"})
    return sorted(out, key=lambda p: p["date"])


def deposit_status(conn, stays, today=None):
    """Where a person's security deposit stands.

    status: 'owed' | 'partial' | 'held' (living here, paid) | 'refund due'
            (moved out, still held) | 'refunded' | 'none' (nothing owed or held)"""
    today = today or date.today().isoformat()
    last = stays[-1]
    due = round(last["deposit_due"] or 0.0, 2)
    pays = deposit_payments(conn, stays)
    prepaid = any(s["deposit_prepaid"] for s in stays)
    paid = round(sum(p["amount"] for p in pays) + (due if prepaid else 0.0), 2)
    refunded = round(sum(s["deposit_refund_amount"] or 0 for s in stays if s["deposit_refund_date"]), 2)
    refund_date = max((s["deposit_refund_date"] for s in stays if s["deposit_refund_date"]), default=None)
    moved_out = all(s["move_out"] and s["move_out"] < today for s in stays)
    held = round(paid - refunded, 2) if not refund_date else 0.0
    if refund_date:
        status = "refunded"
    elif moved_out:
        status = "refund due" if paid > 0.004 else ("none" if due <= 0.004 else "never paid")
    elif due <= 0.004:
        status = "held" if paid > 0.004 else "none"
    elif paid >= due - 0.004:
        status = "held"
    elif paid > 0.004:
        status = "partial"
    else:
        status = "owed"
    return {"name": last["name"], "resident_id": last["id"], "unit": last["unit"], "room": last["room"],
            "move_in": min(s["move_in"] for s in stays), "move_out": last["move_out"] if moved_out else None,
            "moved_in": min(s["move_in"] for s in stays) <= today,
            "due": due, "paid": paid, "prepaid": prepaid, "payments": pays, "held": held,
            "refunded": refunded, "refund_date": refund_date,
            "kept": round(paid - refunded, 2) if refund_date else 0.0,
            "refund_note": last["deposit_refund_note"], "status": status}


def deposits_overview(conn, today=None):
    rows = [deposit_status(conn, stays, today) for stays in people(conn).values()]
    order = {"refund due": 0, "owed": 1, "partial": 2, "held": 3, "never paid": 4, "refunded": 5, "none": 6}
    rows.sort(key=lambda r: (order.get(r["status"], 9), r["unit"], r["room"]))
    return {
        "rows": rows,
        # Owed: living here and not paid. Students moving in later whose deposit
        # hasn't come in yet are tracked here (awaiting) but not reported as owing.
        "owed": [r for r in rows if r["status"] in ("owed", "partial") and r["moved_in"]],
        "awaiting": [r for r in rows if r["status"] in ("owed", "partial") and not r["moved_in"]],
        "refunds_due": [r for r in rows if r["status"] == "refund due"],
        "held_total": round(sum(r["held"] for r in rows), 2),
        "held_count": sum(1 for r in rows if r["held"] > 0.004),
        "refund_due_total": round(sum(r["held"] for r in rows if r["status"] == "refund due"), 2),
    }
