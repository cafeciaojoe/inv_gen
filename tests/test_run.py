"""The run as a whole: the draft preview, the summary, and the commit prompt."""

from datetime import date

import pytest

import bookkeeping
from conftest import TODAY
from bookkeeping import EXIT_COMMITTED, EXIT_DISCARDED, EXIT_REFUSED, run

LEDGER_CHARGE = ("charge,INV-0001,{day},Bluegum Theatre Company,,,,,,,Earlier work,fixed,1,"
                 "{aud},{aud},AUD,1,{day},opening,{aud},base,unregistered,,\n")


def snapshot(path):
    return {p.relative_to(path): p.read_bytes() for p in path.rglob("*") if p.is_file()}


class Prompt:
    """Stands in for the person at the keyboard and for Finder."""

    def __init__(self, answer="no"):
        self.answer, self.preview, self.drafts, self.asked = answer, None, None, False

    def open_folder(self, path):
        self.preview = path

    def ask(self, prompt):
        self.asked = True
        self.drafts = sorted(p.name for p in self.preview.iterdir())
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def run_with(folder, prompt, today=TODAY):
    return run(folder.path, today, ask=prompt.ask, open_folder=prompt.open_folder)


@pytest.fixture
def committed(monkeypatch):
    calls = []
    monkeypatch.setattr(bookkeeping, "commit", lambda *args: calls.append(args))
    return calls


# ---- The two gates ----------------------------------------------------------


def test_drafts_are_rendered_outside_the_folder_then_deleted(folder):
    prompt = Prompt()
    run_with(folder, prompt)
    assert prompt.drafts == [f"INV-000{n}.pdf" for n in range(1, 8)] + [
        "Rate card_I.pdf", "Rate card_II.pdf", "Rate card_III.pdf",
        "summary.csv"]
    assert folder.path not in prompt.preview.parents
    assert not prompt.preview.exists()


def test_anything_but_commit_discards_and_writes_nothing(folder, committed):
    before = snapshot(folder.path)
    prompt = Prompt("yes")
    assert run_with(folder, prompt) == EXIT_DISCARDED
    assert committed == []
    assert snapshot(folder.path) == before


@pytest.mark.parametrize("answer", [EOFError(), KeyboardInterrupt()])
def test_closing_the_prompt_discards(folder, committed, answer):
    prompt = Prompt(answer)
    assert run_with(folder, prompt) == EXIT_DISCARDED
    assert committed == [] and not prompt.preview.exists()


def test_commit_proceeds_and_preview_is_still_deleted(folder, committed):
    prompt = Prompt("  commit \n")
    assert run_with(folder, prompt) == EXIT_COMMITTED
    assert len(committed) == 1
    assert not prompt.preview.exists()


def test_refused_run_renders_nothing_and_asks_nothing(folder, monkeypatch, capsys):
    folder.edit("timesheet.txt", "| Supplier quotes | Wave Bench |", "| Supplier quotes | Wave bench |")
    monkeypatch.setattr(bookkeeping.tempfile, "mkdtemp",
                        lambda **_: pytest.fail("a preview folder was made"))
    prompt = Prompt()
    assert run_with(folder, prompt) == EXIT_REFUSED
    assert not prompt.asked
    assert "Fix it in Notion and paste the table again." in capsys.readouterr().err


def test_a_crash_while_rendering_still_deletes_the_preview(folder, monkeypatch):
    made = []
    real_mkdtemp = bookkeeping.tempfile.mkdtemp
    monkeypatch.setattr(bookkeeping.tempfile, "mkdtemp",
                        lambda **kw: made.append(real_mkdtemp(**kw)) or made[-1])
    monkeypatch.setattr(bookkeeping, "write_pdf",
                        lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        run_with(folder, Prompt())
    assert made and not bookkeeping.Path(made[0]).exists()


def test_empty_timesheet_still_offers_the_rate_cards(folder, capsys):
    header = (folder.path / "timesheet.txt").read_text().splitlines()[:2]
    (folder.path / "timesheet.txt").write_text("\n".join(header) + "\n")
    prompt = Prompt()
    assert run_with(folder, prompt) == EXIT_DISCARDED
    assert prompt.drafts == ["Rate card_I.pdf", "Rate card_II.pdf",
                             "Rate card_III.pdf", "summary.csv"]
    out = capsys.readouterr().out
    assert "No invoices" in out and "The rate cards and summary.csv are open in Finder" in out


# ---- The summary ------------------------------------------------------------


def test_summary_for_the_fixtures(folder, capsys):
    prompt = Prompt()
    run_with(folder, prompt)
    out = capsys.readouterr().out
    assert out.startswith("Invoice date  11 January 2027\n\n")
    assert "  INV-0003  Nov 2026  Bluegum Theatre Company  AUD      7,850.00\n" in out
    assert "  INV-0004  Nov 2026  Fjordlight AB            SEK      9,448.29\n" in out
    assert ("\n\nHours on the invoices: fixed price hidden, week rate shown "
            "(set in config.txt)\n") in out
    assert "\nBooked weeks\n  ! Lantern build week" in out
    assert ("\nFixed-price hours with no charge\n"
            "  Date               Hours  Project\n"
            "  November 23, 2026      6  Tool Wall\n"
            "  December 2, 2026       7  Tool Wall\n") in out
    assert ("Invoiced this financial year (2026–27): A$14,302.50 before GST, including "
            "this run\n") in out
    assert (f"The draft invoices, summary.csv and the rate cards are open in Finder: "
            f"{prompt.preview}\n\n"
            f"On commit, invoices go to {folder.fy / 'Invoices'}, and invoices_ledger.csv and "
            f"summary.csv to {folder.fy}\n") in out
    assert out.endswith("Discarded. Nothing was written.\n")


def test_finder_line_matches_what_is_in_the_folder(folder, capsys):
    header = (folder.path / "timesheet.txt").read_text().splitlines()[:2]
    one = "| December 10, 2026 | 2 | Clock hands | Tide Clock |  |  |  |"
    none = "| December 10, 2026 | 2 | Tool wall touch-up | Tool Wall | fixed price | Tool wall build |  |"
    for row, expected in [(one, "The draft invoice, summary.csv and the rate cards are"),
                          (none, "The rate cards and summary.csv are")]:
        (folder.path / "timesheet.txt").write_text("\n".join(header + [row]) + "\n")
        prompt = Prompt()
        run_with(folder, prompt)
        assert f"{expected} open in Finder: {prompt.preview}\n" in capsys.readouterr().out


def test_override_date_is_flagged(folder, capsys):
    folder.edit("config.txt", "# invoice_date = 2026-11-30", "invoice_date = 2027-01-11")
    run_with(folder, Prompt(), today=date(2027, 2, 5))
    assert capsys.readouterr().out.startswith(
        "Invoice date  11 January 2027 (set in config.txt)\n")


def test_sections_with_nothing_in_them_are_left_out(folder, capsys):
    text = (folder.path / "timesheet.txt").read_text()
    kept = [l for l in text.splitlines() if "week rate" not in l.casefold()
            and "fixed price" not in l.casefold()]
    (folder.path / "timesheet.txt").write_text("\n".join(kept) + "\n")
    run_with(folder, Prompt())
    out = capsys.readouterr().out
    assert "Booked weeks" not in out and "Fixed-price hours" not in out


# ---- The year's total --------------------------------------------------------


def year_line(folder, capsys, aud, day):
    folder.append("../invoices_ledger.csv", LEDGER_CHARGE.format(day=day, aud=aud))
    run_with(folder, Prompt())
    return capsys.readouterr().out.split("Invoiced this financial year ")[1].split("\n")[0]


def test_the_years_total_includes_this_run(folder, capsys):
    assert year_line(folder, capsys, "1000.00", "2026-08-01") == (
        "(2026–27): A$15,302.50 before GST, including this run")


def test_last_years_invoices_are_left_out(folder, capsys):
    assert year_line(folder, capsys, "1000.00", "2026-06-30").startswith("(2026–27): A$14,302.50 ")
