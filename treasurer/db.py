"""SQLite storage for the treasurer app."""
import sqlite3
from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    name TEXT PRIMARY KEY,
    -- income | expense | payout (online-giving deposits, excluded from income
    -- because the giving records already count those gifts) | transfer
    kind TEXT NOT NULL,
    monthly_budget REAL,
    annual_budget REAL,              -- NULL = monthly budget x 12; set = an amount chosen for the year
    receipt_required INTEGER NOT NULL DEFAULT 1,  -- 0 = not flagged when a receipt is missing (e.g. payroll)
    parent TEXT,                     -- subcategory of this heading (a category of kind 'group')
    monthly_bill INTEGER NOT NULL DEFAULT 0,  -- 1 = a bill expected to be paid every month
    sort INTEGER                     -- order under its heading
);

CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL,
    category TEXT NOT NULL REFERENCES categories(name) ON UPDATE CASCADE,
    priority INTEGER NOT NULL DEFAULT 100
);

CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    filename TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT (datetime('now')),
    rows_added INTEGER NOT NULL DEFAULT 0,
    rows_skipped INTEGER NOT NULL DEFAULT 0,
    note TEXT
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,              -- ISO yyyy-mm-dd
    amount REAL NOT NULL,            -- negative = money out
    description TEXT NOT NULL,
    category TEXT REFERENCES categories(name) ON UPDATE CASCADE,
    category_source TEXT,            -- rule | manual | ai
    balance REAL,                    -- running balance if the bank provided it
    account TEXT,
    notes TEXT,
    import_id INTEGER REFERENCES imports(id),
    fingerprint TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date);

CREATE TABLE IF NOT EXISTS donations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    gross REAL NOT NULL,
    fee REAL NOT NULL DEFAULT 0,
    net REAL NOT NULL,
    donor TEXT,
    fund TEXT,
    method TEXT,
    platform TEXT,
    kind TEXT NOT NULL DEFAULT 'gift',   -- gift | rent | deposit (refundable security deposit)
    kind_source TEXT,                    -- NULL = from the fund name; 'manual' = set by hand
    fee_covered INTEGER,                 -- 1 = the payer added the processing fee (Planning Center "cover the fee")
    import_id INTEGER REFERENCES imports(id),
    fingerprint TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_don_date ON donations(date);

-- Photos of checks being deposited. One batch = one photo/upload, which
-- usually becomes one bank deposit; each check in it is a separate row.
CREATE TABLE IF NOT EXISTS check_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    original_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    received_date TEXT NOT NULL,     -- when the photo was emailed/uploaded (≈ deposit date)
    source TEXT,                     -- e.g. "emailed by x@y.com" or "uploaded"
    note TEXT,
    read_error TEXT,
    redacted INTEGER,                -- account numbers blacked out: NULL waiting, 1 done, 0 needs a look
    redaction_note TEXT,
    redact_attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES check_batches(id) ON DELETE CASCADE,
    payer TEXT,                      -- who wrote the check
    amount REAL,
    check_date TEXT,                 -- date written on the check
    check_number TEXT,
    memo TEXT,
    kind TEXT NOT NULL DEFAULT 'gift',   -- gift | rent | other
    transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_checks_tx ON checks(transaction_id);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    original_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
    date TEXT,
    amount REAL,                     -- positive total
    vendor TEXT,
    category TEXT,
    purpose TEXT,
    transaction_id INTEGER UNIQUE REFERENCES transactions(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS email_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    checked_at TEXT NOT NULL DEFAULT (datetime('now')),
    sender TEXT,
    subject TEXT,
    status TEXT NOT NULL,            -- processing | imported | rejected | no_attachments | error
    detail TEXT,
    has_checks INTEGER NOT NULL DEFAULT 0,  -- carried photos of checks
    trashed_at TEXT                  -- when the email was moved to Gmail's Trash
);

CREATE TABLE IF NOT EXISTS report_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    month TEXT NOT NULL,             -- report month YYYY-MM
    scheduled INTEGER NOT NULL,      -- 1 = the automatic monthly send, 0 = sent by hand
    status TEXT NOT NULL,            -- sending | sent | failed
    attempts INTEGER NOT NULL DEFAULT 0,
    recipients TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- One automatic send per report month
CREATE UNIQUE INDEX IF NOT EXISTS idx_sends_sched ON report_sends(month) WHERE scheduled = 1;

-- Bank accounts linked through SimpleFIN Bridge (the access URL itself is
-- stored encrypted in settings.simplefin_access)
CREATE TABLE IF NOT EXISTS simplefin_accounts (
    id TEXT PRIMARY KEY,             -- SimpleFIN's account id
    bank TEXT,
    name TEXT,                       -- the bank's account name
    label TEXT,                      -- account name used in the app (e.g. "Checking")
    enabled INTEGER NOT NULL DEFAULT 1,
    start_date TEXT,                 -- first day to import (optional)
    balance REAL,
    balance_date TEXT,
    last_synced TEXT,
    newest_txn TEXT,                 -- newest posted transaction SimpleFIN returned last sync
    returned_count INTEGER           -- how many transactions it returned
);

-- Student house: rooms, who lives in them (with dates, so the roster for
-- any day can be shown), and rent paid outside Planning Center/checks.
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unit TEXT NOT NULL,              -- e.g. "Unit 1"
    room TEXT NOT NULL,              -- e.g. "Room A"
    rent REAL NOT NULL,              -- monthly rent
    sort INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS residents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    move_in TEXT NOT NULL,
    move_out TEXT,                   -- last night in the room; NULL = still there
    other_names TEXT,                -- other names their rent is paid under (a parent), comma-separated
    opening_balance REAL,            -- owed (+) or paid ahead (-) when rent tracking started
    deposit_due REAL,                -- security deposit owed (a month's rent at move-in)
    deposit_prepaid INTEGER NOT NULL DEFAULT 0,  -- 1 = paid before it was tracked in the app
    deposit_refund_date TEXT,        -- when the deposit was refunded (after move-out)
    deposit_refund_amount REAL,      -- amount refunded (less than held if some was kept)
    deposit_refund_note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS rent_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resident_id INTEGER NOT NULL REFERENCES residents(id) ON DELETE CASCADE,
    date TEXT NOT NULL,
    amount REAL NOT NULL,
    note TEXT,                       -- e.g. "cash", "Venmo", "bank deposit"
    kind TEXT NOT NULL DEFAULT 'rent',   -- rent | deposit (security deposit)
    -- set when this is (part of) a bank deposit categorized Student Housing Rent
    transaction_id INTEGER REFERENCES transactions(id) ON DELETE CASCADE
);

-- Donor names from Planning Center person records (looked up once each)
CREATE TABLE IF NOT EXISTS pco_people (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS narratives (
    month TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

DEFAULT_CATEGORIES = [
    # Income
    ("Donations - Cash & Check", "income", None),
    ("Church & Conference Support", "income", None),
    ("Student Housing Rent", "income", None),
    ("Grants", "income", None),
    ("Fundraisers & Events", "income", None),
    ("Interest", "income", None),
    ("Other Income", "income", None),
    # Online giving payouts (the gifts themselves come from giving records)
    ("Online Giving Payout", "payout", None),
    # Security deposits are held for residents and refunded: not income or expense
    ("Security Deposits", "deposit", None),
    # Transfers between our own accounts
    ("Transfer", "transfer", None),
    # Expenses
    ("Staff & Payroll", "expense", None),
    ("Worship & Programs", "expense", None),
    ("Food & Fellowship", "expense", None),
    ("Missions & Outreach", "expense", None),
    ("Retreats & Travel", "expense", None),
    ("Student Ministry Supplies", "expense", None),
    ("Facilities & Utilities", "expense", None),
    ("Repairs & Maintenance", "expense", None),
    ("Insurance", "expense", None),
    ("Office & Administrative", "expense", None),
    ("Software & Subscriptions", "expense", None),
    ("Bank & Processing Fees", "expense", None),
    ("Apportionments & Dues", "expense", None),
    ("Other Expense", "expense", None),
]

PLANNING_CENTER_PAYOUT_RULES = [(p, "Online Giving Payout") for p in
                                ("PLANNINGCENTER", "PLANNING CTR", "PLANNING CNTR", "PCO PAYMENTS", "PCO GIVING")]

DEFAULT_RULES = [
    # Giving platforms: deposits from these are payouts of online gifts
    ("TITHE.LY", "Online Giving Payout"), ("TITHELY", "Online Giving Payout"),
    ("PUSHPAY", "Online Giving Payout"), ("GIVELIFY", "Online Giving Payout"),
    ("VANCO", "Online Giving Payout"), ("PLANNING CENTER", "Online Giving Payout"),
    ("ONEREALM", "Online Giving Payout"), ("SUBSPLASH", "Online Giving Payout"),
    ("PAYPAL TRANSFER", "Online Giving Payout"), ("STRIPE", "Online Giving Payout"),
    # Planning Center Payments (replaced direct Stripe payouts in Dec 2026);
    # banks often shorten the name
    *PLANNING_CENTER_PAYOUT_RULES,
    # Expenses
    ("GEORGIA POWER", "Facilities & Utilities"), ("CITY OF VALDOSTA", "Facilities & Utilities"),
    ("SPECTRUM", "Facilities & Utilities"), ("AT&T", "Facilities & Utilities"),
    ("COMCAST", "Facilities & Utilities"), ("ATMOS", "Facilities & Utilities"),
    ("WATER", "Facilities & Utilities"),
    ("PUBLIX", "Food & Fellowship"), ("WINN-DIXIE", "Food & Fellowship"),
    ("WINN DIXIE", "Food & Fellowship"), ("KROGER", "Food & Fellowship"),
    ("SAMS CLUB", "Food & Fellowship"), ("SAM'S CLUB", "Food & Fellowship"),
    ("CHICK-FIL-A", "Food & Fellowship"), ("PIZZA", "Food & Fellowship"),
    ("DOMINO", "Food & Fellowship"), ("ALDI", "Food & Fellowship"),
    ("HOME DEPOT", "Repairs & Maintenance"), ("LOWE'S", "Repairs & Maintenance"),
    ("LOWES", "Repairs & Maintenance"),
    ("STAPLES", "Office & Administrative"), ("OFFICE DEPOT", "Office & Administrative"),
    ("USPS", "Office & Administrative"),
    ("ADOBE", "Software & Subscriptions"), ("GOOGLE", "Software & Subscriptions"),
    ("MICROSOFT", "Software & Subscriptions"), ("ZOOM", "Software & Subscriptions"),
    ("CANVA", "Software & Subscriptions"), ("SPOTIFY", "Software & Subscriptions"),
    ("PLANNING CENTER ONLINE", "Software & Subscriptions"),
    # Planning Center's own charges (money going out); deposits from Planning
    # Center are payouts (rules only fire in the matching direction)
    ("PLANNING CENTER", "Software & Subscriptions"),
    ("CHURCH MUTUAL", "Insurance"), ("BROTHERHOOD MUTUAL", "Insurance"),
    ("GUSTO", "Staff & Payroll"), ("ADP", "Staff & Payroll"), ("PAYCHEX", "Staff & Payroll"),
    ("PAYROLL", "Staff & Payroll"),
    ("SERVICE CHARGE", "Bank & Processing Fees"), ("MONTHLY FEE", "Bank & Processing Fees"),
    ("OVERDRAFT", "Bank & Processing Fees"),
    ("INTEREST", "Interest"),
    ("TRANSFER TO", "Transfer"), ("TRANSFER FROM", "Transfer"),
    ("DELTA", "Retreats & Travel"), ("SOUTHWEST", "Retreats & Travel"),
    ("HOTEL", "Retreats & Travel"), ("SHELL OIL", "Retreats & Travel"),
    ("EXXON", "Retreats & Travel"), ("CHEVRON", "Retreats & Travel"),
    ("AMAZON", "Student Ministry Supplies"), ("AMZN", "Student Ministry Supplies"),
    ("WALMART", "Student Ministry Supplies"), ("WAL-MART", "Student Ministry Supplies"),
    ("TARGET", "Student Ministry Supplies"),
    ("COKESBURY", "Worship & Programs"), ("CCLI", "Worship & Programs"),
    ("UMC", "Apportionments & Dues"), ("CONFERENCE", "Apportionments & Dues"),
    # Rules only fire in the matching direction (income rules on deposits,
    # expense rules on withdrawals), so the same text can map both ways.
    ("CONFERENCE", "Church & Conference Support"), ("UMC", "Church & Conference Support"),
    ("MOBILE DEPOSIT", "Donations - Cash & Check"), ("DEPOSIT", "Donations - Cash & Check"),
]

# Starting layout (editable on the Housing page): 3 rooms at $375, 12 at $475
# Five units of three rooms: Unit 1 at $375, Units 2-5 at $475 (editable on the Housing page)
DEFAULT_ROOMS = [(f"Unit {u}", f"Room {r}", 375.0 if u == 1 else 475.0, 10 * u + i)
                 for u in (1, 2, 3, 4, 5) for i, r in enumerate("ABC")]
# The first layout shipped (Units 2-4 with Rooms A-D), replaced on upgrade if untouched
_OLD_DEFAULT_ROOMS = {("Unit 1", f"Room {r}", 375.0) for r in "ABC"} | \
    {(f"Unit {u}", f"Room {r}", 475.0) for u in (2, 3, 4) for r in "ABCD"}

PAYOUT_RULE_PRIORITY = 5

DEFAULT_SETTINGS = {
    "org_name": "VSU Wesley Foundation",
    "fiscal_year_start_month": "1",
    "receipt_required_over": "25",
    "report_recipients": "revmattstout@gmail.com",
    # Funds in the online payment records (e.g. Planning Center) that are
    # student housing rent rather than gifts. Comma-separated, whole words.
    "rent_funds": "Rent",
    # Funds that are refundable security deposits (checked before rent)
    "deposit_funds": "Deposit",
    "report_schedule_enabled": "1",
    "report_send_hour": "8",
}


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def connect(path):
    # The web server and the background-jobs process share this file: wait
    # briefly for each other's writes instead of failing, and use WAL so
    # readers never block behind a writer.
    conn = sqlite3.connect(path, detect_types=sqlite3.PARSE_DECLTYPES, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(conn):
    conn.executescript(SCHEMA)
    if conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0:
        conn.executemany(
            "INSERT INTO categories(name, kind, monthly_budget) VALUES (?,?,?)",
            DEFAULT_CATEGORIES,
        )
        conn.executemany(
            "INSERT INTO rules(pattern, category, priority) VALUES (?,?,?)",
            # Earlier entries win; longer, more specific patterns first.
            # Giving-platform payouts first, so "Deposit STRIPE TRANSFER" isn't caught
            # by the general "DEPOSIT" rule and counted as income a second time
            [(p, c, PAYOUT_RULE_PRIORITY if c == "Online Giving Payout" else 100 - min(len(p), 50))
             for p, c in DEFAULT_RULES],
        )
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?,?)", (k, v))
    # Upgrades for databases created by earlier versions
    cols = {r[1] for r in conn.execute("PRAGMA table_info(donations)")}
    if "kind_source" not in cols:
        conn.execute("ALTER TABLE donations ADD COLUMN kind_source TEXT")
    if "kind" not in cols:
        conn.execute("ALTER TABLE donations ADD COLUMN kind TEXT NOT NULL DEFAULT 'gift'")
        reclassify_rent(conn)
    conn.execute("INSERT OR IGNORE INTO categories(name, kind) VALUES ('Student Housing Rent', 'income')")
    if conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 0:
        conn.executemany("INSERT INTO rooms(unit, room, rent, sort) VALUES (?,?,?,?)", DEFAULT_ROOMS)
    _upgrade_room_layout(conn)
    if "annual_budget" not in {r[1] for r in conn.execute("PRAGMA table_info(categories)")}:
        conn.execute("ALTER TABLE categories ADD COLUMN annual_budget REAL")
    if "receipt_required" not in {r[1] for r in conn.execute("PRAGMA table_info(categories)")}:
        conn.execute("ALTER TABLE categories ADD COLUMN receipt_required INTEGER NOT NULL DEFAULT 1")
    if not get_setting(conn, "receipt_defaults_v1"):
        # Payroll has no receipts (pay stubs live with the payroll service)
        conn.execute("UPDATE categories SET receipt_required=0 WHERE name='Staff & Payroll'")
        set_setting(conn, "receipt_defaults_v1", "1")
    if not get_setting(conn, "receipt_defaults_v2"):
        # Regular utility bills don't need a receipt each month (receipts that do
        # come in are still matched to the charge)
        conn.execute("UPDATE categories SET receipt_required=0 WHERE name='Facilities & Utilities'")
        set_setting(conn, "receipt_defaults_v2", "1")
    rcols = {r[1] for r in conn.execute("PRAGMA table_info(residents)")}
    if "opening_balance" not in rcols:
        conn.execute("ALTER TABLE residents ADD COLUMN opening_balance REAL")
    for col, typ in (("deposit_due", "REAL"), ("deposit_prepaid", "INTEGER NOT NULL DEFAULT 0"),
                     ("deposit_refund_date", "TEXT"), ("deposit_refund_amount", "REAL"),
                     ("deposit_refund_note", "TEXT")):
        if col not in rcols:
            conn.execute(f"ALTER TABLE residents ADD COLUMN {col} {typ}")
    if not get_setting(conn, "deposits_v1"):
        # Current residents when deposit tracking began have all paid theirs; residents
        # who had already moved out are settled, so nothing is tracked for them.
        import datetime as _dt
        today = _dt.date.today().isoformat()
        conn.execute("UPDATE residents SET deposit_prepaid=1, deposit_due=COALESCE(deposit_due, "
                     "(SELECT rent FROM rooms WHERE rooms.id = residents.room_id)) "
                     "WHERE move_out IS NULL OR move_out >= ?", (today,))
        conn.execute("UPDATE residents SET deposit_due=0 WHERE move_out IS NOT NULL AND move_out < ?", (today,))
        set_setting(conn, "deposits_v1", "1")
    conn.execute("INSERT OR IGNORE INTO categories(name, kind) VALUES ('Security Deposits', 'deposit')")
    scols = {r[1] for r in conn.execute("PRAGMA table_info(simplefin_accounts)")}
    for col, typ in (("newest_txn", "TEXT"), ("returned_count", "INTEGER")):
        if col not in scols:
            conn.execute(f"ALTER TABLE simplefin_accounts ADD COLUMN {col} {typ}")
    if not get_setting(conn, "payout_rules_first_v1"):
        _payout_rules_first(conn)
        set_setting(conn, "payout_rules_first_v1", "1")
    if not get_setting(conn, "planning_center_rules_v1"):
        # Existing sites: add the Planning Center Payments rules, then file any
        # uncategorized deposits and charges they match
        have = {(r[0].upper(), r[1]) for r in conn.execute("SELECT pattern, category FROM rules")}
        for pattern, cat in PLANNING_CENTER_PAYOUT_RULES + [("PLANNING CENTER", "Software & Subscriptions")]:
            if (pattern, cat) not in have:
                conn.execute("INSERT INTO rules(pattern, category, priority) VALUES (?,?,?)",
                             (pattern, cat, PAYOUT_RULE_PRIORITY if cat == "Online Giving Payout"
                              else 100 - min(len(pattern), 50)))
        set_setting(conn, "planning_center_rules_v1", "1")
        from .categorize import apply_rules
        conn.commit()
        apply_rules(conn)
    if "transaction_id" not in {r[1] for r in conn.execute("PRAGMA table_info(rent_payments)")}:
        conn.execute("ALTER TABLE rent_payments ADD COLUMN transaction_id INTEGER "
                     "REFERENCES transactions(id) ON DELETE CASCADE")
    if "kind" not in {r[1] for r in conn.execute("PRAGMA table_info(rent_payments)")}:
        conn.execute("ALTER TABLE rent_payments ADD COLUMN kind TEXT NOT NULL DEFAULT 'rent'")
    bcols = {r[1] for r in conn.execute("PRAGMA table_info(check_batches)")}
    # Photos already on file start as "waiting" and are blacked out by the background jobs
    for col, typ in (("redacted", "INTEGER"), ("redaction_note", "TEXT"),
                     ("redact_attempts", "INTEGER NOT NULL DEFAULT 0")):
        if col not in bcols:
            conn.execute(f"ALTER TABLE check_batches ADD COLUMN {col} {typ}")
    if "fee_covered" not in {r[1] for r in conn.execute("PRAGMA table_info(donations)")}:
        conn.execute("ALTER TABLE donations ADD COLUMN fee_covered INTEGER")
        infer_fee_covered(conn)
        # Download Planning Center payments again so each one says whether the fee was covered
        conn.execute("DELETE FROM settings WHERE key='pco_synced_through'")
    ccols = {r[1] for r in conn.execute("PRAGMA table_info(categories)")}
    for col, typ in (("parent", "TEXT"), ("monthly_bill", "INTEGER NOT NULL DEFAULT 0"), ("sort", "INTEGER")):
        if col not in ccols:
            conn.execute(f"ALTER TABLE categories ADD COLUMN {col} {typ}")
    if not get_setting(conn, "facilities_subcategories_v1"):
        _facilities_subcategories(conn)
        set_setting(conn, "facilities_subcategories_v1", "1")
    if not get_setting(conn, "facilities_subcategories_v2"):
        _facilities_more(conn)
        set_setting(conn, "facilities_subcategories_v2", "1")
    ecols = {r[1] for r in conn.execute("PRAGMA table_info(email_log)")}
    if "has_checks" not in ecols:
        conn.execute("ALTER TABLE email_log ADD COLUMN has_checks INTEGER NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE email_log ADD COLUMN trashed_at TEXT")
        # Emails already imported: their log says "photo of checks, N checks read"
        conn.execute("UPDATE email_log SET has_checks=1 WHERE detail LIKE '%photo of checks,%'")
    conn.commit()


def _upgrade_room_layout(conn):
    """Switch the first default layout (Units 2-4, Rooms A-D) to five units of
    three rooms. Only runs once, only if the rooms were never edited, and never
    removes a room that has residents on record."""
    if get_setting(conn, "rooms_layout_v2"):
        return
    set_setting(conn, "rooms_layout_v2", "1")
    current = {(r["unit"], r["room"], r["rent"]) for r in conn.execute("SELECT unit, room, rent FROM rooms")}
    if current != _OLD_DEFAULT_ROOMS:
        return
    for u in (2, 3, 4):
        rid = conn.execute("SELECT id FROM rooms WHERE unit=? AND room='Room D'", (f"Unit {u}",)).fetchone()[0]
        if not conn.execute("SELECT 1 FROM residents WHERE room_id=?", (rid,)).fetchone():
            conn.execute("DELETE FROM rooms WHERE id=?", (rid,))
    for i, r in enumerate("ABC"):
        conn.execute("INSERT INTO rooms(unit, room, rent, sort) VALUES ('Unit 5', ?, 475.0, ?)", (f"Room {r}", 50 + i))


RENT_CATEGORY = "Student Housing Rent"


def rent_patterns(conn):
    raw = get_setting(conn, "rent_funds", "Rent") or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


def is_rent_fund(fund, patterns):
    """True if the fund name contains any pattern as a whole word,
    e.g. "Rent" matches "Rent", "Rent - Fall 2026", "Housing rent" but not "Parent"."""
    import re
    return any(re.search(rf"(?<![A-Za-z]){re.escape(p)}(?![A-Za-z])", fund or "", re.IGNORECASE)
               for p in patterns)


def deposit_patterns(conn):
    raw = get_setting(conn, "deposit_funds", "Deposit") or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


def fund_kind(fund, rent_pats, deposit_pats):
    """gift | rent | deposit for an online payment, from its fund name."""
    if is_rent_fund(fund, deposit_pats):
        return "deposit"
    return "rent" if is_rent_fund(fund, rent_pats) else "gift"


def reclassify_rent(conn):
    """Re-mark online payments as gift, rent or security deposit from their fund
    name. Payments changed by hand on the Giving & Rent page keep what was chosen."""
    rp, dp = rent_patterns(conn), deposit_patterns(conn)
    for r in conn.execute("SELECT id, fund FROM donations WHERE kind_source IS NULL").fetchall():
        conn.execute("UPDATE donations SET kind=? WHERE id=?", (fund_kind(r["fund"], rp, dp), r["id"]))
    if "fee_covered" in {c[1] for c in conn.execute("PRAGMA table_info(donations)")}:
        infer_fee_covered(conn)


def get_setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row and row["value"] is not None else default


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _payout_rules_first(conn):
    """Upgrade: give payout rules top priority and re-file deposits that a
    general income rule had categorized but a payout rule also matches."""
    conn.execute("UPDATE rules SET priority=? WHERE category IN (SELECT name FROM categories WHERE kind='payout')",
                 (PAYOUT_RULE_PRIORITY,))
    payout_rules = conn.execute("SELECT r.pattern, r.category FROM rules r JOIN categories c ON c.name=r.category "
                                "WHERE c.kind='payout'").fetchall()
    for t in conn.execute("SELECT id, description FROM transactions WHERE amount > 0 AND "
                          "(category IS NULL OR category_source='rule')").fetchall():
        text = (t["description"] or "").upper()
        hit = next((r["category"] for r in payout_rules if r["pattern"].upper() in text), None)
        if hit:
            conn.execute("UPDATE transactions SET category=?, category_source='rule' WHERE id=?", (hit, t["id"]))


FACILITIES = "Facilities & Utilities"
# (name, monthly bill, receipt needed); in report order
FACILITIES_SUBCATEGORIES = [
    ("Mortgage", 1, 0), ("Electric Bill", 1, 0), ("City Utilities", 1, 0), ("Internet", 1, 0),
    ("Insurance", 1, 1), ("Repairs", 0, 1), ("Other Facilities", 0, 0),
]
# Bank description text -> subcategory, for the old Facilities & Utilities rules
FACILITIES_RULES = [
    ("GEORGIA POWER", "Electric Bill"), ("CITY OF VALDOSTA", "City Utilities"), ("WATER", "City Utilities"),
    ("SPECTRUM", "Internet"), ("AT&T", "Internet"), ("COMCAST", "Internet"), ("MORTGAGE", "Mortgage"),
]


def _facilities_subcategories(conn):
    """Upgrade: make Facilities & Utilities a heading with subcategories, so each
    bill shows on its own line. The existing Insurance and Repairs & Maintenance
    categories move under it; utility rules and transactions are re-filed."""
    conn.execute("INSERT OR IGNORE INTO categories(name, kind) VALUES (?, 'expense')", (FACILITIES,))
    old = conn.execute("SELECT * FROM categories WHERE name=?", (FACILITIES,)).fetchone()
    if conn.execute("SELECT 1 FROM categories WHERE name='Repairs & Maintenance'").fetchone() and \
            not conn.execute("SELECT 1 FROM categories WHERE name='Repairs'").fetchone():
        # Renaming carries the rules and transactions with it
        conn.execute("UPDATE categories SET name='Repairs' WHERE name='Repairs & Maintenance'")
        conn.execute("UPDATE receipts SET category='Repairs' WHERE category='Repairs & Maintenance'")
    for i, (name, bill, receipt) in enumerate(FACILITIES_SUBCATEGORIES):
        if conn.execute("SELECT 1 FROM categories WHERE name=?", (name,)).fetchone():
            conn.execute("UPDATE categories SET parent=?, monthly_bill=?, sort=?, kind='expense' WHERE name=?",
                         (FACILITIES, bill, i, name))
        else:
            conn.execute("INSERT INTO categories(name, kind, parent, monthly_bill, sort, receipt_required) "
                         "VALUES (?, 'expense', ?, ?, ?, ?)", (name, FACILITIES, bill, i, receipt))
    # The heading's own budget goes to "Other Facilities" until it's split up
    conn.execute("UPDATE categories SET monthly_budget=COALESCE(monthly_budget, ?), "
                 "annual_budget=COALESCE(annual_budget, ?) WHERE name='Other Facilities'",
                 (old["monthly_budget"], old["annual_budget"]))
    conn.execute("UPDATE categories SET kind='group', monthly_budget=NULL, annual_budget=NULL, parent=NULL "
                 "WHERE name=?", (FACILITIES,))
    # Rules: send each utility to its own line; anything else to Other
    have = {r["pattern"].upper() for r in conn.execute("SELECT pattern FROM rules")}
    for pattern, cat in FACILITIES_RULES:
        conn.execute("UPDATE rules SET category=? WHERE category=? AND upper(pattern)=?", (cat, FACILITIES, pattern))
        if pattern not in have:
            conn.execute("INSERT INTO rules(pattern, category, priority) VALUES (?,?,?)",
                         (pattern, cat, 100 - min(len(pattern), 50)))
    conn.execute("UPDATE rules SET category='Other Facilities' WHERE category=?", (FACILITIES,))
    # Transactions and receipts filed under the old category
    patterns = [(p, c) for p, c in FACILITIES_RULES] + [
        (r["pattern"].upper(), r["category"]) for r in conn.execute(
            "SELECT pattern, category FROM rules WHERE category IN (SELECT name FROM categories WHERE parent=?)",
            (FACILITIES,))]
    for t in conn.execute("SELECT id, description FROM transactions WHERE category=?", (FACILITIES,)).fetchall():
        text = (t["description"] or "").upper()
        cat = next((c for p, c in patterns if p in text), "Other Facilities")
        conn.execute("UPDATE transactions SET category=? WHERE id=?", (cat, t["id"]))
    conn.execute("UPDATE receipts SET category=COALESCE((SELECT t.category FROM transactions t "
                 "WHERE t.id = receipts.transaction_id), 'Other Facilities') WHERE category=?", (FACILITIES,))


# Added later: (name, monthly bill, receipt required), and the order of the
# whole list under the heading
FACILITIES_MORE = [("Gas Bill", 1, 0), ("Lawn Care", 0, 1), ("Exterminator", 0, 1)]
FACILITIES_ORDER = ["Mortgage", "Electric Bill", "Gas Bill", "City Utilities", "Internet", "Insurance",
                    "Lawn Care", "Exterminator", "Repairs", "Other Facilities"]
FACILITIES_MORE_RULES = [
    ("ATMOS", "Gas Bill"), ("NATURAL GAS", "Gas Bill"),
    ("TERMINIX", "Exterminator"), ("ORKIN", "Exterminator"), ("PEST", "Exterminator"),
    ("LAWN", "Lawn Care"),
]


def _facilities_more(conn):
    """Upgrade: add Gas Bill, Lawn Care and Exterminator under Facilities &
    Utilities, and move matching rules and transactions out of Other Facilities."""
    if not conn.execute("SELECT 1 FROM categories WHERE name=? AND kind='group'", (FACILITIES,)).fetchone():
        return
    for name, bill, receipt in FACILITIES_MORE:
        if conn.execute("SELECT 1 FROM categories WHERE name=?", (name,)).fetchone():
            conn.execute("UPDATE categories SET parent=?, kind='expense' WHERE name=?", (FACILITIES, name))
        else:
            conn.execute("INSERT INTO categories(name, kind, parent, monthly_bill, receipt_required) "
                         "VALUES (?, 'expense', ?, ?, ?)", (name, FACILITIES, bill, receipt))
    for i, name in enumerate(FACILITIES_ORDER):
        conn.execute("UPDATE categories SET sort=? WHERE name=? AND parent=?", (i, name, FACILITIES))
    have = {r["pattern"].upper() for r in conn.execute("SELECT pattern FROM rules")}
    for pattern, cat in FACILITIES_MORE_RULES:
        conn.execute("UPDATE rules SET category=? WHERE category='Other Facilities' AND upper(pattern)=?",
                     (cat, pattern))
        if pattern not in have:
            conn.execute("INSERT INTO rules(pattern, category, priority) VALUES (?,?,?)",
                         (pattern, cat, 100 - min(len(pattern), 50)))
    for t in conn.execute("SELECT id, description FROM transactions WHERE category='Other Facilities'").fetchall():
        text = (t["description"] or "").upper()
        cat = next((c for p, c in FACILITIES_MORE_RULES if p in text), None)
        if cat:
            conn.execute("UPDATE transactions SET category=? WHERE id=?", (cat, t["id"]))
            conn.execute("UPDATE receipts SET category=? WHERE transaction_id=? AND category='Other Facilities'",
                         (cat, t["id"]))


def groups(conn):
    """{heading: [subcategory names in order]}"""
    out = {}
    for r in conn.execute("SELECT c.name, c.parent FROM categories c JOIN categories p ON p.name = c.parent "
                          "WHERE p.kind='group' ORDER BY c.parent, COALESCE(c.sort, 999), c.name"):
        out.setdefault(r["parent"], []).append(r["name"])
    for r in conn.execute("SELECT name FROM categories WHERE kind='group'"):
        out.setdefault(r["name"], [])
    return out


# What a rent or deposit payment counts toward the resident's balance: when the
# payer covered the processing fee, the fee part pays the fee, not rent.
CREDITED = "(CASE WHEN fee_covered=1 THEN gross - fee ELSE gross END)"


def infer_fee_covered(conn):
    """For rent and deposit payments from uploaded files (which don't say whether
    the fee was covered): an odd total whose amount after fees is a round number
    (e.g. $485.24 paid, $475.00 after fees) means the payer covered the fee."""
    for d in conn.execute("SELECT id, gross, fee FROM donations WHERE fee_covered IS NULL "
                          "AND kind IN ('rent','deposit') AND fee > 0").fetchall():
        g, n = round(d["gross"] * 100), round((d["gross"] - d["fee"]) * 100)
        if g % 50 and not n % 50:
            conn.execute("UPDATE donations SET fee_covered=1 WHERE id=?", (d["id"],))


def annual_budget(row):
    """A category's budget for the year: the amount set for the year, else the
    monthly budget x 12. None when neither is set."""
    if row["annual_budget"] is not None:
        return row["annual_budget"]
    return round(row["monthly_budget"] * 12, 2) if row["monthly_budget"] else None
