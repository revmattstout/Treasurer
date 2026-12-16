# Wesley Treasurer

Monthly financial reports for the **VSU Wesley Foundation**. You upload bank statements, online giving records and receipts, and it produces a board-ready monthly treasurer's report.

## What it does

- **Bank statements:** imports CSV or OFX/QFX/QBO exports from online banking. With the Claude integration turned on, it also reads PDF statements. It finds the columns itself (Date/Posting Date, Amount or Debit/Credit, Balance…), skips rows it has already imported, and supports several accounts (e.g. checking and savings).
- **Online giving:** imports CSV exports from Tithe.ly, Pushpay, Givelify, PayPal, Planning Center, Vanco and similar platforms. It reads gross, fee, net, donor and fund, and skips failed or pending gifts.
- **Receipts:** accepts photos or PDFs. Each receipt is matched automatically to the bank charge with the same amount within a few days. With Claude on, the vendor, date and total are read from the image; otherwise you type them in.
- **Categorization:** editable "description contains…" rules come preloaded for common vendors (Publix, Georgia Power, Gusto, Tithe.ly…). Tick **always** when you pick a category and it becomes a rule. Claude can also suggest categories for the rest, and those are marked **AI** so you can review them.
- **Monthly report:** shows
  - a statement of activities (this month, prior month, fiscal YTD, budget, variance)
  - giving by fund
  - bank beginning and ending balances per account
  - giving fees and payout reconciliation
  - withdrawals missing receipts
  - largest payees
  - an editable narrative, which Claude can draft for you

  You can print it, save it as a PDF, or download it as CSV.

### Student housing rent

Residents of the student house pay rent through Planning Center, in the same export as online gifts. Any payment whose **fund** is "Rent" is treated as rent, not as a gift:

- **On the report:** rent has its own income line, **Student Housing Rent**, which you can budget like any category. It also gets its own section showing total collected, how many residents paid, and a list of who paid and when.
- **Giving totals:** gift counts, donor counts, and the average gift leave rent out.
- **Fees:** Planning Center fees on rent are included under processing fees. The payout reconciliation compares deposits against gifts and rent together, because Planning Center pays both out in the same deposits.
- **Rent paid by check:** categorize the bank deposit as **Student Housing Rent** and it's included in the rent total.
- **A resident picked the wrong fund** (e.g. paid rent to "General Fund"): on **Giving & Rent**, change that payment's **Counts as** to **Rent**, or the reverse. The payment moves between giving and rent in every report. Your choice is kept if the file is imported again or the rent fund names change. **undo** goes back to sorting by fund.
- **Other fund names:** if rent shows up under another fund name (e.g. "Housing Deposit"), add it under **Settings → Student housing rent**.

### Student house: rooms and rent status

**Housing → Rooms** lists who is in each room, by unit, with each room's monthly rent. There are five units of three rooms each: Unit 1 at $375 and Units 2–5 at $475. Change the layout under **Rooms and rents**.

- **Adding a student:** use **Add student** on a vacant room. Enter their name as it appears in Planning Center and their move-in date.
- **Moving out:** use **Edit → Move out** when they leave. Their history is kept.
- **Other payers:** if a parent pays, add the parent's name under "Rent also paid by".
- **Past dates:** pick any date in "Who lived here on" to see who lived there then.

**Housing → Rent status** shows, for any month, each resident's status (paid, partly paid or not paid), how far they're paid through, and their balance.

- **Running balance:** rent is due for every month a resident lives in a room. Every payment counts toward it in order, so a lump sum at the start of the semester shows them as paid for as many months as it covers.
- **What counts as a payment:**
  - Planning Center payments counted as rent.
  - Photographed rent checks.
  - Payments you record by hand (cash, Venmo).
  - **Rent deposited at the bank:** a deposit categorized **Student Housing Rent** (such as a rent check) appears on **Giving & Rent → Rent deposited at the bank**. Assign it to the student who paid. One deposit can be split between students. Any part already covered by a photographed rent check is counted only once.

  The first three are matched by name. Payments from a name that matches no resident are listed so you can link them once.
- **Where it shows up:** residents behind on rent appear on the dashboard and in the treasurer's report. The board report shows counts only: rooms filled, residents paid up, residents behind and the amount owed.

### Security deposits

New residents pay one month's rent as a refundable security deposit. Residents already living in the house when this started are marked as paid.

- **Online deposits:** on **Giving & Rent**, set a deposit payment's **Counts as** to **Security deposit**. A fund named "Deposit" is tagged automatically.
- **Deposits by check:** mark the check photo as Security deposit, or categorize the bank deposit as **Security Deposits** and assign it to the student on Giving & Rent.
- **Cash and other methods:** record them on the Security deposits page.
- **Housing → Security deposits** shows who still owes a deposit, whose deposit is held, and after move-out, who needs a refund. Record the refund there, including any amount kept for damage.
- **Accounting:** deposits are held for residents, so they're not counted as income or giving. Refund checks categorized **Security Deposits** aren't counted as expenses. Reports show deposits received, refunded and held.

### Deposited checks: who gave

The bank statement only says "MOBILE DEPOSIT $350". Email a photo of the checks you're depositing with **deposit** or **checks** in the subject, or upload it under **Upload → Checks you deposited**.

**What happens:**

1. Claude reads each check in the photo: who it's from, the amount, check number, date and memo. It's told never to copy account or routing numbers.
2. The checks are matched to the bank deposit. A photo of several checks is matched to one deposit equal to their total. Otherwise each check is matched to a deposit of its own amount.
3. Matching runs again whenever a bank statement is imported, so the photo can come before or after the statement.
4. A check whose memo says "rent", or whose writer already pays rent online, counts as **Student Housing Rent**. Other checks count as gifts.
5. The monthly report gets a **Gifts by check** section listing donors. Residents who paid rent by check appear in the rent section.
6. Deposits are split between gifts and rent according to their checks, so the totals are right even when a deposit mixes both.

**Fixing mistakes:** handwriting can be misread. The **Checks** page shows each photo next to what was read. You can fix names and amounts, add a check that was missed, mark a check as gift, rent or other, and match a photo to a deposit by hand.

**Privacy:**

- Donor names appear in the app and in the CSV attachment. The email body only shows totals.
- **Account numbers are blacked out.** Before a check photo is saved, Claude finds the routing and account number line along the bottom of each check and the app paints over it in solid black. Claude then looks again, and covers anything still showing. Only the blacked-out copy is kept, and the photo's hidden details (such as where it was taken) are removed. iPhone HEIC photos work too.
  - A photo Claude can't confirm is marked **check the photo** on the Checks page: open it, and delete it if any numbers show (or click **try blacking out again**).
  - Photos already on file when this was added are blacked out a few at a time by the background jobs.
  - Without the Anthropic API key, photos wait (marked **waiting to black out**) until it's set.
  - Once a check photo email is imported, the app moves that email to the treasurer Gmail's **Trash**, which Gmail empties after 30 days. Receipts, statements and other email are left alone. To keep check emails instead, set `TREASURER_EMAIL_KEEP_CHECK_EMAILS=1`. Copies in the **sender's** Sent folder aren't touched.
- You can delete a photo once its checks are matched, and the names and amounts are kept.

### Facilities & Utilities and monthly bills

**Facilities & Utilities** is a subheading on every report, with a line for each bill under it:

- Mortgage
- Electric Bill
- Gas Bill
- City Utilities
- Internet
- Insurance
- Lawn Care
- Exterminator
- Repairs
- Other Facilities

The subheading shows the total of its lines, which are listed alphabetically (including ones you add in Settings). Every line appears each month, even at $0.

Bank descriptions are filed automatically:

| Bank description | Line |
| --- | --- |
| GEORGIA POWER | Electric Bill |
| ATMOS, NATURAL GAS | Gas Bill |
| CITY OF VALDOSTA, WATER | City Utilities |
| SPECTRUM, AT&T, COMCAST | Internet |
| MORTGAGE | Mortgage |
| CHURCH MUTUAL, BROTHERHOOD MUTUAL | Insurance |
| LAWN | Lawn Care |
| TERMINIX, ORKIN, PEST | Exterminator |
| HOME DEPOT, LOWE'S | Repairs |
| anything else | Other Facilities |

**Monthly bills:** Mortgage, Electric Bill, Gas Bill, City Utilities, Internet and Insurance are marked **Monthly bill** in Settings.

- **Report page:** a **Monthly bills** table shows each bill as paid (with the dates), not paid yet (the month isn't over), or not paid.
- **Board PDF:** shows "Monthly bills paid: 4 of 5", followed by the names of any unpaid bills.

A bill counts as paid when a withdrawal that month is in its category. If the mortgage lender's name isn't caught automatically, set its category to Mortgage once on the Transactions page and check **always**.

To see everything in one category, pick it from the **All categories** menu on the Transactions page. Picking a heading such as Facilities & Utilities shows everything under it. The page shows the count and total of what's listed, and the filter works with the month menu and search.

You can check or uncheck **Monthly bill** for any expense category in Settings, and add more lines with **Add a category → Under heading**.

### How online giving is counted

Gifts are counted **once**, from the giving records, at their gross amount by fund. When the platform later deposits the lump-sum payout in the bank, that deposit is categorized **Online Giving Payout** and isn't counted as income again. Platform fees appear under **Bank & Processing Fees**. The report also compares net gifts to payouts deposited, so a missing payout stands out.

**Residents who cover the processing fee:** when a resident checks "cover the fee" in Planning Center, the extra pays the fee, so it doesn't count toward their rent.

- **Example:** a $475 rent payment charged as $485.75 counts as $475 of rent. The $10.75 pays the processing fee: it isn't rent income, it isn't one of our fee expenses, and it isn't a credit on the resident's balance.
- **Planning Center sync:** each payment says whether the fee was covered.
- **Uploaded giving files:** these don't say. A rent or deposit payment whose amount after fees is a round number (like $485.24 paid, $475.00 after fees) is treated as fee-covered.
- **Gifts:** gifts with a covered fee still count in full, since the giver chose to give more.

**Half-price summers (through summer 2026):** residents used to pay half rent in June and July. Those months are charged half price. Summers after 2026 are full rent.

- **Before rent was counted:** a half-rent payment made in a summer month before the "Rent is counted from" month pays that summer month instead of becoming a credit. A full month's rent paid late in July still counts as an early payment for August.
- **Change it:** on **Rent status**, pick the half-price months and the last summer the policy applied. Clear the year to charge full rent every summer.

If you only upload bank statements, recategorize those payout deposits as **Donations – Cash & Check** (or another income category).

## Running it

Requires Python 3.10+.

```bash
pip install -r requirements.txt
python run.py            # then open http://127.0.0.1:5000
```

Data is stored in `instance/` (a SQLite database plus the receipt files). Back that folder up. Set `TREASURER_DATA_DIR` to keep it somewhere else.

## Putting it on the web (Render)

The repository includes a `render.yaml` that sets everything up on [Render](https://render.com). It costs about **$7.25/month**: a Starter instance plus a 1 GB disk. The free tier won't work, because it sleeps (so email isn't checked and the report isn't sent) and deletes uploaded files whenever it restarts.

1. Sign up at render.com with your GitHub account.
2. Click **New → Blueprint** and choose the `treasurer` repository.
3. Render asks for the secret settings. Fill in:
   - **APP_PASSWORD**: the password everyone will use to sign in. **Required.** The site refuses to show anything until it's set.
   - **TREASURER_EMAIL_APP_PASSWORD**: the 16-letter Gmail app password.
   - **TREASURER_EMAIL_ALLOWED_SENDERS**: the addresses allowed to email in receipts.
   - **ANTHROPIC_API_KEY**: optional. It lets Claude read receipts and PDFs and draft summaries.
   - **TREASURER_APP_URL**: leave it blank for now.
4. Click **Apply**. After a few minutes the site is live at an address like `https://wesley-treasurer.onrender.com`.
5. Copy that address into **TREASURER_APP_URL** (Environment tab), so the monthly email links back to the report.

Your data lives on the Render disk at `/var/data`. Render snapshots disks daily. For an extra copy, download each month's CSV from the report page.

Each time new code is pushed to the branch, Render redeploys automatically.

### Optional settings

Copy `.env.example` to `.env` and fill it in, or set these as environment variables. The `.env` file is git-ignored.

| Variable | Purpose |
|---|---|
| `ANTHROPIC_API_KEY` | Turns on Claude: reading receipts and PDF statements, category suggestions, narrative drafts |
| `APP_PASSWORD` | Requires a password to use the app. **Set this if anyone else can reach the server.** |
| `TREASURER_DATA_DIR` | Where the database and receipts are stored |
| `HOST` / `PORT` | Listen address (default `127.0.0.1:5000`) |
| `TREASURER_MODEL` | Claude model (default `claude-opus-5-5`) |
| `TREASURER_EMAIL_ADDRESS`, `TREASURER_EMAIL_APP_PASSWORD`, `TREASURER_EMAIL_ALLOWED_SENDERS`, `TREASURER_EMAIL_POLL_MINUTES` | Email import (see below) |

When Claude is on, receipt images, PDF statements and transaction descriptions are sent to Anthropic's API. The narrative prompt receives report totals but not donor names.

## Linking the bank (automatic transactions)

Instead of uploading statements, link the bank through **SimpleFIN Bridge** (about $15/year). Access is read-only, and the banking password is never given to the app.

1. Go to simplefin.org, open **SimpleFIN Bridge** and create an account.
2. Connect the Wesley's bank there, signing in with the online-banking login.
3. In SimpleFIN Bridge, create an **app connection** and copy the **setup token**.
4. In the app, open **Settings → Bank connection**, paste the token, and click **Connect bank**.
5. Check each account's **name in reports**. Use the same name as your uploaded statements (e.g. "Checking"), so its history stays together.
6. Click **Sync now**.

**After that:**

- **Automatic syncing:** the app syncs about every 12 hours (`SIMPLEFIN_SYNC_HOURS`). New transactions are categorized, and receipts and check photos are matched, the same as uploads.
- **Ending balances** come from the bank, so reports show month-end balances.
- **No duplicates:** the first sync starts the day after your last uploaded statement for that account. You can pick a different start date. Anything already on an uploaded statement isn't imported twice.
- **If the bank asks you to sign in again** (this happens occasionally), the dashboard shows a "Bank connection needs attention" notice. Sign in again on the SimpleFIN Bridge website.
- **Disconnecting** keeps already-imported transactions. Also remove the app connection on SimpleFIN Bridge to stop access entirely.
- **Security:** the connection is stored encrypted with the app's `SECRET_KEY`. On Render that key is generated once and kept; if it ever changes, connect again with a new setup token.

## Connecting Planning Center (automatic gifts and rent)

Instead of uploading giving exports, connect Planning Center Giving. The app only reads from Planning Center.

1. Sign in to Planning Center and **switch to the Wesley Foundation's organization**. Your login may also belong to a church, such as Mosaic. You need Giving administrator access. Then go to api.planningcenteronline.com/oauth/applications.
2. Under **Personal Access Tokens**, click **New Personal Access Token**, name it "Wesley Treasurer", and include Giving.
3. In the app, open **Settings → Planning Center connection** and paste the Application ID and Secret.
4. Click **Sync now**.

**How payments come in:**

- **Schedule:** gifts and rent sync about every 6 hours (`PCO_SYNC_HOURS`).
- **One line per fund:** each gift comes in with the donor's name, fund, amount and fee. A gift split across funds becomes one line per fund.
- **ACH gifts** appear once they clear. Refunded or failed gifts are removed.
- **No duplicates:** gifts already uploaded from an export are recognized and not added twice.
- **Rent and deposits:** payments to funds named "Rent" or "Deposit" are counted as rent or security deposits. Rent paid to General is marked **resident** on Giving & Rent, so you can switch it to Rent. Those choices are kept on later syncs.
- **Wrong organization:** the connection page shows which Planning Center organization the token belongs to. If the name doesn't look like the Wesley Foundation, nothing is imported until you confirm it.
- **Security:** the token is stored encrypted with the app's `SECRET_KEY`. You can also set it with the `PCO_APP_ID` and `PCO_SECRET` environment variables.

## Emailing files in

You can email attachments to a dedicated inbox, and the app imports them the same way as uploads.

**Setup (Gmail):**

1. Sign in to the Gmail account and turn on **2-Step Verification** (Google Account → Security).
2. On the same page, create an **App password** named "Treasurer". Google shows 16 letters.
3. In `.env`, set:
   - `TREASURER_EMAIL_ADDRESS` to the Gmail address
   - `TREASURER_EMAIL_APP_PASSWORD` to the 16 letters
   - `TREASURER_EMAIL_ALLOWED_SENDERS` to the addresses you'll send from, separated by commas
4. Restart the app.

Gmail won't accept the account's regular password here, so you need the app password. Leave IMAP on in Gmail's settings (it is by default).

**What happens to each attachment:**

- **Forwarded receipt emails** (order confirmations, invoices, online payment receipts) with no attachment: the email's text is read as the receipt. This also works for "Forward as attachment". Logos and product pictures inside a forwarded email are ignored. Anything you type above the forwarded part becomes the receipt's purpose. Emails that aren't receipts are logged and skipped. A copy of the email is kept for viewing, shown with scripts and remote images blocked.
- **Photos and non-statement PDFs** become receipts. The subject and the first line of the message become the receipt's purpose, for example "Pizza for Tuesday worship".
- **OFX/QFX files and bank CSVs** are imported as bank statements. Put **statement** in the subject for a PDF statement. Add **checking** or **savings** to the subject to label the account.
- **Giving CSVs** are imported as gifts. They're recognized by their columns, or put **giving** or the platform name in the subject.

**Security:**

- Mail is accepted only from `TREASURER_EMAIL_ALLOWED_SENDERS`.
- It must also pass Gmail's DMARC/DKIM sender checks, so a forged "From" address is rejected.
- Each email is imported only once.
- The Upload page shows a log of every email checked and what was done with it.

**When the inbox is checked:**

- When you click **Check email now** on the Upload page.
- Every `TREASURER_EMAIL_POLL_MINUTES` minutes while the app is running.
- When you run `python -m treasurer.mailbox` from cron or Task Scheduler. Add `--watch 10` to keep it running.

## Monthly report email

On the **third Wednesday of each month** at 8 AM Eastern, last month's report is emailed to **revmattstout@gmail.com**. You can change the recipients, send time, or turn it off under **Settings → Monthly report email**.

**What's in the email:** a short cover note with income, expenses, net income, the ending bank balance and the month's summary, plus the **board report PDF**.

**The board report PDF** is guaranteed to fit on one 8.5×11 sheet, front and back. The app builds it, counts the pages, and if it runs long it rebuilds with slightly smaller type and a shorter summary until it fits. It contains:

- Every income and expense category: this month, prior month, fiscal year to date, and budget with better/(worse).
- Cash position for each account.
- Giving totals: online gifts, gifts by check, average gift, fees.
- Student housing rent: collected, prior month, year to date, and how many residents paid.
- Record-keeping checks: receipts on file, missing receipts, uncategorized items.

It **never lists individual donors, residents, check writers or purchases**. Those stay in the app for the treasurer.

To preview it, use **Board report (PDF)** on any report page. **Print full detail** prints the treasurer's version with names and line items.

If you haven't written a summary and Claude is on, Claude drafts one: about 150 words, in category terms, without naming anyone.

If nothing has been uploaded for a month yet, the email still goes out, marked "(no data yet)".

The email uses the Gmail account and app password from the email-import setup above. Sending is set up as soon as `TREASURER_EMAIL_ADDRESS` and `TREASURER_EMAIL_APP_PASSWORD` are set.

**When it goes out:**

- While the app is running. If the computer was off on the day, the report goes out the next time the app runs that month.
- Each report is sent automatically only once. A failed send is retried up to 3 times, and the history is shown on the Settings page.
- If the app isn't always running, schedule `python -m treasurer.mailer` to run daily (cron or Task Scheduler). It only sends when a report is due.
- To send one right away, use **Email this report** on any report page, or run `python -m treasurer.mailer --month 2026-10 --now`.

Optional settings:

- `TREASURER_APP_URL` (e.g. `http://192.168.1.20:5000`) adds a link back to the app in the email.
- `TREASURER_TIMEZONE` changes the time zone (default `America/New_York`).

## Year-end report

**Reports → Year-end report** covers one fiscal year (Settings → fiscal year start; calendar year by default).

- **The PDF**, for the annual records:
  - totals for the year;
  - bank balances at the start and end of the year;
  - every income and expense category compared with the prior year and its annual budget (while the year is in progress, also the budget for the months so far, which Better / (worse) is measured against);
  - a month-by-month table;
  - giving, student housing, cash and receipt summaries.

  Categories only, with no individual names.
- **The detail spreadsheet (CSV):**
  - every transaction of the year with its category;
  - every online gift and rent payment;
  - every deposited check with who wrote it.

The year-end page and the spreadsheet show the same budget columns.

The twelve months always add up to the year's totals, because the report uses the same calculations as the monthly reports.

### Settings page

- Organization name and fiscal-year start month (e.g. July for an academic year)
- The dollar amount above which a missing receipt is flagged
- Monthly budgets per category
- Categories and categorization rules

## Try it with sample data

`sample_data/` has a sample bank CSV (Sept–Oct 2026), a savings OFX file and a Tithe.ly-style giving export.

## Tests

```bash
python -m pytest
```
