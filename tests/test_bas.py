"""The `bas` mode: expenses recorded from expenses.txt, and the quarter's three
simpler-BAS figures and report. Rates are faked, so nothing goes online."""

import csv
import os
import shutil
import stat
from datetime import date
from decimal import Decimal

import pytest

import bookkeeping
from bookkeeping import (EXIT_COMMITTED, EXIT_DISCARDED, EXIT_REFUSED, FRANKFURTER, main,
                         quarters_of, run_bas)
from conftest import FIXTURES, TODAY
from test_commit import commit_run
from test_paid import type_in

RATES = {"SEK": Decimal("0.1450"), "USD": Decimal("1.5500")}


@pytest.fixture(autouse=True)
def rates(monkeypatch):
    """Frankfurter, faked: the rates above, for the day asked about."""
    asked = []

    def fetch(currency, day):
        asked.append((currency, day))
        if currency not in RATES:
            raise ValueError(f"no rate for {currency}")
        return RATES[currency], day
    monkeypatch.setattr(bookkeeping, "fetch_rate", fetch)
    return asked


def registered(folder, day="2026-10-01"):
    folder.edit("config.txt", "# gst_registered_from = 2026-08-03",
                f"gst_registered_from = {day}")


def bas_run(folder, answer="commit", today=TODAY):
    return run_bas(folder.path, today, ask=lambda _: answer, open_folder=lambda _: None)


def book(folder, row_type):
    with open(folder.fy / "expenses_ledger.csv", newline="") as f:
        return [r for r in csv.DictReader(f) if r["row_type"] == row_type]


def errors_of(folder, capsys, today=TODAY):
    capsys.readouterr()
    assert bas_run(folder, today=today) == EXIT_REFUSED
    return capsys.readouterr().err


# ---- Recording expenses ---------------------------------------------------------


def test_expenses_are_recorded_in_aud(folder):
    registered(folder)
    assert bas_run(folder) == EXIT_COMMITTED
    rows = book(folder, "expense")
    assert len(rows) == 7 and {r["recorded"] for r in rows} == {"2027-01-11"}
    sek = next(r for r in rows if r["currency"] == "SEK")
    assert (sek["total"], sek["fx_rate"], sek["fx_date"], sek["fx_source"], sek["total_aud"]) == (
        "450", "0.1450", "2026-11-12", FRANKFURTER, "65.25")
    usd = next(r for r in rows if r["currency"] == "USD")
    assert usd["total_aud"] == "31.00"
    aud = next(r for r in rows if r["supplier"] == "Testtel")
    assert (aud["currency"], aud["fx_rate"], aud["fx_source"], aud["gst_aud"],
            aud["business_pct"]) == ("AUD", "1", "", "6.00", "50")


def test_commit_empties_expenses_txt_and_protects_the_ledger(folder):
    header = (folder.path / "expenses.txt").read_text().splitlines()[:2]
    bas_run(folder)
    assert (folder.path / "expenses.txt").read_text().splitlines() == header
    copy = folder.fy / ".expenses_ledger.csv.committed"
    assert copy.read_bytes() == (folder.fy / "expenses_ledger.csv").read_bytes()
    assert not os.stat(folder.fy / "expenses_ledger.csv").st_mode & stat.S_IWUSR


def test_a_rate_is_fetched_once_per_currency_and_day(folder, rates):
    folder.append("expenses.txt", "| November 12, 2026 | Exempel Verktyg AB | Clamps | 120 | SEK "
                                  "| 0 | 100% |  |  |\n")
    bas_run(folder, answer="")
    assert rates.count(("SEK", date(2026, 11, 12))) == 1


def test_pasting_the_same_expense_again_is_refused(folder, capsys):
    bas_run(folder)
    shutil.copy(FIXTURES / "expenses.txt", folder.path / "expenses.txt")
    assert "this expense may already be recorded, in expenses_ledger.csv" in errors_of(
        folder, capsys)


def test_twice_in_one_paste_is_refused(folder, capsys):
    folder.append("expenses.txt", "| October 31, 2026 | Example Bank | Account fee | $5.00 |  "
                                  "| $0.00 | 100% |  |  |\n")
    assert "this expense is in the paste twice" in errors_of(folder, capsys)


# ---- Checks on what's pasted ----------------------------------------------------


@pytest.mark.parametrize("old, new, error", [
    ("| sample office oct |", "| sample office nov |",
     'Receipt "sample office nov" matches no file in Expenses/'),
    ("| testtel october |", "|  |", "no Receipt for an expense with GST"),
    ("| $132.00 |  | $12.00 |", "| $132.00 |  | $13.00 |",
     'GST "$13.00" is more than an eleventh of Total'),
    ("| $66.00 |  | $6.00 | 50% |", "| $66.00 |  | $6.00 | 150% |",
     'Business % "150%" is not a share from 0 to 100'),
    ("| 20.00 | USD |", "| 20.00 | US$ |", 'Currency "US$" is not a currency code'),
    ("| Account fee | $5.00 |", "| Account fee | five |", 'Total "five" is not an amount'),
    ("September 20, 2026", "June 20, 2026",
     'Date paid "June 20, 2026" is before this financial year, which starts 1 July 2026'),
    ("January 5, 2027", "January 15, 2027", 'Date paid "January 15, 2027" is after today'),
])
def test_a_row_that_cant_be_right_is_refused(folder, capsys, old, new, error):
    folder.edit("expenses.txt", old, new)
    err = errors_of(folder, capsys)
    assert f"expenses.txt — {error}" in err
    assert err.rstrip().endswith("Fix it in Notion and paste the table again. Nothing was written.")


def test_a_receipt_name_matching_two_files_is_refused(folder, capsys):
    (folder.fy / "Expenses" / "sample office oct.jpg").write_text("a second copy")
    assert ('Receipt "sample office oct" matches more than one file in Expenses/: '
            "sample office oct.jpg, sample office oct.pdf") in errors_of(folder, capsys)


def test_no_rate_says_why(folder, capsys, monkeypatch):
    def offline(currency, day):
        raise OSError("no internet")
    monkeypatch.setattr(bookkeeping, "fetch_rate", offline)
    assert "no SEK rate for 2026-11-12 from Frankfurter (no internet)" in errors_of(folder, capsys)


def test_a_blank_receipt_is_fine_when_gst_is_0(folder):
    assert bas_run(folder) == EXIT_COMMITTED  # the bank fee has none
    assert next(r for r in book(folder, "expense") if r["supplier"] == "Example Bank")[
        "receipt"] == ""


def test_receipts_no_expense_names_are_listed(folder, capsys):
    bas_run(folder, answer="")
    assert ("In Expenses/ but named by no expense (forgotten?)\n"
            "  stray receipt.pdf\n") in capsys.readouterr().out


def test_a_folder_not_named_for_its_year_is_refused(folder, tmp_path, capsys):
    elsewhere = tmp_path / "Bookkeeping"
    shutil.copytree(folder.fy, elsewhere)
    capsys.readouterr()
    assert run_bas(elsewhere / "_Bookkeeping", TODAY, ask=lambda _: "",
                   open_folder=lambda _: None) == EXIT_REFUSED
    assert "Bookkeeping — can't tell which financial year this folder is for. Name it like " \
           "FY26-27." in capsys.readouterr().err


# ---- Quarters and the report ------------------------------------------------------


def test_the_years_quarters():
    quarters = quarters_of(date(2026, 7, 1))
    assert [q.name for q in quarters] == ["2026 Jul–Sep", "2026 Oct–Dec", "2027 Jan–Mar",
                                          "2027 Apr–Jun"]
    assert [q.end for q in quarters] == [date(2026, 9, 30), date(2026, 12, 31),
                                         date(2027, 3, 31), date(2027, 6, 30)]


def test_the_last_quarter_to_end_is_reported(folder, capsys):
    # 11 January: Oct–Dec has ended. Its purchases: 12.00 GST at 100%, 6.00 at
    # 50%, and three with none. September's is before registration.
    registered(folder)
    capsys.readouterr()
    assert bas_run(folder) == EXIT_COMMITTED
    out = capsys.readouterr().out
    assert ("BAS 2026 Oct–Dec: 1 October 2026 to 31 December 2026, cash basis\n"
            "  G1  Total sales          $         0   (0.00)\n"
            "  1A  GST on sales         $         0   (0.00)\n"
            "  1B  GST on purchases     $        15   (15.00)\n"
            "  From 0 invoices paid and 5 expenses.\n") in out
    assert "Type these into the ATO's form: G1 $0, 1A $0, 1B $15." in out
    [report] = book(folder, "report")
    assert (report["quarter"], report["recorded"], report["g1"], report["gst_1a"],
            report["gst_1b"], report["invoices"]) == (
        "2026 Oct–Dec", "2027-01-11", "0.00", "0.00", "15.00", "")
    assert (folder.fy / "BAS" / "2026 Oct–Dec.pdf").read_bytes().startswith(b"%PDF")


def test_the_period_starts_when_gst_took_effect(folder, capsys):
    registered(folder, "2026-10-10")  # after the 3 October purchase
    capsys.readouterr()
    bas_run(folder)
    out = capsys.readouterr().out
    assert "BAS 2026 Oct–Dec: 10 October 2026 to 31 December 2026" in out
    assert book(folder, "report")[0]["gst_1b"] == "3.00"


def test_no_bas_while_unregistered(folder, capsys):
    capsys.readouterr()
    assert bas_run(folder) == EXIT_COMMITTED
    assert "No BAS: config.txt has no gst_registered_from." in capsys.readouterr().out
    assert book(folder, "report") == [] and not (folder.fy / "BAS").exists()


def test_no_bas_before_a_quarter_has_ended(folder, capsys):
    registered(folder)
    header = (folder.path / "expenses.txt").read_text().splitlines()[:2]
    (folder.path / "expenses.txt").write_text("\n".join(header + [
        "| September 18, 2026 | Example Bank | Account fee | $5.00 |  | $0.00 | 100% |  |  |"])
        + "\n")
    capsys.readouterr()
    bas_run(folder, answer="", today=date(2026, 9, 30))
    assert "No BAS this run: no quarter of this financial year has ended yet." in (
        capsys.readouterr().out)


def test_a_report_already_made_isnt_made_again(folder, capsys):
    registered(folder)
    bas_run(folder)
    capsys.readouterr()
    assert bas_run(folder) == EXIT_DISCARDED  # expenses.txt is empty now too
    out = capsys.readouterr().out
    assert ("No BAS this run: BAS/2026 Oct–Dec.pdf already exists. To redo it before lodging, "
            "delete it and run again.") in out
    assert out.rstrip().endswith("Nothing to record. Nothing was written.")


def test_discarding_writes_nothing(folder):
    registered(folder)
    before = sorted(p.relative_to(folder.fy) for p in folder.fy.rglob("*"))
    assert bas_run(folder, answer="no") == EXIT_DISCARDED
    assert sorted(p.relative_to(folder.fy) for p in folder.fy.rglob("*")) == before


# ---- Sales, from the payments in the invoices ledger ------------------------------


def paid_in_january_and_february(folder):
    """The fixtures invoiced on 11 January, two of them then paid and recorded."""
    registered(folder)
    commit_run(folder)
    type_in(folder, {"INV-0001": "2027-01-20", "INV-0004": "2027-02-03"})
    assert commit_run(folder, today=date(2027, 2, 5)) == EXIT_COMMITTED


def test_sales_paid_in_the_quarter_make_g1_and_1a(folder):
    # INV-0001 is 390.00 + 39.00 GST; INV-0004 is a GST-free export, 1,370.00 in AUD.
    paid_in_january_and_february(folder)
    assert bas_run(folder, today=date(2027, 4, 10)) == EXIT_COMMITTED
    [report] = book(folder, "report")
    assert (report["quarter"], report["g1"], report["gst_1a"], report["gst_1b"],
            report["invoices"]) == ("2027 Jan–Mar", "1799.00", "39.00", "2.00",
                                    "INV-0001 INV-0004")


def test_a_paid_date_not_yet_in_the_ledger_stops_the_bas(folder, capsys):
    registered(folder)
    commit_run(folder)
    type_in(folder, {"INV-0001": "2027-01-20"})
    assert ("summary.csv — PAID ON for INV-0001 isn't in invoices_ledger.csv yet. Run Make "
            "invoices and type commit first, so the BAS counts it.") in errors_of(
        folder, capsys, today=date(2027, 4, 10))


def test_items_late_for_a_reported_quarter_are_listed_not_counted(folder, capsys):
    registered(folder)
    bas_run(folder)  # Oct–Dec reported on 11 January
    (folder.fy / "Expenses" / "late receipt.pdf").write_text("%PDF-1.4")
    folder.append("expenses.txt", "| November 20, 2026 | Late Supplier | Glue | $11.00 |  "
                                  "| $1.00 | 100% | late receipt |  |\n")
    capsys.readouterr()
    assert bas_run(folder, today=date(2027, 4, 10)) == EXIT_COMMITTED
    out = capsys.readouterr().out
    assert ("Dated in a quarter already reported, and not counted in its BAS. Ask your "
            "accountant:\n"
            "  2026 Oct–Dec  20 November 2026  Late Supplier  GST credit 1.00\n") in out
    jan_mar = book(folder, "report")[-1]
    assert (jan_mar["quarter"], jan_mar["gst_1b"]) == ("2027 Jan–Mar", "2.00")


def test_an_edited_expenses_ledger_needs_accept(folder, capsys):
    bas_run(folder)
    path = folder.fy / "expenses_ledger.csv"
    os.chmod(path, 0o644)
    path.write_text(path.read_text().replace("Example Bank", "Exampel Bank"))
    capsys.readouterr()
    assert bas_run(folder, answer="no") == EXIT_REFUSED
    assert "expenses_ledger.csv was changed outside the script" in capsys.readouterr().err


# ---- The command line -----------------------------------------------------------


@pytest.mark.parametrize("args", [[], ["invoice"], ["bas", "now"]])
def test_without_a_mode_it_says_how_to_run_it(capsys, args):
    assert main(args) == EXIT_REFUSED
    assert capsys.readouterr().err.startswith("Usage:\n  uv run bookkeeping.py invoices")
