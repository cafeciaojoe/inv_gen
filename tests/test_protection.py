"""The ledger after a commit: read-only, with a hidden copy that catches edits made
outside the script, which then need a typed `accept`."""

import os
import stat

from conftest import TODAY
from bookkeeping import EXIT_DISCARDED, EXIT_REFUSED, run
from test_commit import commit_run

OPENING = ("charge,INV-0099,2026-08-31,Bluegum Theatre Company,,,,,,,Opening invoice,fixed,1,"
           "100.00,100.00,AUD,1,2026-08-31,,100.00,base,unregistered,,2026-08\n")


def answers(*replies):
    """An `ask` that gives these replies in turn and remembers each prompt."""
    replies = list(replies)

    def ask(prompt):
        ask.prompts.append(prompt)
        return replies.pop(0)
    ask.prompts = []
    return ask


def hand_edit(folder, text):
    """As a person would: give the read-only ledger write permission, then append."""
    path = folder.fy / "invoices_ledger.csv"
    os.chmod(path, 0o644)
    with open(path, "a") as f:
        f.write(text)


def test_commit_leaves_the_ledger_read_only_with_a_copy(folder):
    commit_run(folder)
    ledger = folder.fy / "invoices_ledger.csv"
    copy = folder.fy / ".invoices_ledger.csv.committed"
    assert copy.read_bytes() == ledger.read_bytes()
    for path in (ledger, copy):
        assert not os.stat(path).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)


def test_a_ledger_with_no_copy_yet_is_taken_as_it_is(folder):
    ask = answers("")
    assert run(folder.path, TODAY, ask=ask, open_folder=lambda _: None) == EXIT_DISCARDED
    assert len(ask.prompts) == 1 and "commit" in ask.prompts[0]


def test_an_edit_outside_the_script_stops_the_run_unless_accepted(folder, capsys):
    commit_run(folder)
    hand_edit(folder, OPENING)
    before = (folder.fy / "invoices_ledger.csv").read_bytes()
    capsys.readouterr()
    ask = answers("no")
    assert run(folder.path, TODAY, ask=ask, open_folder=lambda _: None) == EXIT_REFUSED
    err = capsys.readouterr().err
    assert ("invoices_ledger.csv was changed outside the script since its last commit:\n"
            "  added:   " + OPENING.strip()) in err
    assert "type accept to keep invoices_ledger.csv as it is now" in ask.prompts[0]
    assert err.rstrip().endswith("Stopped. Nothing was written.")
    assert (folder.fy / "invoices_ledger.csv").read_bytes() == before
    assert (folder.fy / ".invoices_ledger.csv.committed").read_bytes() != before


def test_accept_keeps_the_edit_and_the_run_goes_on(folder):
    commit_run(folder)
    hand_edit(folder, OPENING)
    ask = answers("accept", "")
    assert run(folder.path, TODAY, ask=ask, open_folder=lambda _: None) == EXIT_DISCARDED
    assert len(ask.prompts) == 2  # accept, then the usual commit prompt
    assert ((folder.fy / ".invoices_ledger.csv.committed").read_bytes()
            == (folder.fy / "invoices_ledger.csv").read_bytes())
    # Asked once: the next run goes straight to the drafts.
    ask = answers("")
    run(folder.path, TODAY, ask=ask, open_folder=lambda _: None)
    assert len(ask.prompts) == 1


def test_a_removed_row_is_shown_too(folder, capsys):
    commit_run(folder)
    path = folder.fy / "invoices_ledger.csv"
    os.chmod(path, 0o644)
    lines = path.read_text().splitlines(keepends=True)
    path.write_text("".join(lines[:-1]))
    capsys.readouterr()
    run(folder.path, TODAY, ask=answers("no"), open_folder=lambda _: None)
    assert "  removed: " + lines[-1].strip() in capsys.readouterr().err


def test_a_deleted_ledger_is_caught(folder, capsys):
    commit_run(folder)
    (folder.fy / "invoices_ledger.csv").unlink()
    capsys.readouterr()
    assert run(folder.path, TODAY, ask=answers("no"),
               open_folder=lambda _: None) == EXIT_REFUSED
    assert "invoices_ledger.csv is missing since its last commit" in capsys.readouterr().err


def test_accepting_a_deleted_ledger_drops_its_copy(folder):
    commit_run(folder)
    (folder.fy / "invoices_ledger.csv").unlink()
    ask = answers("accept", "")
    assert run(folder.path, TODAY, ask=ask, open_folder=lambda _: None) == EXIT_DISCARDED
    assert not (folder.fy / ".invoices_ledger.csv.committed").exists()
