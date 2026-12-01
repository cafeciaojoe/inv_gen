"""Typing commit: final PDFs, the ledger append, summary.csv, and every way it can fail."""

import csv
import shutil

import pytest

import bookkeeping
from conftest import FIXTURES, TODAY
from bookkeeping import EXIT_COMMITTED, EXIT_REFUSED, run

NUMBERS = [f"INV-000{n}" for n in range(1, 8)]
PDFS = {
    "Invoices/2026-09": ["INV-0001.pdf", "INV-0002.pdf"],
    "Invoices/2026-11": ["INV-0003.pdf", "INV-0004.pdf", "INV-0005.pdf", "INV-0006.pdf"],
    "Invoices/2026-12": ["INV-0007.pdf"],
}


def commit_run(folder, answer="commit", today=TODAY, during_prompt=None, preview=None):
    """Run with `answer` typed at the prompt. `preview`, a dict, gets the preview's files."""
    opened = []

    def ask(prompt):
        if preview is not None:
            preview.update({p.name: p.read_bytes() for p in opened[0].iterdir()})
        if during_prompt:
            during_prompt()
        return answer
    return run(folder.path, today, ask=ask, open_folder=opened.append)


def ledger(folder):
    with open(folder.fy / "invoices_ledger.csv", newline="") as f:
        return list(csv.DictReader(f))


def pdfs_on_disk(folder):
    root = folder.fy / "Invoices"
    if not root.exists():
        return {}
    return {str(d.relative_to(folder.fy)): sorted(p.name for p in d.iterdir())
            for d in sorted(root.iterdir()) if d.is_dir()}


# ---- A clean commit ---------------------------------------------------------


def test_commit_writes_final_pdfs_by_work_month(folder):
    assert commit_run(folder) == EXIT_COMMITTED
    assert pdfs_on_disk(folder) == PDFS
    pdf = (folder.fy / "Invoices/2026-11/INV-0003.pdf").read_bytes()
    assert pdf.startswith(b"%PDF")


def test_final_pdfs_are_rerendered_without_the_draft_flag(folder, monkeypatch):
    flags = []
    real = bookkeeping.render_pdf
    monkeypatch.setattr(bookkeeping, "render_pdf",
                        lambda *a, **kw: flags.append(kw.get("draft", a[-1])) or real(*a, **kw))
    commit_run(folder)
    assert flags == [True] * 7 + [False] * 7


def test_ledger_rows(folder):
    commit_run(folder)
    rows = ledger(folder)
    assert len(rows) == 26 + 14  # every timesheet row, plus every invoice line
    assert [r["row_type"] for r in rows[:6]] == ["work", "work", "charge", "work", "work", "work"]

    work = rows[0]
    assert {k: work[k] for k in ("invoice_no", "invoice_date", "client", "date", "hours", "task",
                                 "project", "billing_type", "ref", "amount")} == {
        "invoice_no": "INV-0001", "invoice_date": "2027-01-11",
        "client": "Bluegum Theatre Company", "date": "2026-09-07", "hours": "2",
        "task": "Lantern concept sketches", "project": "Stage Lantern", "billing_type": "",
        "ref": "PO BT-0001", "amount": ""}

    sek = next(r for r in rows if r["description"] == "Aurora Lamp — Hourly")
    assert {k: sek[k] for k in ("unit", "qty", "rate", "amount", "currency", "fx_rate", "fx_date",
                                "fx_source", "amount_aud", "tier", "gst_treatment",
                                "gst_amount")} == {
        "unit": "hour", "qty": "4.75", "rate": "827.59", "amount": "3931.05", "currency": "SEK",
        "fx_rate": "0.1450", "fx_date": "2027-01-11",
        "fx_source": "TEST DATA — not a real rate source", "amount_aud": "570.00",
        "tier": "base", "gst_treatment": "unregistered", "gst_amount": ""}

    week = next(r for r in rows if r["unit"] == "week")
    assert (week["description"], week["rate"], week["fx_rate"], week["fx_source"]) == (
        "Stage Lantern — Week rate: Lantern build week — agreed 14 Oct", "3000.00", "1", "")
    # Work rows keep their tag, which is how a billed week is recognised later.
    week_work = next(r for r in rows if r["row_type"] == "work" and r["billing_type"] == "week rate")
    assert week_work["description"] == "Lantern build week — agreed 14 Oct"
    fixed = next(r for r in rows if r["unit"] == "fixed")
    assert (fixed["rate"], fixed["amount"]) == ("1500.00", "1500.00")


def test_fixed_price_hours_are_kept_in_the_ledger(folder):
    commit_run(folder)
    tasks = [r["task"] for r in ledger(folder) if r["invoice_no"] == "INV-0005"]
    assert "Tool wall layout and CAD" in tasks  # 6 hours, never on the invoice


def test_gst_columns_once_registered(folder):
    folder.register()
    commit_run(folder)
    rows = [r for r in ledger(folder) if r["row_type"] == "charge"]
    dom = [r for r in rows if r["invoice_no"] == "INV-0003"]
    assert {r["gst_treatment"] for r in dom} == {"domestic"}
    assert [r["gst_amount"] for r in dom] == ["300.00", "300.00", "80.00", "105.00"]
    exp = [r for r in rows if r["invoice_no"] == "INV-0004"]
    assert {(r["gst_treatment"], r["gst_amount"]) for r in exp} == {("export", "0.00")}


def test_summary_csv(folder):
    # Tax at 30% and super at 10% of each invoice before GST, from the fixture
    # config. Not registered for GST, so the GST column is empty. Nothing
    # typed yet, so PAID ON and SET ASIDE are empty. The invoice no. and its
    # date, then the money, then the work. A Total row has a dash where it has
    # no single value.
    commit_run(folder)
    assert (folder.fy / "summary.csv").read_text() == (
        "month,client,invoice no.,date,invoice total,PAID ON,GST,tax,super,salary,SET ASIDE,hours,hourly,daily,week rate,fixed price\n"
        "2026-09,Bluegum Theatre Company,INV-0001,2027-01-11,390.00,,,117.00,39.00,234.00,,3.25,390.00,,,\n"
        "2026-09,Tidewater Labs,INV-0002,2027-01-11,712.50,,,213.75,71.25,427.50,,9.25,112.50,600.00,,\n"
        "2026-09,Total,-,-,1102.50,-,,330.75,110.25,661.50,-,12.5,502.50,600.00,,\n"
        "\n"
        "2026-11,Bluegum Theatre Company,INV-0003,2027-01-11,7850.00,,,2355.00,785.00,4710.00,,94.75,1050.00,800.00,6000.00,\n"
        "2026-11,Fjordlight AB,INV-0004,2027-01-11,1370.00,,,411.00,137.00,822.00,,12.75,570.00,800.00,,\n"
        "2026-11,Northside Makers Trust,INV-0005,2027-01-11,1800.00,,,540.00,180.00,1080.00,,14.5,300.00,,,1500.00\n"
        "2026-11,Tidewater Labs,INV-0006,2027-01-11,180.00,,,54.00,18.00,108.00,,2,180.00,,,\n"
        "2026-11,Total,-,-,11200.00,-,,3360.00,1120.00,6720.00,-,124,2100.00,1600.00,6000.00,1500.00\n"
        "\n"
        "2026-12,Northside Makers Trust,INV-0007,2027-01-11,2000.00,,,600.00,200.00,1200.00,,11.25,,,,2000.00\n"
        "2026-12,Total,-,-,2000.00,-,,600.00,200.00,1200.00,-,11.25,,,,2000.00\n"
        "\n"
        "FY26-27,,,,14302.50,,,4290.75,1430.25,8581.50,,147.75,2602.50,2200.00,6000.00,3500.00\n"
        "Last 12 months,,,,14302.50,,,,,,,,,,,\n"
    )


def summary_table(folder) -> list[dict[str, str]]:
    """summary.csv as rows keyed by header, for checking one column at a time."""
    with open(folder.fy / "summary.csv", newline="") as f:
        return list(csv.DictReader(f))


def test_financial_year_leaves_out_last_years_months(folder):
    # An opening invoice for June 2026 is listed, but it's last financial year.
    folder.append("../invoices_ledger.csv",
                  "charge,INV-000,2026-06-30,Bluegum Theatre Company,,,,,,,Opening invoice,"
                  "fixed,1,1000.00,1000.00,AUD,1,2026-06-30,,1000.00,base,unregistered,,2026-06\n")
    commit_run(folder)
    rows = summary_table(folder)
    assert (rows[0]["month"], rows[0]["invoice no."], rows[0]["invoice total"]) == (
        "2026-06", "INV-000", "1000.00")
    assert (rows[-2]["month"], rows[-2]["invoice total"]) == ("FY26-27", "14302.50")
    # The 12 months that count for GST registration reach back past 1 July.
    assert (rows[-1]["month"], rows[-1]["invoice total"]) == ("Last 12 months", "15302.50")


def test_everything_goes_in_the_year_folder(folder, capsys):
    assert commit_run(folder) == EXIT_COMMITTED
    out = capsys.readouterr().out
    # The preview says where they will go, before commit is typed.
    assert (f"\n\nOn commit, invoices go to {folder.fy / 'Invoices'}, and invoices_ledger.csv "
            f"and summary.csv to {folder.fy}\n") in out
    assert "No invoices_ledger.csv there yet" not in out
    assert (folder.fy / "Invoices" / "2026-11" / "INV-0003.pdf").exists()
    assert (folder.fy / "summary.csv").read_text().startswith("month,client,")
    assert len((folder.fy / "invoices_ledger.csv").read_text().splitlines()) > 40


@pytest.mark.parametrize("where", ["_Bookkeeping", "Invoices", "."])
def test_a_ledger_from_the_old_layout_is_refused(folder, where):
    old = folder.fy / where / "ledger.csv"
    old.parent.mkdir(exist_ok=True)
    (folder.fy / "invoices_ledger.csv").rename(old)
    _, errors = folder.load()
    assert errors == [f"invoices_ledger.csv — found in {old.parent}. The ledger is now "
                      f"invoices_ledger.csv in {folder.fy}: rename it and move it there."]


def test_a_summary_left_in_invoices_is_refused(folder):
    (folder.fy / "Invoices").mkdir()
    (folder.fy / "Invoices" / "summary.csv").write_text("month,client,invoice\n")
    _, errors = folder.load()
    assert errors == [f"summary.csv — found in {folder.fy / 'Invoices'}. It now lives in "
                      f"{folder.fy}: move it there."]


def test_a_folder_with_no_ledger_yet_says_numbering_starts_again(folder, capsys):
    (folder.fy / "invoices_ledger.csv").unlink()
    commit_run(folder)
    assert ("  No invoices_ledger.csv there yet: numbering starts at INV-0001, and commit "
            "makes one.\n") in capsys.readouterr().out


def test_commit_prints_what_it_kept(folder, capsys):
    commit_run(folder)
    out = capsys.readouterr().out
    assert "Committed 7 invoices:\n  Invoices/2026-09/INV-0001.pdf\n" in out
    assert out.endswith("invoices_ledger.csv: 40 rows added.\n"
                        "summary.csv: replaced with the one in the preview.\n"
                        "timesheet.txt: emptied down to its header.\n"
                        "rate cards/: 3 rate cards, dated today.\n")


def test_committed_summary_is_the_one_in_the_preview(folder):
    preview = {}
    commit_run(folder, preview=preview)
    assert preview["summary.csv"] == (folder.fy / "summary.csv").read_bytes()


def test_discarding_leaves_the_old_summary(folder):
    commit_run(folder)
    before = (folder.fy / "summary.csv").read_bytes()
    header = (folder.path / "timesheet.txt").read_text().splitlines()[:2]
    (folder.path / "timesheet.txt").write_text("\n".join(header + [
        "| December 10, 2026 | 2 | Clock hands | Tide Clock |  |  |  |"]) + "\n")
    preview = {}
    commit_run(folder, answer="no", preview=preview)
    assert preview["summary.csv"] != before  # the preview showed the would-be summary
    assert (folder.fy / "summary.csv").read_bytes() == before


# ---- The ledger is append-only ----------------------------------------------


def test_first_run_creates_the_ledger(folder):
    (folder.fy / "invoices_ledger.csv").unlink()
    commit_run(folder)
    header = (folder.fy / "invoices_ledger.csv").read_text().splitlines()[0]
    assert header == ",".join(bookkeeping.LEDGER_COLUMNS)


def test_existing_rows_are_kept_byte_for_byte(folder):
    opening = ("work,INV-0003,2026-08-31,Bluegum Theatre Company,2026-08-20,2,Opening sketch,"
               "Stage Lantern,,PO BT-0001" + "," * 14)  # hand-entered, no final newline
    folder.append("../invoices_ledger.csv", opening)
    before = (folder.fy / "invoices_ledger.csv").read_bytes()
    commit_run(folder)
    after = (folder.fy / "invoices_ledger.csv").read_bytes()
    assert after.startswith(before + b"\n")
    assert pdfs_on_disk(folder)["Invoices/2026-09"] == ["INV-0004.pdf", "INV-0005.pdf"]


def test_commit_empties_the_timesheet_down_to_its_header(folder):
    header = (folder.path / "timesheet.txt").read_text().splitlines()[:2]
    commit_run(folder)
    assert (folder.path / "timesheet.txt").read_text().splitlines() == header


def test_running_the_same_timesheet_again_is_refused(folder, capsys):
    commit_run(folder)
    shutil.copy(FIXTURES / "timesheet.txt", folder.path / "timesheet.txt")  # pasted again
    before = (folder.fy / "invoices_ledger.csv").read_bytes()
    capsys.readouterr()
    assert commit_run(folder) == EXIT_REFUSED
    err = capsys.readouterr().err
    assert "this line may already be billed, on INV-0001" in err
    assert "was already billed, on INV-0003" in err  # the week tags too
    assert (folder.fy / "invoices_ledger.csv").read_bytes() == before


def test_next_month_continues_the_numbering(folder):
    commit_run(folder)
    header = (folder.path / "timesheet.txt").read_text().splitlines()[:2]
    (folder.path / "timesheet.txt").write_text("\n".join(header + [
        "| December 10, 2026 | 2 | Clock hands | Tide Clock |  |  |  |"]) + "\n")
    assert commit_run(folder) == EXIT_COMMITTED
    assert pdfs_on_disk(folder)["Invoices/2026-12"] == ["INV-0007.pdf", "INV-0008.pdf"]
    summary = (folder.fy / "summary.csv").read_text()
    assert "2026-12,Tidewater Labs,INV-0008,2027-01-11,180.00,,,54.00,18.00,108.00,,2,180.00,,,\n" in summary


# ---- Refused before anything is written -------------------------------------


def test_existing_pdf_refuses_the_whole_commit(folder, capsys):
    clash = folder.fy / "Invoices/2026-11/INV-0003.pdf"
    clash.parent.mkdir(parents=True)
    clash.write_bytes(b"sent last week")
    before = (folder.fy / "invoices_ledger.csv").read_bytes()
    assert commit_run(folder) == EXIT_REFUSED
    assert pdfs_on_disk(folder) == {"Invoices/2026-11": ["INV-0003.pdf"]}
    assert clash.read_bytes() == b"sent last week"
    assert (folder.fy / "invoices_ledger.csv").read_bytes() == before
    assert not (folder.path / "summary.csv").exists()
    assert "Invoices/2026-11/INV-0003.pdf — already exists" in capsys.readouterr().err


def test_ledger_edited_while_drafts_were_open(folder, capsys):
    assert commit_run(folder, during_prompt=lambda: folder.append("../invoices_ledger.csv", "\n")) == EXIT_REFUSED
    assert pdfs_on_disk(folder) == {}
    assert "invoices_ledger.csv — changed while the drafts were open" in capsys.readouterr().err


# ---- Failing partway --------------------------------------------------------


@pytest.mark.parametrize("failure", [OSError("disk full"), KeyboardInterrupt()])
def test_failure_before_the_ledger_is_replaced_removes_the_pdfs(folder, monkeypatch, failure):
    def fail(path, data):
        raise failure
    monkeypatch.setattr(bookkeeping, "replace_atomically", fail)
    before = (folder.fy / "invoices_ledger.csv").read_bytes()
    with pytest.raises(type(failure)):
        commit_run(folder)
    # No PDFs, month folders, summary or staged files: the ledger, as it was.
    assert not (folder.fy / "Invoices").exists()
    assert sorted(p.name for p in folder.fy.iterdir()) == [
        "Expenses", "_Bookkeeping", "invoices_ledger.csv"]
    assert (folder.fy / "invoices_ledger.csv").read_bytes() == before
    assert not [p.name for p in folder.path.iterdir() if p.name.endswith(".tmp")]


def test_a_summary_problem_stops_the_run_before_the_prompt(folder, monkeypatch):
    monkeypatch.setattr(bookkeeping, "summary_rows",
                        lambda *a: (_ for _ in ()).throw(ValueError("odd row")))
    before = {p.name: p.read_bytes() for p in folder.path.iterdir() if p.is_file()}
    asked = []
    with pytest.raises(ValueError):
        commit_run(folder, during_prompt=lambda: asked.append(True))
    assert asked == []
    assert {p.name: p.read_bytes() for p in folder.path.iterdir() if p.is_file()} == before


def test_the_last_rename_failing_keeps_the_commit(folder, monkeypatch, capsys):
    real_replace = bookkeeping.os.replace

    def replace(src, dst):
        if str(dst).endswith("summary.csv"):
            raise OSError("pCloud hiccup")
        real_replace(src, dst)
    monkeypatch.setattr(bookkeeping.os, "replace", replace)
    assert commit_run(folder) == EXIT_COMMITTED
    assert len(ledger(folder)) == 40 and pdfs_on_disk(folder) == PDFS
    assert "summary.csv could not be replaced (pCloud hiccup)" in capsys.readouterr().err
    assert not [p.name for p in folder.path.iterdir() if p.name.endswith(".tmp")]


def test_no_temporary_files_left_behind(folder):
    commit_run(folder)
    assert not [p.name for p in folder.path.iterdir() if p.name.endswith(".tmp")]


def test_a_month_with_nothing_charged_is_recorded_under_the_clients_invoice(folder):
    folder.edit("timesheet.txt", "(100% payment) | 2000 |", "(100% payment) |  |")
    commit_run(folder)
    rows = [r for r in ledger(folder) if r["task"] in ("Tool wall revisions",
                                                       "Tool wall finishing and delivery")]
    assert [r["invoice_no"] for r in rows] == ["INV-0005", "INV-0005"]
    assert not [r for r in ledger(folder) if r["row_type"] == "work" and not r["invoice_no"]]
    row = next(r for r in summary_table(folder) if r["invoice no."] == "INV-0005")
    assert (row["month"], row["hours"]) == ("2026-11", "25.75")


def test_rows_not_sent_are_written_back_for_notion(folder, capsys):
    folder.append("timesheet.txt", "| September 20, 2026 | 3 | Lamp brief | Aurora Lamp | "
                                   "fixed price | Lamp design (50% payment) |  |\n")
    header = (folder.path / "timesheet.txt").read_text().splitlines()[:2]
    kept = [line for line in (folder.path / "timesheet.txt").read_text().splitlines()
            if "Aurora Lamp" in line and "September" in line]
    (folder.path / "timesheet.txt").write_text("\n".join(header + kept + [
        "| November 3, 2026 | 2 | Clock hands | Tide Clock |  |  |  |"]) + "\n")
    preview = {}
    assert commit_run(folder, preview=preview) == EXIT_COMMITTED
    expected = (header[0] + "\n| --- | --- | --- | --- | --- | --- | --- |\n" + kept[0] + "\n")
    assert (folder.path / "timesheet_not_sent.txt").read_text() == expected
    assert preview["timesheet_not_sent.txt"].decode() == expected
    assert "Lamp brief" not in [r["task"] for r in ledger(folder)]  # not recorded
    out = capsys.readouterr().out
    assert "Not sent: no invoice this run for Fjordlight AB" in out
    assert "timesheet_not_sent.txt: 1 rows not sent. Paste them back into Notion." in out


def test_an_old_not_sent_file_is_removed_by_the_next_commit(folder):
    (folder.path / "timesheet_not_sent.txt").write_text("| stale |\n")
    commit_run(folder)
    assert not (folder.path / "timesheet_not_sent.txt").exists()


def test_rate_cards_are_saved_on_commit_replacing_old_ones(folder):
    (folder.path / "rate cards").mkdir()
    (folder.path / "rate cards" / "Rate card (Retired).pdf").write_bytes(b"old")
    commit_run(folder)
    saved = sorted(p.name for p in (folder.path / "rate cards").iterdir())
    assert saved == ["Rate card_I.pdf", "Rate card_II.pdf",
                     "Rate card_III.pdf"]
    assert (folder.path / "rate cards" / "Rate card_I.pdf").read_bytes().startswith(b"%PDF")

