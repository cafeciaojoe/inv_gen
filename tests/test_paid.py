"""What you type into summary.csv, PAID ON and SET ASIDE: checked, recorded in the
ledger on commit, and used."""

import csv
from datetime import date

import pytest

from bookkeeping import EXIT_COMMITTED, EXIT_DISCARDED, EXIT_REFUSED
from test_commit import commit_run, ledger, summary_table

NEXT_MONTH = date(2027, 2, 2)  # the fixtures' invoices were issued on 11 January 2027


def committed(folder):
    """Commit the fixtures. Commit empties the timesheet, as next month would find it."""
    assert commit_run(folder) == EXIT_COMMITTED


def type_in(folder, marks, column="PAID ON", *, extra_rows=(), encoding="utf-8"):
    """Type into a summary.csv column, keyed by invoice number or by row label.

    `extra_rows` are dicts of column name to value, added at the end.
    """
    path = folder.fy / "summary.csv"
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    header = [h.casefold() for h in rows[0]]
    col = header.index(column.casefold())
    for row in rows[1:]:
        key = (row[2] if row[2] not in ("", "-") else row[1]) if len(row) > 2 else None
        if key in marks:
            row[col] = marks[key]
    for extra in extra_rows:
        row = [""] * len(header)
        for name, value in extra.items():
            row[header.index(name.casefold())] = value
        rows.append(row)
    with open(path, "w", newline="", encoding=encoding) as f:
        csv.writer(f).writerows(rows)  # \r\n line ends, as some editors save


def by_invoice(folder):
    return {r["invoice no."]: r for r in summary_table(folder) if r["invoice no."] != "-"}


def marks_in_ledger(folder):
    return [(r["row_type"], r["invoice_no"], r["date"] or r["description"])
            for r in ledger(folder) if r["row_type"] in ("payment", "set_aside")]


# ---- Typed in, recorded in the ledger -----------------------------------------


def test_typed_values_become_ledger_rows_on_commit(folder):
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-20", "INV-0004": "2027-01-25"},
            encoding="utf-8-sig")  # with the byte-order mark some editors add
    type_in(folder, {"INV-0004": "super not paid yet"}, "SET ASIDE")
    assert commit_run(folder, today=NEXT_MONTH) == EXIT_COMMITTED
    assert marks_in_ledger(folder) == [("payment", "INV-0001", "2027-01-20"),
                                       ("payment", "INV-0004", "2027-01-25"),
                                       ("set_aside", "INV-0004", "super not paid yet")]
    rows = by_invoice(folder)
    assert (rows["INV-0001"]["PAID ON"], rows["INV-0004"]["SET ASIDE"]) == (
        "2027-01-20", "super not paid yet")
    assert rows["INV-0002"]["PAID ON"] == ""


def test_the_typed_columns_are_in_capitals_by_what_they_belong_to(folder):
    committed(folder)
    header = next(csv.reader(open(folder.fy / "summary.csv")))
    assert header[header.index("invoice total") + 1] == "PAID ON"
    assert header[header.index("salary") + 1] == "SET ASIDE"


def test_the_preview_lists_what_will_be_recorded(folder, capsys):
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-20"})
    commit_run(folder, today=NEXT_MONTH)
    type_in(folder, {"INV-0001": "2027-01-21", "INV-0002": "2027-01-22"})
    type_in(folder, {"INV-0002": "done"}, "SET ASIDE")
    capsys.readouterr()
    commit_run(folder, answer="", today=NEXT_MONTH)
    assert ("\nTyped into summary.csv, recorded in the ledger on commit\n"
            "  INV-0001  PAID ON    2027-01-21  (was 2027-01-20)\n"
            "  INV-0002  PAID ON    2027-01-22\n"
            '  INV-0002  SET ASIDE  "done"\n') in capsys.readouterr().out


def test_a_blank_cell_never_takes_anything_away(folder, capsys):
    # As when an editor saves an old copy of the summary over the new one.
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-20"})
    type_in(folder, {"INV-0001": "done"}, "SET ASIDE")
    commit_run(folder, today=NEXT_MONTH)
    type_in(folder, {"INV-0001": ""})
    type_in(folder, {"INV-0001": ""}, "SET ASIDE")
    capsys.readouterr()
    assert commit_run(folder, today=NEXT_MONTH) == EXIT_COMMITTED
    assert "Typed into summary.csv" not in capsys.readouterr().out
    row = by_invoice(folder)["INV-0001"]
    assert (row["PAID ON"], row["SET ASIDE"]) == ("2027-01-20", "done")


def test_not_paid_takes_a_paid_date_back(folder):
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-20"})
    commit_run(folder, today=NEXT_MONTH)
    type_in(folder, {"INV-0001": "Not paid"})
    assert commit_run(folder, today=NEXT_MONTH) == EXIT_COMMITTED
    assert marks_in_ledger(folder) == [("payment", "INV-0001", "2027-01-20"),
                                       ("payment", "INV-0001", "")]
    assert by_invoice(folder)["INV-0001"]["PAID ON"] == ""


def test_deleting_the_summary_loses_nothing(folder):
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-20"})
    type_in(folder, {"INV-0001": "done"}, "SET ASIDE")
    commit_run(folder, today=NEXT_MONTH)
    (folder.fy / "summary.csv").unlink()
    assert commit_run(folder, today=NEXT_MONTH) == EXIT_COMMITTED
    row = by_invoice(folder)["INV-0001"]
    assert (row["PAID ON"], row["SET ASIDE"]) == ("2027-01-20", "done")


def test_dates_and_notes_in_an_older_summary_move_into_the_ledger(folder):
    # A summary from before this version, with lower-case headers in the
    # middle, and nothing about payments in the ledger yet.
    committed(folder)
    (folder.fy / "summary.csv").write_text(
        "month,client,invoice,invoiced,paid on,hours,set aside,salary\n"
        "2026-09,Bluegum Theatre Company,INV-0001,2027-01,2027-01-20,3.25,done,234.00\n")
    assert commit_run(folder, today=NEXT_MONTH) == EXIT_COMMITTED
    assert marks_in_ledger(folder) == [("payment", "INV-0001", "2027-01-20"),
                                       ("set_aside", "INV-0001", "done")]


def test_the_dashes_on_total_rows_read_as_nothing(folder):
    committed(folder)
    inputs, errors = folder.check(NEXT_MONTH)
    assert errors == [] and inputs.changes == ()
    type_in(folder, {"INV-0001": "-"})  # a dash typed on an invoice row too
    inputs, errors = folder.check(NEXT_MONTH)
    assert errors == [] and inputs.changes == ()


def test_a_summary_from_before_the_columns_reads_as_nothing_typed(folder):
    (folder.fy / "summary.csv").write_text("month,client,invoice\n")
    inputs, errors = folder.check()
    assert errors == [] and inputs.paid == {} and inputs.set_aside == {}


# ---- Checks -----------------------------------------------------------------------


@pytest.mark.parametrize("typed, error", [
    ("20/01/2027", 'summary.csv — line 2: paid on "20/01/2027" for INV-0001 isn\'t a date '
                   'like 2026-11-12, or "not paid"'),
    ("2027-01-05", "summary.csv — INV-0001 is paid on 2027-01-05, before it was issued on "
                   "2027-01-11"),
    ("2027-03-01", "summary.csv — INV-0001 is paid on 2027-03-01, after this run's invoice "
                   "date (2027-02-02)"),
])
def test_a_paid_on_date_that_cant_be_right_is_refused(folder, typed, error):
    committed(folder)
    type_in(folder, {"INV-0001": typed})
    _, errors = folder.check(NEXT_MONTH)
    assert errors == [error]


def test_a_paid_on_date_on_a_total_row_is_refused(folder):
    committed(folder)
    type_in(folder, {"Total": "2027-01-20"})
    _, errors = folder.check(NEXT_MONTH)
    assert errors[0] == ('summary.csv — line 4: paid on "2027-01-20" is in a row with no '
                         "invoice number. Put it on the invoice's own row.")


def test_a_paid_on_date_for_an_unknown_invoice_is_refused(folder):
    committed(folder)
    type_in(folder, {}, extra_rows=[{"invoice no.": "INV-0099", "PAID ON": "2027-01-20"}])
    _, errors = folder.check(NEXT_MONTH)
    assert errors == ["summary.csv — paid on 2027-01-20 for INV-0099, which isn't in "
                      "invoices_ledger.csv. Check the invoice number."]


def test_an_invoice_paid_twice_is_refused(folder):
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-20"},
            extra_rows=[{"invoice no.": "INV-0001", "PAID ON": "2027-01-21"}])
    _, errors = folder.check(NEXT_MONTH)
    assert len(errors) == 1 and "INV-0001 has a paid on date twice" in errors[0]


def test_a_summary_edited_while_the_drafts_are_open_is_kept(folder, capsys):
    committed(folder)
    mark = lambda: type_in(folder, {"INV-0001": "2027-01-20"})  # noqa: E731
    assert commit_run(folder, today=NEXT_MONTH, during_prompt=mark) == EXIT_REFUSED
    assert "summary.csv — changed while the drafts were open" in capsys.readouterr().err
    assert by_invoice(folder)["INV-0001"]["PAID ON"] == "2027-01-20"


# ---- The figures --------------------------------------------------------------------


def test_gst_is_shown_and_owed_includes_it(folder):
    folder.register()
    commit_run(folder)
    rows = by_invoice(folder)
    assert rows["INV-0001"]["GST"] == "39.00"
    assert rows["INV-0004"]["GST"] == ""  # Fjordlight is abroad: GST-free
    # Tax and super come from the amount before GST.
    # The invoice total includes GST, as on the invoice and the bank statement.
    assert rows["INV-0001"]["invoice total"] == "429.00"
    assert (rows["INV-0001"]["tax"], rows["INV-0001"]["super"]) == ("117.00", "39.00")
    # Salary leaves out the GST as well as tax and super:
    # of the 429.00 paid, 39.00 is GST, so 429.00 - 39.00 - 117.00 - 39.00.
    assert rows["INV-0001"]["salary"] == "234.00"
    # The month's Total row adds up the same columns.
    september = next(r for r in summary_table(folder)
                     if r["month"] == "2026-09" and r["client"] == "Total")
    assert (september["invoice total"], september["GST"], september["tax"],
            september["super"]) == ("1212.75", "110.25", "330.75", "110.25")


@pytest.mark.parametrize("line", ["tax_set_aside = 1.2", "tax_set_aside = -0.1"])
def test_a_set_aside_share_outside_0_to_1_is_refused(folder, line):
    folder.edit("config.txt", "tax_set_aside = 0.30", line)
    _, errors = folder.load()
    assert errors == ["config.txt — tax_set_aside under [tax] must be a share like 0.3, "
                      "from 0 up to 1"]


# ---- Reminders in the preview ---------------------------------------------------------


def test_overdue_invoices_are_listed_until_marked_paid(folder, capsys):
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-20"})
    capsys.readouterr()
    assert commit_run(folder, answer="", today=date(2027, 3, 1)) == EXIT_DISCARDED
    out = capsys.readouterr().out
    overdue = out.split("Overdue, with no paid on date in summary.csv\n")[1].split("\n\n")[0]
    assert [line.split()[0] for line in overdue.splitlines()] == [
        f"INV-000{n}" for n in range(2, 8)]
    # Owed in the client's own currency, GST included (none here: it's abroad).
    assert ("  INV-0004  Fjordlight AB            due 10 February 2027   SEK     9,448.29"
            in overdue.splitlines())


def test_nothing_is_overdue_within_its_terms(folder, capsys):
    committed(folder)
    capsys.readouterr()
    commit_run(folder, answer="", today=date(2027, 2, 10))
    assert "Overdue" not in capsys.readouterr().out


def test_paid_invoices_not_marked_done_are_listed(folder, capsys):
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-15", "INV-0002": "2027-01-20",
                     "INV-0003": "2027-01-25"})
    type_in(folder, {"INV-0001": "Done 16 Jan", "INV-0002": "super not paid yet"},
            "SET ASIDE")
    capsys.readouterr()
    commit_run(folder, answer="", today=NEXT_MONTH)
    out = capsys.readouterr().out
    # Done in any capitals drops off; unpaid invoices aren't listed at all.
    assert ("\nPaid, still to set aside\n"
            '  INV-0002  paid 20 January 2027    "super not paid yet"\n'
            "  INV-0003  paid 25 January 2027\n\n") in out


def test_nothing_to_set_aside_says_nothing(folder, capsys):
    committed(folder)
    type_in(folder, {"INV-0001": "2027-01-15"})
    type_in(folder, {"INV-0001": "done"}, "SET ASIDE")
    capsys.readouterr()
    commit_run(folder, answer="", today=NEXT_MONTH)
    assert "still to set aside" not in capsys.readouterr().out


def test_a_set_aside_note_on_a_total_row_is_refused(folder):
    committed(folder)
    type_in(folder, {"Total": "done"}, "SET ASIDE")
    _, errors = folder.check(NEXT_MONTH)
    assert errors[0] == ('summary.csv — line 4: set aside "done" is in a row with no '
                         "invoice number. Put it on the invoice's own row.")


def test_a_set_aside_note_for_an_unknown_invoice_is_refused(folder):
    committed(folder)
    type_in(folder, {}, extra_rows=[{"invoice no.": "INV-0099", "SET ASIDE": "done"}])
    _, errors = folder.check(NEXT_MONTH)
    assert errors == ["summary.csv — a set aside note for INV-0099, which isn't in "
                      "invoices_ledger.csv. Check the invoice number."]
