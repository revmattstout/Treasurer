"""Find and merge transactions that came in twice: once from an uploaded
statement and once from the bank connection (SimpleFIN).

Two rows are the same transaction when they are on compatible accounts,
have the same amount, and are dated within a few days of each other (banks
and SimpleFIN sometimes differ on the posting date), inside the date range
that BOTH sources cover for that account. Pairing is one-to-one, closest
date first, so two genuine identical charges (two $5 coffees) stay two
transactions as long as both sources show both.

When merging, the bank-connection row is kept (future syncs recognize it by
its id, so a deleted one would come back). Anything done by hand on the
statement row (category, notes, matched receipt, matched checks) moves to
the kept row first.
"""
import re
from datetime import date, timedelta

DATE_TOLERANCE_DAYS = 4
CATEGORY_RANK = {"manual": 4, "check": 3, "ai": 2, "rule": 1, None: 0}


def _norm(name):
    return (name or "").strip().lower()


def _compatible(uploaded_account, label, bank_name):
    """Is a statement's account the same as a synced account (shown in the app
    as `label`, called `bank_name` by the bank)?"""
    up = _norm(uploaded_account)
    if not up:
        return True  # statement uploaded without an account name
    if up in (_norm(label), _norm(bank_name)):
        return True
    # OFX/PDF statements are often labeled by the last digits of the account number
    digits = re.sub(r"\D", "", up)
    return len(digits) >= 4 and digits == up.replace(" ", "") and digits[-4:] in re.sub(r"\D", "", bank_name or "")


def _days(a, b):
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _words(desc):
    return set(re.findall(r"[a-z]{3,}", (desc or "").lower()))


def find_pairs(conn, only_ids=None):
    """Return [(synced_row, uploaded_row), ...] of likely duplicates.
    With only_ids, only pairs that include one of those transaction ids."""
    synced = conn.execute("SELECT * FROM transactions WHERE fingerprint LIKE 'sfin:%' ORDER BY date, id").fetchall()
    if not synced:
        return []
    uploaded = conn.execute("SELECT * FROM transactions WHERE fingerprint NOT LIKE 'sfin:%' ORDER BY date, id").fetchall()
    if not uploaded:
        return []
    bank_names = {r["label"]: r["name"] for r in conn.execute("SELECT label, name FROM simplefin_accounts")}

    # Date range each source covers, per account (synced by label, uploaded by account name)
    s_range, u_range = {}, {}
    for r in synced:
        lo, hi = s_range.get(r["account"], (r["date"], r["date"]))
        s_range[r["account"]] = (min(lo, r["date"]), max(hi, r["date"]))
    for r in uploaded:
        lo, hi = u_range.get(r["account"], (r["date"], r["date"]))
        u_range[r["account"]] = (min(lo, r["date"]), max(hi, r["date"]))

    def in_overlap(s, u):
        """Both rows fall in the period both sources cover (give or take the tolerance)."""
        slo, shi = s_range[s["account"]]
        ulo, uhi = u_range[u["account"]]
        if max(slo, ulo) > min(shi, uhi):
            return False  # the two sources don't cover any of the same days
        tol = timedelta(days=DATE_TOLERANCE_DAYS)
        lo = date.fromisoformat(max(slo, ulo)) - tol
        hi = date.fromisoformat(min(shi, uhi)) + tol
        return all(lo <= date.fromisoformat(d) <= hi for d in (s["date"], u["date"]))

    by_amount = {}
    for u in uploaded:
        by_amount.setdefault(round(u["amount"], 2), []).append(u)

    # Candidate pairs, best first: closest date, then most words in common
    cands = []
    for s in synced:
        for u in by_amount.get(round(s["amount"], 2), []):
            if _days(s["date"], u["date"]) > DATE_TOLERANCE_DAYS:
                continue
            if not _compatible(u["account"], s["account"], bank_names.get(s["account"])):
                continue
            if not in_overlap(s, u):
                continue
            cands.append((_days(s["date"], u["date"]), -len(_words(s["description"]) & _words(u["description"])),
                          s["id"], u["id"], s, u))
    cands.sort(key=lambda c: c[:4])
    used_s, used_u, pairs = set(), set(), []
    for _, _, sid, uid, s, u in cands:
        if sid in used_s or uid in used_u:
            continue
        used_s.add(sid)
        used_u.add(uid)
        if only_ids is None or sid in only_ids or uid in only_ids:
            pairs.append((s, u))
    pairs.sort(key=lambda p: (p[0]["date"], p[0]["id"]))
    return pairs


def merge(conn, keep_id, drop_id):
    """Keep `keep_id` (the synced row), carry over hand-made work from
    `drop_id` (the statement row), then delete `drop_id`."""
    keep = conn.execute("SELECT * FROM transactions WHERE id=?", (keep_id,)).fetchone()
    drop = conn.execute("SELECT * FROM transactions WHERE id=?", (drop_id,)).fetchone()
    if not keep or not drop:
        return False
    if drop["category"] and CATEGORY_RANK.get(drop["category_source"], 0) > CATEGORY_RANK.get(keep["category_source"], 0):
        conn.execute("UPDATE transactions SET category=?, category_source=? WHERE id=?",
                     (drop["category"], drop["category_source"], keep_id))
    elif drop["category"] and not keep["category"]:
        conn.execute("UPDATE transactions SET category=?, category_source=? WHERE id=?",
                     (drop["category"], drop["category_source"], keep_id))
    if drop["notes"] and drop["notes"] != keep["notes"]:
        notes = "; ".join(n for n in (keep["notes"], drop["notes"]) if n)
        conn.execute("UPDATE transactions SET notes=? WHERE id=?", (notes, keep_id))
    has_receipt = conn.execute("SELECT 1 FROM receipts WHERE transaction_id=?", (keep_id,)).fetchone()
    if has_receipt:
        conn.execute("UPDATE receipts SET transaction_id=NULL WHERE transaction_id=?", (drop_id,))
    else:
        conn.execute("UPDATE receipts SET transaction_id=? WHERE transaction_id=?", (keep_id, drop_id))
    conn.execute("UPDATE checks SET transaction_id=? WHERE transaction_id=?", (keep_id, drop_id))
    conn.execute("DELETE FROM transactions WHERE id=?", (drop_id,))
    if drop["import_id"]:
        conn.execute("UPDATE imports SET rows_added=MAX(rows_added-1, 0), rows_skipped=rows_skipped+1 WHERE id=?",
                     (drop["import_id"],))
    return True


def merge_pairs(conn, pairs):
    n = sum(1 for s, u in pairs if merge(conn, s["id"], u["id"]))
    conn.commit()
    return n
