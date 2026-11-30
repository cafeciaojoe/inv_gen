import shutil
import sys
from datetime import date
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import bookkeeping  # noqa: E402  (needs the path above)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TODAY = date(2027, 1, 11)  # after the fixtures' last row, and the SEK as_at date


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def folder(tmp_path):
    """A financial year's folder made from the fixtures, which a test can break.

    `path` is the code folder, _Bookkeeping, where the pasted files and
    config.txt live; `fy` is the year's folder above it, which holds the
    ledgers, summary.csv, Invoices/ and Expenses/.
    """
    fy = tmp_path / "FY26-27"
    code = fy / "_Bookkeeping"
    code.mkdir(parents=True)
    for f in FIXTURES.iterdir():
        if f.name == "receipts":
            shutil.copytree(f, fy / "Expenses")
        elif f.name == "invoices_ledger.csv":
            shutil.copy(f, fy / f.name)
        elif f.is_file():
            shutil.copy(f, code / f.name)
    shutil.copytree(REPO / "template", code / "template")

    class Folder:
        path = code

        def edit(self, name, old, new):
            text = (code / name).read_text()
            assert old in text, f"{old!r} not in {name}"
            (code / name).write_text(text.replace(old, new))

        def append(self, name, text):
            with open(code / name, "a") as f:
                f.write(text)

        def register(self, day="2026-08-03"):
            """Turn GST on in config.txt, from `day`."""
            self.edit("config.txt", "gst_registered = false", "gst_registered = true")
            self.edit("config.txt", "# gst_registered_from = 2026-08-03",
                      f"gst_registered_from = {day}")

        def load(self, today=TODAY):
            errors = []
            return bookkeeping.load_inputs(code, today, errors), errors

        def check(self, today=TODAY):
            errors = []
            return bookkeeping.check_inputs(code, today, errors), errors

    Folder.fy = fy
    return Folder()
