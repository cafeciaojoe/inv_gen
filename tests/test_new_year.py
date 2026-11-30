"""A new financial year: last year's unpaid invoices are carried into the new ledger."""

import csv
from datetime import date

from bookkeeping import LEDGER_COLUMNS, EXIT_COMMITTED, csv_text, previous_year_dir
from test_commit import commit_run, ledger, summary_table
from test_paid import type_in

LAST_YEAR = [
    # Paid in June: stays behind.
    "charge,OLD-07,2026-06-05,Tidewater Labs,,,,,,,Tide Clock — Hourly,hour,2,95.00,190.00,"
    "AUD,1,2026-06-05,,190.00,base,unregistered,,2026-05",
    "payment,OLD-07,,Tidewater Labs,2026-06-20,,,,,,,,,,,,,,,,,,,",
    # Unpaid at the end of June, with a note: carried.
    "charge,OLD-08,2026-06-05,Bluegum Theatre Company,,,,,,,Stage Lantern — Daily,day,1,800.00,"
    "800.00,AUD,1,2026-06-05,,800.00,base,unregistered,,2026-05",
    "charge,OLD-08,2026-06-05,Bluegum Theatre Company,,,,,,,Stage Lantern — Hourly,hour,1,"
    "120.00,120.00,AUD,1,2026-06-05,,120.00,base,unregistered,,2026-05",
    "set_aside,OLD-08,,Bluegum Theatre Company,,,,,,,chased 30 June,,,,,,,,,,,,,",
]


def last_year(folder, rows=LAST_YEAR):
    """Last year's folder beside this one, and no ledger yet in this one."""
    old = folder.fy.with_name("FY25-26")
    old.mkdir()
    (old / "invoices_ledger.csv").write_text(csv_text([LEDGER_COLUMNS]) + "\n".join(rows) + "\n")
    (folder.fy / "invoices_ledger.csv").unlink()


def test_the_previous_year_is_the_folder_with_both_years_one_lower(tmp_path):
    assert previous_year_dir(tmp_path / "FY27-28") == tmp_path / "FY26-27"
    assert previous_year_dir(tmp_path / "FY 99-00 copy") == tmp_path / "FY 98-99 copy"
    assert previous_year_dir(tmp_path / "Bookkeeping") is None


def test_unpaid_invoices_are_written_first_to_the_new_ledger(folder):
    last_year(folder)
    assert commit_run(folder) == EXIT_COMMITTED
    rows = ledger(folder)
    assert [(r["row_type"], r["invoice_no"]) for r in rows[:3]] == [
        ("carried", "OLD-08"), ("carried", "OLD-08"), ("set_aside", "OLD-08")]
    assert rows[2]["description"] == "chased 30 June"
    assert "OLD-07" not in {r["invoice_no"] for r in rows}
    # Copied as they were, but for their row type.
    with open(folder.fy.with_name("FY25-26") / "invoices_ledger.csv", newline="") as f:
        old = [r for r in csv.DictReader(f) if r["invoice_no"] == "OLD-08"]
    assert [{**r, "row_type": "charge"} for r in rows[:2]] == old[:2]


def test_carried_numbers_dont_count_toward_the_new_numbering(folder):
    last_year(folder)  # OLD- isn't number_prefix, and isn't in earlier_prefixes either
    inputs, errors = folder.check()
    assert errors == []
    commit_run(folder)
    assert ledger(folder)[3]["invoice_no"] == "INV-0001"


def test_the_preview_lists_what_is_carried(folder, capsys):
    last_year(folder)
    commit_run(folder, answer="")
    assert ("\nCarried from FY25-26, unpaid at its end: written first to this year's ledger "
            "on commit\n"
            "  OLD-08  Bluegum Theatre Company  AUD       920.00\n") in capsys.readouterr().out


def test_carried_invoices_are_listed_but_left_out_of_the_years_total(folder):
    last_year(folder)
    commit_run(folder)
    rows = summary_table(folder)
    assert (rows[0]["month"], rows[0]["invoice"], rows[0]["invoice total"],
            rows[0]["SET ASIDE"]) == ("2026-05", "OLD-08", "920.00", "chased 30 June")
    assert rows[-2]["invoice total"] == "14302.50"
    # The last 12 months count last year's originals, from its own ledger:
    # OLD-07, paid, and OLD-08, carried, are 190.00 and 920.00.
    assert rows[-1]["month"] == "Last 12 months to 2027-01-11 (GST turnover)"
    assert rows[-1]["invoice total"] == "15412.50"


def test_a_carried_invoice_is_paid_in_the_new_year(folder):
    last_year(folder)
    commit_run(folder)
    type_in(folder, {"OLD-08": "2026-07-15"})
    assert commit_run(folder, today=date(2027, 2, 2)) == EXIT_COMMITTED
    assert ledger(folder)[-1]["row_type"] == "payment"
    assert {r["invoice"]: r for r in summary_table(folder)}["OLD-08"]["PAID ON"] == "2026-07-15"


def test_nothing_is_carried_once_the_year_has_a_ledger(folder):
    last_year(folder)
    commit_run(folder)
    before = [r for r in ledger(folder) if r["row_type"] == "carried"]
    commit_run(folder)
    assert [r for r in ledger(folder) if r["row_type"] == "carried"] == before


def test_a_problem_in_last_years_ledger_is_named(folder):
    last_year(folder, LAST_YEAR + ["refund,OLD-09,,,,,,,,,,,,,,,,,,,,,,"])
    _, errors = folder.check()
    assert errors == ['FY25-26/invoices_ledger.csv — line 7: row_type "refund" is not work, '
                      "charge, carried, payment or set_aside"]


def test_no_folder_for_last_year_carries_nothing(folder):
    (folder.fy / "invoices_ledger.csv").unlink()
    inputs, errors = folder.check()
    assert errors == [] and inputs.carried == () and inputs.carried_from is None
