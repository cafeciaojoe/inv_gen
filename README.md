# Bookkeeping

Two jobs, one script, run on your Mac from the folder for the financial year:

- **Once a month, invoices.** A timesheet pasted from Notion becomes one PDF invoice
  per client, recorded in a permanent ledger, with a summary of what's earned, paid
  and still to set aside.
- **Once a quarter, the BAS.** An expenses table pasted from Notion is recorded in a
  second ledger, and the three figures for a simpler BAS (G1, 1A, 1B) are worked out,
  with a PDF report of what's behind them.

Nothing is kept until you've read the drafts and typed `commit`. If anything in your
data looks wrong, it refuses and says exactly which row to fix in Notion.

## Quickstart

Once it's set up (see the sections after this one):

**Invoices, any day after a month ends**
1. In Notion, copy the month's unbilled timesheet rows and paste them over everything
   in `_Bookkeeping/timesheet.txt`.
2. Close `summary.csv` if it's open, then double-click `Make invoices.command`.
3. Read the drafts that open in Finder and the list in Terminal.
4. Type `commit`. Send the PDFs from `Invoices/`, and mark the rows billed in Notion.

**When a client pays**
1. Open `summary.csv` in a CSV editor and type the date in that invoice's `PAID ON`
   cell, as `2026-11-12`. Once its GST, tax and super are moved, write `done` in
   `SET ASIDE`. Save and close.
2. It's recorded at your next invoices commit. To record it now, run Make invoices
   with no rows in the timesheet and type `commit`.

**The BAS, once a quarter has ended**
1. Save the quarter's receipts in `Expenses/` and paste your expenses from Notion into
   `_Bookkeeping/expenses.txt`.
2. Double-click `Do BAS.command`, read the figures and the draft report, and type
   `commit`.
3. Type G1, 1A and 1B from the report in `BAS/` into the ATO's online form.

If a run refuses, it says what to fix. Fix it in Notion, paste again, and press `r`
to run again.

## Setting up a Mac (once)

1. Install [Homebrew](https://brew.sh) if it isn't there yet.
2. In Terminal:

   ```
   brew install uv pango
   ```

   `uv` runs the script and fetches what it needs the first time. `pango` is what
   draws the text in the PDFs.

That's all. There's no Python to install and no setup to activate.

## The folder for a financial year

Everything for one financial year lives in one folder, named for the year like
`FY26-27`. The code sits in a `_Bookkeeping` folder inside it, and finds everything
else from there: there are no paths to set.

```
FY26-27/
  _Bookkeeping/              the code, your settings and the pasted Notion tables
    bookkeeping.py
    Make invoices.command    double-click once a month
    Do BAS.command           double-click once a quarter
    template/
    config.txt
    clients.txt, rates.txt, timesheet.txt, expenses.txt
    timesheet_not_sent.txt   written when rows weren't sent
    rate cards/
  Invoices/2026-11/INV-0007.pdf
  Expenses/                  your receipts, one file each, no subfolders
  BAS/2026 Oct–Dec.pdf       one report per quarter
  invoices_ledger.csv        the record of what was invoiced and paid
  expenses_ledger.csv        the record of what was spent, and each BAS report
  summary.csv                your overview, rebuilt on every invoices commit
```

## Installing the script

Clone this repository anywhere. Make the year's folder and a `_Bookkeeping` folder
inside it, and copy these in:

- `bookkeeping.py`
- `Make invoices.command` and `Do BAS.command`
- `template/` (the invoice, rate card and BAS report templates)

To update later, copy them in again and replace the old ones. Your data isn't
touched. Copy them; don't make aliases or symlinks, or the script will go looking
for your data in the wrong place.

### The first time

`_Bookkeeping` also needs:

| File | What to put in it |
| --- | --- |
| `config.txt` | Your details, bank accounts and settings. Start from `tests/fixtures/config.txt` in this repo and replace every value; the comments explain each one. |
| `clients.txt` | Your Clients table, pasted from Notion |
| `rates.txt` | Your rate card, pasted from Notion |
| `timesheet.txt` | The month's unbilled rows, pasted from Notion |
| `expenses.txt` | Your expenses, pasted from Notion (see [The expenses table](#the-expenses-table)) |

The ledgers are created by the first commit. If you have invoices from before the
script, enter them as opening rows first (see [The ledgers](#the-ledgers)) so the
numbering carries on from them.

## Every month: invoices

1. **Paste the timesheet.** In Notion, select the rows you haven't billed yet, copy,
   and paste over everything in `timesheet.txt`. If clients or rates changed,
   paste those tables too.
   Invoice any day after the month ends. Rows from the current month are held back
   (they're listed as "Not invoiced yet"), and Notion's recent dates like
   "Last Thursday" are read as of the day you pasted, so there's no need to wait
   for Notion to turn them into full dates.
2. **If you're billing in SEK**, set `rate` and `as_at` under `[currency.SEK]` in
   `config.txt` to today's rate. The run refuses if `as_at` isn't the invoice date.
3. **Close `summary.csv`** if it's open, so what you typed in it is saved.
4. **Double-click `Make invoices.command`.** A Terminal window opens and checks
   everything.
5. **Read what it shows you.** Finder opens a folder with the draft invoices and
   the new `summary.csv`. Terminal shows each invoice's total, what you typed into
   the summary since last time, sent invoices that are overdue, paid invoices you
   haven't finished setting money aside from, any booked weeks that ran long or
   short, fixed-price hours that charged nothing (check no balance was forgotten),
   and what you've invoiced this financial year.
6. **Type `commit`** to keep them, or anything else to throw them away. Closing the
   window also throws them away. Either way, the draft folder is deleted. Commit
   empties `timesheet.txt` down to its header, since its rows are in the ledger now.
   Then press `r` to run again, or Enter to exit the script. After Enter, the window
   closes with one click, without Terminal asking to terminate anything.
7. **Send the invoices** from `Invoices/YYYY-MM/`.
8. **Mark the rows as billed in Notion**, so they aren't pasted again next month.
   If the Terminal said some rows were **not sent**, paste `timesheet_not_sent.txt`
   back into Notion so they go out with a later invoice.

When a client pays, type the date into that invoice's `PAID ON` cell in
`summary.csv`, and once you've moved its GST, tax and super, write `done` in its
`SET ASIDE` cell (see [summary.csv](#summarycsv)). They're recorded the next time
you commit; to record them sooner, run Make invoices with an empty timesheet.

### The timesheet

Your Notion timesheet needs these columns. Extra words after a column's name are
fine, like the reminder in `Billing type (Week rate / Fixed Price)`:

| Date | Hours | Task | Project | Billing type | Week rate tag / Fixed price tag | Amount |
| --- | --- | --- | --- | --- | --- | --- |

| Billing type | Tag | Amount |
| --- | --- | --- |
| *(empty)*: hourly | empty | empty |
| `week rate` | names the booked week, the same on every row of it, e.g. `Lantern build week — agreed 14 Oct` | empty for the rate card's week price, or a custom price for that week |
| `fixed price` | names the agreement, e.g. `Tool wall build` | on the row that charges, e.g. `1500`; empty on rows that only log hours |

Booked weeks: give each week its own tag, even within a longer block
(`Pole build — week 1 of 3 (agreed 20 Oct)`), date the rows when the work happens,
and paste a week once it's finished, since a week is billed once. A week that runs
across a month end is charged on the invoice for the month it ends in.

The tags print on page 1 of the invoice, so a fixed-price tag can name the payment:
`Lantern design (50% payment)`, then `Lantern design (100% payment)` for the next
one. A fixed-price row with no hours of its own, such as a payment or hardware
charged at cost, can leave Hours empty. Every other row needs a number in Hours.

Fixed-price rows without an amount, logged between payments, go on page 2 of the
client's invoice in the same run, even if they're from earlier months. If a client
has no invoice at all this run, those rows aren't sent: they're written to
`timesheet_not_sent.txt` to paste back into Notion, ready for next time.

### When it refuses

It prints every problem at once and writes nothing. Each problem names the file,
shows the row exactly as pasted, and says what would have been accepted:

```
clients.txt — unknown Tier value "gold"
  | Fjordlight AB | Kim Exempel | … | gold | SEK | Aurora Lamp |
  allowed: base, discounted, subsidised

Fix it in Notion and paste the table again. Nothing was written.
```

Fix it in Notion, paste the table again, and press `r` in the same window to run
it again. Don't edit the pasted `.txt` files by hand: Notion is the source, and the
next paste would undo the fix.

The usual ones:

| Message | What to do |
| --- | --- |
| no column starts with "Amount" | Add an Amount column to your Notion timesheet (see [The timesheet](#the-timesheet)). |
| … row has no tag | Every week rate and fixed price row needs a tag; it prints on the invoice. |
| Date "Tomorrow" is a future date | Work can't be dated in the future. Fix the date in Notion. |
| Hours "-" is not a number | Hours must be a number, like `3` or `0`. Only a fixed-price row can leave it empty. |
| unknown Project value | The project isn't in Active Projects in your Clients table. Add it, or fix the spelling. |
| this line may already be billed | You pasted a row that's already in the ledger. Leave it out. If it really is new work, make its Task text different. |
| week rate tag … was already billed | That week was invoiced before. If these are new days of an unfinished week, a week can only be billed once: paste a booked week once it's finished. |
| as_at under [currency.SEK] is … | Update the SEK rate and its date for today. |
| dated after the invoice date | A date typo, or an `invoice_date` in `config.txt` left over from last time. |
| … already exists, but invoices_ledger.csv has no record of it | An earlier commit stopped partway, or the file was put there by hand. If it was never sent, delete it and run again. |
| paid on … isn't a date like 2026-11-12 | Retype it in `summary.csv` as year-month-day. Some editors reformat dates; turn that off, or type it as text. |
| summary.csv — changed while the drafts were open | You saved `summary.csv` during the run. Nothing was written. Run again: your change is kept. |

### Dating invoices on another day

Invoices are dated the day you run the script. To use another date, for example
because the exchange-rate source has no rate for today, uncomment this line in
`config.txt`:

```toml
# invoice_date = 2026-11-30
```

Comment it out again afterwards. If you forget, next month's run refuses, because
its work is dated after that date.

## summary.csv

`summary.csv` is your overview, all in AUD, rebuilt from `invoices_ledger.csv` on
every invoices commit. Each invoice is a row, grouped by the month it covers. It
starts with the `invoice no.` and its `date` (the full date on the invoice), then
the money:

- its `invoice total`, GST included: the figure on the invoice, and what you'll
  see arrive on your bank statement (for an AUD invoice);
- `PAID ON`, beside it, which you type in (see below);
- its `GST`, all of which goes to the ATO with your BAS;
- `tax` and `super`: what to move out of it once paid, worked out from the amount
  before GST at the shares set by `tax_set_aside` and `super_rate` under `[tax]`
  in `config.txt`;
- `salary`: what's left for your spending account once it's paid: the amount
  before GST, less tax and super. The GST goes to the ATO, so it's left out;
- `SET ASIDE`, which you type in too.

Then the work: its `hours`, and its amount before GST split into hourly, daily, week
rate and fixed price. What you type is matched to its invoice by `invoice no.`. A
month's Total row has a dash where it has no single value; a dash is read as empty,
so you can type one anywhere you like.

The two columns you type in are in capitals:

- `PAID ON`, the day the client paid, as `2026-11-12`;
- `SET ASIDE`, a note about moving its GST, tax and super: anything you like, such
  as `super not paid yet`, and `done` once it's all moved.

Because each invoice has its own figures, a late payment can be handled on its own
when it arrives. Each month ends with a Total row adding up the same columns, then a
blank line. At the bottom are two more rows:

- `FY26-27`, the financial year to date, in the same columns;
- `Last 12 months`, your invoices of the 12 months up to the run, by invoice date,
  before GST: the GST turnover registration is measured on, under `invoice total`.
  It reaches back into last year's ledger when last year's folder is beside this
  one; otherwise it can only count this year's.

The summary is for reading: the totals share columns with the invoices, so adding up
a whole column in an editor counts them twice.

**Typing in it.** Open `summary.csv` in an editor that saves CSV as it is, such as
Modern CSV, rather than Numbers: Numbers saves a separate `.numbers` file and leaves
the CSV unchanged. Type in `PAID ON` and `SET ASIDE`, save, and close it before
running the script.

**What you type goes into the ledger.** On each invoices run, anything in those two
columns that differs from the ledger is listed in the preview, old value to new,
and recorded in `invoices_ledger.csv` on commit. Nothing else typed in the summary
is kept, and the summary itself can always be rebuilt: deleting it loses nothing.

- **A blank cell never takes anything away.** If an editor saves an old copy of the
  summary over the new one, the dates and notes already recorded stay.
- **To take back a paid date** entered by mistake, type `not paid`.
- **A date that can't be right stops the run**: one not written like `2026-11-12`,
  before the invoice was issued, after today, on a row with no invoice number, or for
  an invoice the ledger doesn't have.

**Reminders.** Every invoices run lists sent invoices past their payment terms with
no paid date, and paid invoices whose `SET ASIDE` note doesn't start with `done`
(in any capitals, followed by anything, such as `Done 13 Nov`), with the note. A
late payment or a job you parked keeps coming back until it's finished.

## Every quarter: the BAS

1. **Save the quarter's receipts in `Expenses/`**, one file per expense (a PDF, or a
   photo or screenshot), named so you can find them.
2. **Paste your expenses** from Notion into `expenses.txt`. You can do this any time,
   monthly even: expenses are recorded whenever you commit, and wait for their
   quarter.
3. **Record any payments first.** If you've typed `PAID ON` dates into `summary.csv`
   since your last invoices commit, run Make invoices and commit, so the BAS counts
   them. The BAS run stops and says so if you haven't.
4. **Double-click `Do BAS.command`** once the quarter has ended. It reports the most
   recent quarter of the financial year that has ended and has no report yet.
5. **Read what it shows you**: the expenses to record (with the AUD figure for any
   paid in another currency), receipts in `Expenses/` that no expense names, the
   three figures, and anything late (see below). Finder opens the draft report.
6. **Type `commit`.** The expenses go into `expenses_ledger.csv`, the report is saved
   in `BAS/`, and `expenses.txt` is emptied down to its header. Then clear the rows in
   Notion.
7. **Type the three figures into the ATO's online BAS form** yourself. Nothing is
   uploaded.

To redo a report before you lodge, delete its PDF from `BAS/` and run again.

### The expenses table

Your Notion expenses table needs these columns:

| Date paid | Supplier | What | Total | Currency | GST | Business % | Receipt | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |

- **Total**: what you paid, in **Currency**. Leave Currency empty for AUD; for an AUD
  card payment, use the figure on your statement.
- **Currency**: empty for AUD, or a three-letter code like `SEK` or `USD`. The script
  fetches that day's rate from [Frankfurter](https://frankfurter.dev), the European
  Central Bank's reference rates and the same source as for your invoices, so the
  computer needs to be online. The rate and its date are recorded with the expense.
- **GST**: as shown on the receipt, `0` if none. GST you can't claim, such as an
  overseas supplier charging GST without a tax invoice, goes in as `0` with a note.
- **Business %**: `0` to `100`, like `100` or `50%`.
- **Receipt**: the receipt's file name in `Expenses/`, without its extension. It can
  be empty only when GST is 0. A receipt over $82.50 should be a proper tax invoice,
  showing the supplier's ABN, for its GST to be claimed.
- No category: your accountant categorises.

It refuses, naming the row, a receipt name that matches no file or more than one
(`x.pdf` and `x.jpg`), GST over an eleventh of the total, a date before the financial
year (record it in last year's folder) or after today, and an expense already
recorded or pasted twice.

### The three figures

Simpler BAS, cash basis. Only sales and purchases on or after your GST date of
effect (`gst_registered_from` in `config.txt`) count; in the quarter it took effect,
the period starts that day.

- **G1, total sales**: every invoice paid in the quarter, GST included. GST-free
  exports count too, in AUD as recorded when they were invoiced.
- **1A, GST on sales**: the GST on those invoices.
- **1B, GST on purchases**: each expense's GST in AUD times its business share.

The report shows each figure with cents, and as whole dollars with the cents dropped,
which is what the form takes. Check that rounding with your accountant.

**Late items.** Anything dated in a quarter that already has a report but wasn't
counted in it is listed under "Dated in a quarter already reported": an expense
entered after that report was made, or an invoice whose paid date falls in that
quarter. It isn't added to any figure; ask your accountant where it goes.

## The ledgers

`invoices_ledger.csv` and `expenses_ledger.csv` are your records: what you
invoiced, when you were paid, your set aside notes, what you spent, and each BAS
report. Everything else can be rebuilt from them. Keep them backed up; the ATO wants
five years.

**They're protected.** After each commit the script makes the ledger read-only and
keeps a hidden copy of it beside it. Every run first checks each ledger against its
copy. If one was changed outside the script, it shows the rows added or removed and
asks you to type `accept`. Anything else stops with nothing written. To edit a
ledger on purpose, give yourself write permission (Finder: Get Info, Sharing &
Permissions), make the change, then type `accept` on the next run.

**Opening rows.** Invoices made before the script go into `invoices_ledger.csv` as
one `charge` row per invoice line, added under the header row. Use your usual
numbering (`INV-0003`) so new invoices carry on after the highest. For example:

```
charge,INV-0003,2026-08-31,Bluegum Theatre Company,,,,,,PO BT-0001,Concept work August,hour,6,120.00,720.00,AUD,1,2026-08-31,,720.00,base,unregistered,,2026-08
```

The columns, in order, are in the header row. Leave the ones that don't apply empty,
but keep the commas. If a row is malformed, the script refuses and names the line.

**Numbering.** To change the numbering, say to one per financial year, set
`number_prefix` and `number_padding` in `config.txt`. New numbers carry on from the
highest with the new prefix, starting at 1. Numbers already in the ledger have to
match `number_prefix`, so that a typo can't slip past the numbering. If invoices with
an old numbering went out earlier in the same ledger, name the old prefix as well:

```toml
earlier_prefixes = ["INV-"]
```

## A new financial year

1. **In the old year's folder**, record the last payments: run Make invoices (with
   an empty timesheet if there's nothing to invoice) so every paid date up to 30 June
   is in its ledger.
2. **Make the new year's folder**, named like `FY27-28`, beside the old one, and its
   `_Bookkeeping` folder (see [Installing the script](#installing-the-script)). Copy
   `config.txt`, `clients.txt` and `rates.txt` across from last year's. In
   `config.txt`, set the new `number_prefix` and delete `earlier_prefixes`.
3. **The new year's first invoices run carries unpaid invoices forward.** It finds
   last year's folder by name (both years one lower) and copies every invoice there
   with no paid date into the new ledger, with its set aside note. The preview lists
   them. You then record their payments in the new year as usual. They keep their
   numbers, which don't count toward the new numbering, and they're left out of the
   new year's totals.
4. **Run the old year's last BAS (Apr–Jun) in the old year's folder**, after pasting
   its last expenses there.

June's work, invoiced in July, belongs to the new year.

## Moving from the earlier layout

If you used the script before it became `bookkeeping.py`:

1. Make the `_Bookkeeping` folder inside your financial year's folder and copy the
   code in (see [Installing the script](#installing-the-script)). Move `config.txt`,
   `clients.txt`, `rates.txt` and `timesheet.txt` into it from your old folder.
2. Rename `ledger.csv` to `invoices_ledger.csv` and move it into the year's folder.
   Move `summary.csv` there too, and the month folders into `Invoices/`.
3. In `config.txt`: delete the `[paths]` section, delete `turnover_threshold` and
   `turnover_warn_at`, and under `gst_registered = true` add `gst_registered_from = `
   and the date your registration took effect (ABN Lookup shows it). The run says
   which of these is still there.

The first invoices commit records the `paid on` dates and `set aside` notes from
your old summary in the ledger.

## What the client sees

Page 1 is the cost breakdown: one line per project and kind of charge, such as
`Week rate: <tag>`, `Daily`, `Hourly` or `Fixed price: <tag>`. Page 2,
"Work completed", lists every row with its date, project and task.

By default it shows the hours of hourly and week-rate rows, and hides them on
fixed-price rows, which say "fixed price" instead. To change that, add these two
lines to `config.txt` **under the existing `[invoicing]` heading**, next to
`payment_terms_days`. Not at the end of the file: a setting belongs to the
`[section]` above it, so at the end it would land in the last payment block. The
script refuses it there and says where it belongs.

```toml
[invoicing]
show_fixed_price_hours = false   # true, e.g. for a block of prepaid hours
show_week_rate_hours = true      # false, e.g. for a week sold as a deliverable
```

The Terminal summary reminds you how they're set whenever an invoice has those
kinds of row. The total hours on page 2 only ever counts the hours it shows.

## Rate cards

Every invoices run also draws three rate cards from `rates.txt`, in the same style
as the invoices and dated that day. They're in the Finder preview with the drafts,
and committing saves them to `rate cards/`, replacing the last ones. Send the one for
the client's tier:

| File | Shows |
| --- | --- |
| `Rate card_I.pdf` | Base |
| `Rate card_II.pdf` | Base and Discounted |
| `Rate card_III.pdf` | Base, Discounted and Subsidised |

They're numbered rather than named for the tier, so the file a client gets doesn't
say which tier they're on.

To get a fresh card without invoicing, empty `timesheet.txt` down to its header row
and run: the preview opens with just the rate cards.

## GST

Two lines under `[tax]` in `config.txt`:

```toml
gst_registered = true             # the switch: false leaves GST off new invoices
gst_registered_from = 2026-08-03  # the date it took effect, for the BAS
```

With the switch on, invoices dated from that date say "Tax Invoice" and add GST:
10% for Australian clients, and "GST-free export" for clients abroad. Check that your
ABN is filled in. The date is on the ATO's confirmation, or in ABN Lookup. The BAS
leaves out anything before it. Drafts always say "Draft Invoice".

Turn the switch off if you cancel your registration: new invoices then carry no GST
and say "Invoice", and the BAS mode records expenses but makes no reports. Invoices
already issued keep the GST they were issued with. Registration is required once your
GST turnover reaches $75,000 over 12 months; the last row of `summary.csv` shows your
last 12 months. There's no warning: whether to register is up to you and your
accountant. The final BAS when you cancel is one to do with your accountant.

## Troubleshooting

- **A launcher won't open**, or says it can't be run: in Terminal, run
  `chmod +x "Make invoices.command" "Do BAS.command"` in your `_Bookkeeping` folder.
  Sync services can remove that permission. If macOS says it's from an unidentified
  developer, right-click it and choose Open once.
- **"WeasyPrint could not load pango"**: run `brew install pango`.
- **"uv is not installed"**: run `brew install uv pango`.
- **"… is under [payment.SEK], but it belongs under [invoicing]"**: a setting was
  added at the end of `config.txt`. Move it up under the section named.
- **"… was changed outside the script since its last commit"**: see
  [The ledgers](#the-ledgers). Type `accept` only if you made the change.
- **"ledger.csv — found in …"**: see [Moving from the earlier layout](#moving-from-the-earlier-layout).
- **"no SEK rate … from Frankfurter"**: the computer is offline, or the currency
  code is wrong.

## For developers

The design brief explains every rule and why it exists (it's kept outside the
repository). The tests use invented data in `tests/fixtures/`, and fake the exchange
rates, so they don't go online:

```
uv run --with-requirements bookkeeping.py --with pytest pytest -q
```

Library versions are pinned by date with `exclude-newer` at the top of
`bookkeeping.py`, so every Mac installs the same ones. To upgrade, move the date
forward, run the tests, and check a draft.

Work is planned in `.loom/` using [loom](https://github.com/zealtv/loom).
