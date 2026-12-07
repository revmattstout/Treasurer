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


ALIAS_MIN_MATCHES = 2
ALIAS_MIN_SHARE = 0.6


def _greedy(cands):
    """One-to-one pairs from (sort key..., s, u) candidates, best first."""
    used_s, used_u, pairs = set(), set(), []
    for c in sorted(cands, key=lambda c: c[:4]):
        s, u = c[4], c[5]
        if s["id"] in used_s or u["id"] in used_u:
            continue
        used_s.add(s["id"])
        used_u.add(u["id"])
        pairs.append((s, u))
    return pairs


def analyze(conn, only_ids=None):
    """Find duplicates. Returns (pairs, aliases):
      pairs   [(synced_row, uploaded_row), ...]
      aliases [(synced_account, statement_account, matches), ...] for accounts
              that go by different names but are evidently the same account
              (their transactions match), e.g. "CONVENIENCE DRFT 86-9 (9869)"
              from the bank and "Operating Checking" on uploaded statements.
    With only_ids, only pairs that include one of those transaction ids."""
    synced = conn.execute("SELECT * FROM transactions WHERE fingerprint LIKE 'sfin:%' ORDER BY date, id").fetchall()
    uploaded = conn.execute("SELECT * FROM transactions WHERE fingerprint NOT LIKE 'sfin:%' ORDER BY date, id").fetchall()
    if not synced or not uploaded:
        return [], []
    bank_names = {r["label"]: r["name"] for r in conn.execute("SELECT label, name FROM simplefin_accounts")}

    # Date range each source covers, per account (synced by label, uploaded by account name)
    s_range, u_range = {}, {}
    for r in synced:
        lo, hi = s_range.get(r["account"], (r["date"], r["date"]))
        s_range[r["account"]] = (min(lo, r["date"]), max(hi, r["date"]))
    for r in uploaded:
        lo, hi = u_range.get(r["account"], (r["date"], r["date"]))
        u_range[r["account"]] = (min(lo, r["date"]), max(hi, r["date"]))
    tol = timedelta(days=DATE_TOLERANCE_DAYS)

    def window(sa, ua):
        """The period both sources cover for this pair of accounts (give or take the tolerance)."""
        slo, shi = s_range[sa]
        ulo, uhi = u_range[ua]
        if max(slo, ulo) > min(shi, uhi):
            return None  # they don't cover any of the same days
        return (date.fromisoformat(max(slo, ulo)) - tol, date.fromisoformat(min(shi, uhi)) + tol)

    windows = {}

    def in_window(r, w):
        return w[0] <= date.fromisoformat(r["date"]) <= w[1]

    by_amount = {}
    for u in uploaded:
        by_amount.setdefault(round(u["amount"], 2), []).append(u)

    # Every same-amount, nearby-date candidate in a shared period, grouped by account pair
    groups = {}
    for s_ in synced:
        for u in by_amount.get(round(s_["amount"], 2), []):
            if _days(s_["date"], u["date"]) > DATE_TOLERANCE_DAYS:
                continue
            key = (s_["account"], u["account"])
            if key not in windows:
                windows[key] = window(*key)
            w = windows[key]
            if w is None or not (in_window(s_, w) and in_window(u, w)):
                continue
            groups.setdefault(key, []).append(
                (_days(s_["date"], u["date"]), -len(_words(s_["description"]) & _words(u["description"])),
                 s_["id"], u["id"], s_, u))

    # Which account pairs are the same account?
    same, aliases = set(), []
    for (sa, ua), cands in groups.items():
        if _compatible(ua, sa, bank_names.get(sa)):
            same.add((sa, ua))
            continue
        # Different names: decide from the data. Most transactions in the shared
        # period must match one-to-one (two different accounts rarely share most
        # of their amounts and dates).
        m = len(_greedy(cands))
        w = windows[(sa, ua)]
        s_n = sum(1 for r in synced if r["account"] == sa and in_window(r, w))
        u_n = sum(1 for r in uploaded if r["account"] == ua and in_window(r, w))
        if m >= ALIAS_MIN_MATCHES and m >= ALIAS_MIN_SHARE * min(s_n, u_n):
            same.add((sa, ua))
            if ua:
                aliases.append((sa, ua, m))

    pairs = _greedy([c for key, cands in groups.items() if key in same for c in cands])
    if only_ids is not None:
        pairs = [(s_, u) for s_, u in pairs if s_["id"] in only_ids or u["id"] in only_ids]
    pairs.sort(key=lambda p: (p[0]["date"], p[0]["id"]))
    aliases.sort(key=lambda a: -a[2])
    return pairs, aliases


def find_pairs(conn, only_ids=None):
    """[(synced_row, uploaded_row), ...] of likely duplicates."""
    return analyze(conn, only_ids)[0]


def unify_names(conn, aliases, only_default=True):
    """Give a bank-connection account the name used on uploaded statements, so
    the account's history (and its balance in reports) is under one name.

    With only_default, only accounts still using the bank's own name are
    renamed (a name the treasurer typed on the Bank connection page is kept).
    Returns [(old_name, new_name), ...]."""
    done, renamed = set(), []
    for sa, ua, _m in aliases:
        if sa in done or not ua or sa == ua:
            continue
        acct = conn.execute("SELECT * FROM simplefin_accounts WHERE label=?", (sa,)).fetchone()
        if only_default and acct and acct["label"] != acct["name"]:
            continue
        if conn.execute("SELECT 1 FROM simplefin_accounts WHERE label=?", (ua,)).fetchone():
            continue  # another bank account already uses that name
        rename_synced_account(conn, sa, ua)
        done.add(sa)
        renamed.append((sa, ua))
    conn.commit()
    return renamed


def rename_synced_account(conn, old, new):
    conn.execute("UPDATE simplefin_accounts SET label=? WHERE label=?", (new, old))
    conn.execute("UPDATE transactions SET account=? WHERE account=? AND fingerprint LIKE 'sfin:%'", (new, old))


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
    conn.execute("UPDATE rent_payments SET transaction_id=? WHERE transaction_id=?", (keep_id, drop_id))
    conn.execute("DELETE FROM transactions WHERE id=?", (drop_id,))
    if drop["import_id"]:
        conn.execute("UPDATE imports SET rows_added=MAX(rows_added-1, 0), rows_skipped=rows_skipped+1 WHERE id=?",
                     (drop["import_id"],))
    return True


def merge_pairs(conn, pairs):
    n = sum(1 for s, u in pairs if merge(conn, s["id"], u["id"]))
    conn.commit()
    return n



# ---------------------------------------------------------------- online gifts / rent payments

def giving_duplicates(conn):
    """Online payments imported twice (e.g. the same export uploaded once with a
    platform picked and once without). Same date, name and gross amount, from
    different uploads. Returns [{"keep": row, "remove": [rows]}].

    Within a group, the count kept is the most any single upload had (so two
    genuine identical payments on one day stay two). The copy kept is the one
    whose Gift/Rent was set by hand, else the most recently imported (newest fees)."""
    groups = {}
    for r in conn.execute("SELECT * FROM donations ORDER BY id"):
        groups.setdefault((r["date"], (r["donor"] or "").strip().lower(), round(r["gross"], 2)), []).append(r)
    out = []
    for rows in groups.values():
        if len(rows) < 2:
            continue
        per_import = {}
        for r in rows:
            per_import.setdefault(r["import_id"], []).append(r)
        keep_n = max(len(v) for v in per_import.values())
        if keep_n >= len(rows):
            continue
        ranked = sorted(rows, key=lambda r: (r["kind_source"] == "manual", r["import_id"] or 0, r["id"]), reverse=True)
        keepers, extras = ranked[:keep_n], ranked[keep_n:]
        for i, k in enumerate(keepers):
            mine = extras[i::keep_n]
            if mine:
                out.append({"keep": k, "remove": mine})
    out.sort(key=lambda g: (g["keep"]["date"], g["keep"]["donor"]), reverse=True)
    return out


def remove_giving_duplicates(conn, groups, chosen_ids=None):
    """Delete the extra copies. If any copy had a Gift/Rent choice made by hand,
    the kept one gets it."""
    n = 0
    for g in groups:
        keep = g["keep"]
        for r in g["remove"]:
            if chosen_ids is not None and r["id"] not in chosen_ids:
                continue
            if r["kind_source"] == "manual" and keep["kind_source"] != "manual":
                conn.execute("UPDATE donations SET kind=?, kind_source='manual' WHERE id=?", (r["kind"], keep["id"]))
            conn.execute("DELETE FROM donations WHERE id=?", (r["id"],))
            n += 1
    conn.commit()
    return n
