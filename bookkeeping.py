#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "jinja2>=3.1",
#     "weasyprint>=66",
# ]
#
# [tool.uv]
# # Resolve packages as they were on this date, so every machine gets the
# # same versions. Move it forward deliberately when upgrading.
# exclude-newer = "2026-10-23T00:00:00Z"
# ///
"""Bookkeeping: monthly invoices from a Notion timesheet, quarterly BAS figures.

Run `uv run bookkeeping.py invoices` or `uv run bookkeeping.py bas`, or
double-click the launcher for each. Every path is resolved from the folder this
file sits in and the financial year's folder above it, so it can be run from
anywhere. The rules it follows are in the design brief.
"""

import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

# WeasyPrint draws text with pango from Homebrew, but a Python installed by uv
# doesn't search Homebrew's library folder. ctypes reads this variable at the
# moment WeasyPrint looks for pango, so setting it before the import is enough.
# Setting it replaces the system default fallback, so /usr/lib is kept on the end.
_HOMEBREW_LIBS = ["/opt/homebrew/lib", "/usr/local/lib"]  # Apple Silicon, Intel
_existing = os.environ.get("DYLD_FALLBACK_LIBRARY_PATH", "")
os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = os.pathsep.join(
    [p for p in _HOMEBREW_LIBS if os.path.isdir(p)]
    + [p for p in _existing.split(os.pathsep) if p]
    + ["/usr/lib"]
)

try:
    import jinja2
    import markupsafe  # comes with jinja2
    import weasyprint
except OSError as exc:
    sys.exit(
        f"WeasyPrint could not load pango ({exc}).\n"
        "Install it once with:  brew install pango"
    )

SCRIPT_DIR = Path(__file__).resolve().parent

# One header shared by both row types; cells that don't apply stay empty.
# Order is fixed by the brief. Never reorder: the ledger is append-only.
LEDGER_COLUMNS = [
    "row_type", "invoice_no", "invoice_date", "client",
    "date", "hours", "task", "project", "billing_type",
    "ref", "description",
    "unit", "qty", "rate", "amount", "currency",
    "fx_rate", "fx_date", "fx_source", "amount_aud",
    "tier", "gst_treatment", "gst_amount",
    "period",  # the month an invoice covers, YYYY-MM; its rows may be from others
]


# ---- Errors -----------------------------------------------------------------
# Every check appends to one list instead of raising, so a single run reports
# everything that needs fixing in Notion.

FIX_IN_NOTION = "Fix it in Notion and paste the table again. Nothing was written."


def row_error(file: str, problem: str, line: str, allowed: str | None = None) -> str:
    """An error in the brief's shape: the file, the problem, the row verbatim.

    The row is echoed as pasted rather than by number, because a line number
    in a throwaway paste means nothing in Notion; the text is what finds it.
    """
    message = f"{file} — {problem}\n  {line}"
    if allowed is not None:
        message += f"\n  allowed: {allowed}"
    return message


# ---- Pipe tables ------------------------------------------------------------
# clients.txt, rates.txt and timesheet.txt are all markdown tables pasted from
# Notion, so one parser reads them. It only splits and strips; what a cell
# means is decided by whoever reads the table.

_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")
_SEPARATOR_CELL = re.compile(r":?-+:?")


@dataclass(frozen=True)
class Row:
    cells: tuple[str, ...]
    line: str  # as pasted, for error messages


@dataclass(frozen=True)
class Table:
    file: str
    header: tuple[str, ...]
    line: str  # the header row as pasted
    rows: tuple[Row, ...]

    def column(self, prefix: str, errors: list[str]) -> int | None:
        """Index of the one column whose header starts with `prefix`, ignoring case.

        Matching by prefix lets Notion headers carry reminders such as
        "Billing type (Week rate / Fixed Price)" and be reworded freely.
        """
        wanted = prefix.casefold()
        found = [i for i, h in enumerate(self.header) if h.casefold().startswith(wanted)]
        if len(found) == 1:
            return found[0]
        if found:
            problem = f'more than one column starts with "{prefix}"'
        else:
            problem = f'no column starts with "{prefix}"'
        errors.append(row_error(self.file, problem, self.line))
        return None


def split_row(line: str) -> list[str] | None:
    """The stripped cells of a `| a | b |` line, or None if it isn't one.

    A pipe written inside a cell arrives escaped as `\\|` and stays part of
    that cell. Stripping is mandatory: Notion pastes trailing spaces on
    nearly every cell.
    """
    parts = _UNESCAPED_PIPE.split(line.strip())
    if len(parts) < 3 or parts[0] or parts[-1]:
        return None
    return [cell.strip().replace("\\|", "|") for cell in parts[1:-1]]


def parse_table(file: str, text: str, errors: list[str]) -> Table | None:
    """Parse one pasted table. Bad rows become errors and are left out.

    A line break typed inside a Notion cell (Shift-Return in an address, say)
    pastes as a real line break, splitting the row across lines. A row that
    starts with | but doesn't end with one is still open, so the lines after
    it are joined on, each break becoming a space, until it closes. A stray
    line after a row that did close is still refused.
    """
    parsed = []
    open_row = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue  # between rows, or a blank line inside an open cell
        if open_row:
            line, open_row = f"{open_row} {line}", ""
        cells = split_row(line)
        if cells is None:
            if line.startswith("|"):
                open_row = line
            else:
                errors.append(row_error(file, "this line is not a table row", line))
            continue
        if all(_SEPARATOR_CELL.fullmatch(cell) for cell in cells):
            continue  # the | --- | row under the header
        parsed.append((tuple(cells), line))
    if open_row:
        errors.append(row_error(file, "this row never closes with a |", open_row))

    if not parsed:
        errors.append(f"{file} — no table found. Paste the table from Notion.")
        return None

    (header, header_line), *body = parsed
    repeated = sorted({h for h in header if header.count(h) > 1})
    if repeated:
        errors.append(row_error(
            file, "repeated column name " + ", ".join(f'"{h}"' for h in repeated),
            header_line,
        ))

    rows = []
    for cells, line in body:
        if len(cells) != len(header):
            errors.append(row_error(
                file, f"row has {len(cells)} cells but the header has {len(header)}", line,
            ))
            continue
        rows.append(Row(cells, line))
    return Table(file, header, header_line, tuple(rows))


# ---- Closed sets ------------------------------------------------------------

TIERS = ("base", "discounted", "subsidised")
BILLING_TYPES = ("", "week rate", "fixed price")
HOME_COUNTRY = "Australia"  # anything else at the end of an address is export

# Everyday English names, one per ISO 3166 country or territory. The official
# ISO forms are not used because several contain commas ("Korea, Republic of")
# and the country is read from after the address's last comma. No aliases:
# "Aus" or "Sverige" is an error, so Notion is fixed rather than tolerated.
COUNTRIES = frozenset("""
Afghanistan|Åland Islands|Albania|Algeria|American Samoa|Andorra|Angola|Anguilla|
Antarctica|Antigua and Barbuda|Argentina|Armenia|Aruba|Australia|Austria|
Azerbaijan|Bahamas|Bahrain|Bangladesh|Barbados|Belarus|Belgium|Belize|Benin|
Bermuda|Bhutan|Bolivia|Bosnia and Herzegovina|Botswana|Bouvet Island|Brazil|
British Indian Ocean Territory|British Virgin Islands|Brunei|Bulgaria|
Burkina Faso|Burundi|Cambodia|Cameroon|Canada|Cape Verde|Caribbean Netherlands|
Cayman Islands|Central African Republic|Chad|Chile|China|Christmas Island|
Cocos (Keeling) Islands|Colombia|Comoros|Cook Islands|Costa Rica|Côte d'Ivoire|
Croatia|Cuba|Curaçao|Cyprus|Czechia|Democratic Republic of the Congo|Denmark|
Djibouti|Dominica|Dominican Republic|Ecuador|Egypt|El Salvador|
Equatorial Guinea|Eritrea|Estonia|Eswatini|Ethiopia|Falkland Islands|
Faroe Islands|Fiji|Finland|France|French Guiana|French Polynesia|
French Southern Territories|Gabon|Gambia|Georgia|Germany|Ghana|Gibraltar|
Greece|Greenland|Grenada|Guadeloupe|Guam|Guatemala|Guernsey|Guinea|
Guinea-Bissau|Guyana|Haiti|Heard Island and McDonald Islands|Honduras|
Hong Kong|Hungary|Iceland|India|Indonesia|Iran|Iraq|Ireland|Isle of Man|Israel|
Italy|Jamaica|Japan|Jersey|Jordan|Kazakhstan|Kenya|Kiribati|Kuwait|Kyrgyzstan|
Laos|Latvia|Lebanon|Lesotho|Liberia|Libya|Liechtenstein|Lithuania|Luxembourg|
Macao|Madagascar|Malawi|Malaysia|Maldives|Mali|Malta|Marshall Islands|
Martinique|Mauritania|Mauritius|Mayotte|Mexico|Micronesia|Moldova|Monaco|
Mongolia|Montenegro|Montserrat|Morocco|Mozambique|Myanmar|Namibia|Nauru|Nepal|
Netherlands|New Caledonia|New Zealand|Nicaragua|Niger|Nigeria|Niue|
Norfolk Island|North Korea|North Macedonia|Northern Mariana Islands|Norway|
Oman|Pakistan|Palau|Palestine|Panama|Papua New Guinea|Paraguay|Peru|
Philippines|Pitcairn Islands|Poland|Portugal|Puerto Rico|Qatar|
Republic of the Congo|Réunion|Romania|Russia|Rwanda|Saint Barthélemy|
Saint Helena|Saint Kitts and Nevis|Saint Lucia|Saint Martin|
Saint Pierre and Miquelon|Saint Vincent and the Grenadines|Samoa|San Marino|
São Tomé and Príncipe|Saudi Arabia|Senegal|Serbia|Seychelles|Sierra Leone|
Singapore|Sint Maarten|Slovakia|Slovenia|Solomon Islands|Somalia|South Africa|
South Georgia and the South Sandwich Islands|South Korea|South Sudan|Spain|
Sri Lanka|Sudan|Suriname|Svalbard and Jan Mayen|Sweden|Switzerland|Syria|
Taiwan|Tajikistan|Tanzania|Thailand|Timor-Leste|Togo|Tokelau|Tonga|
Trinidad and Tobago|Tunisia|Türkiye|Turkmenistan|Turks and Caicos Islands|
Tuvalu|Uganda|Ukraine|United Arab Emirates|United Kingdom|United States|
United States Minor Outlying Islands|Uruguay|U.S. Virgin Islands|Uzbekistan|
Vanuatu|Vatican City|Venezuela|Vietnam|Wallis and Futuna|Western Sahara|Yemen|
Zambia|Zimbabwe
""".replace("\n", "").split("|"))
_COUNTRY_BY_FOLDED = {c.casefold(): c for c in COUNTRIES}

_PLAIN_NUMBER = re.compile(r"\d+(\.\d+)?")
_MONEY = re.compile(r"\$?(\d{1,3}(,\d{3})+|\d+)(\.\d{1,2})?")


def parse_money(text: str) -> Decimal | None:
    """`$3,000.00`, `1500` or `1,500.50` as a Decimal; None if it isn't money."""
    if not _MONEY.fullmatch(text):
        return None
    return Decimal(text.replace("$", "").replace(",", ""))


def read_table(base: Path, name: str, errors: list[str]) -> Table | None:
    try:
        text = (base / name).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        errors.append(f"{name} — not found in {base}")
        return None
    return parse_table(name, text, errors)


def columns(table: Table, prefixes: list[str], errors: list[str]) -> dict[str, int] | None:
    """Look up several columns at once; None if any is missing."""
    found = {p: table.column(p, errors) for p in prefixes}
    return None if None in found.values() else found


# ---- config.txt -------------------------------------------------------------


@dataclass(frozen=True)
class FxRate:
    rate: Decimal  # AUD per one unit of the foreign currency
    as_at: date


@dataclass(frozen=True)
class Config:
    raw: dict  # the whole file, for the template's business/tax/payment blocks
    invoice_date: date
    invoice_date_set: bool  # True when [invoicing] invoice_date overrode today
    gst_registered: bool  # the switch: False leaves GST off new invoices
    gst_from: date | None  # the GST date of effect; needed while registered
    tax_set_aside: Decimal  # share of each invoice, ex GST, to put aside for tax
    super_rate: Decimal  # share of each invoice, ex GST, to move into super
    home_currency: str
    fx_source: str
    fx: dict[str, FxRate]
    number_prefix: str
    number_padding: int
    earlier_prefixes: tuple[str, ...]  # of numbers in the ledger from before number_prefix
    terms_days: int
    payment: dict[str, dict]  # currency -> its [payment.<CURRENCY>] block
    payment_note: str
    # Which rows' hours the invoice's work log shows; hourly rows always do.
    show_hours: dict[str, bool]  # billing type -> shown
    # The financial year's folder: the one the code folder sits in. Everything
    # the script keeps is found from it; there are no path settings.
    year_dir: Path

    def gst_on(self, day: date) -> bool:
        """Registered for GST on `day`: on or after the date of effect."""
        return self.gst_registered and self.gst_from is not None and day >= self.gst_from

    @property
    def invoices_dir(self) -> Path:
        return self.year_dir / "Invoices"

    @property
    def ledger_path(self) -> Path:
        return self.year_dir / "invoices_ledger.csv"

    @property
    def summary_path(self) -> Path:
        return self.year_dir / "summary.csv"


_KINDS = {
    "text": lambda v: isinstance(v, str),
    "true or false": lambda v: isinstance(v, bool),
    "a whole number": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "a number": lambda v: isinstance(v, (int, Decimal)) and not isinstance(v, bool),
    "a date like 2026-11-30, without quotes":
        lambda v: isinstance(v, date) and not isinstance(v, datetime),
    'a list in square brackets, like ["INV-"]':
        lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
}


# Every setting config.txt can hold, by section. In TOML a setting belongs to
# the [section] above it, so a line added at the bottom of the file lands in
# the last block. Unknown or misplaced settings are refused rather than
# ignored, because ignoring one silently falls back to a default.
SETTINGS = {
    "business": {"trading_name", "contact_name", "email", "phone", "address"},
    "tax": {"gst_registered", "gst_registered_from", "abn", "tax_set_aside", "super_rate"},
    "currency": {"home", "source"},
    "invoicing": {"invoice_date", "number_prefix", "number_padding", "earlier_prefixes",
                  "payment_terms_days", "show_fixed_price_hours", "show_week_rate_hours"},
    "payment": {"note"},
}
# Settings from earlier versions, refused with what to do instead rather than
# as unknown, since a config.txt carried over from last year will have them.
RETIRED = {
    ("tax", "turnover_threshold"): "is no longer used, since GST registration doesn't lapse. "
        "Delete that line.",
    ("tax", "turnover_warn_at"): "is no longer used, since GST registration doesn't lapse. "
        "Delete that line.",
}
CURRENCY_SETTINGS = {"rate", "as_at"}  # in each [currency.<CODE>]
PAYMENT_SETTINGS = {"account_name", "bsb", "account_number", "iban", "swift_bic",
                    "bank_name", "bank_address"}  # in each [payment.<CODE>]


def check_settings(raw: dict, errors: list[str]) -> None:
    belongs = {key: f"[{section}]" for section, keys in SETTINGS.items() for key in keys}
    belongs.update({key: "[currency.<CODE>]" for key in CURRENCY_SETTINGS})
    belongs.update({key: "[payment.<CODE>]" for key in PAYMENT_SETTINGS})

    def refuse(key: str, where: str) -> None:
        if key in belongs:
            errors.append(f"config.txt — {key} is {where}, but it belongs under {belongs[key]}. "
                          "A setting belongs to the [section] above it, so one added at the "
                          "end of the file lands in the last section.")
        else:
            errors.append(f"config.txt — {key} {where} is not a setting the script knows")

    if isinstance(raw.get("paths"), dict):
        errors.append("config.txt — [paths] is no longer used: invoices, the ledgers and "
                      "summary.csv live in the financial year's folder, the one the code "
                      "folder sits in. Delete the [paths] section.")
        raw = {k: v for k, v in raw.items() if k != "paths"}
    for (section, key), why in RETIRED.items():
        block = raw.get(section)
        if isinstance(block, dict) and key in block:
            errors.append(f"config.txt — {key} under [{section}] {why}")
            raw = {**raw, section: {k: v for k, v in block.items() if k != key}}
    for name, value in raw.items():
        if name not in SETTINGS:
            if isinstance(value, dict):
                errors.append(f"config.txt — [{name}] is not a section the script knows")
            else:
                refuse(name, "above the first [section]")
    for section, keys in SETTINGS.items():
        block = raw.get(section)
        if not isinstance(block, dict):
            continue
        for key, value in block.items():
            if section in ("currency", "payment") and isinstance(value, dict):
                allowed = CURRENCY_SETTINGS if section == "currency" else PAYMENT_SETTINGS
                for inner in value:
                    if inner not in allowed:
                        refuse(inner, f"under [{section}.{key}]")
            elif key not in keys:
                refuse(key, f"under [{section}]")


def load_config(base: Path, today: date, errors: list[str]) -> Config | None:
    """config.txt from the code folder `base`; the financial year's folder is its parent."""
    try:
        text = (base / "config.txt").read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        errors.append(f"config.txt — not found in {base}")
        return None
    try:
        # parse_float=Decimal keeps 0.1450 exact instead of a binary float.
        raw = tomllib.loads(text, parse_float=Decimal)
    except tomllib.TOMLDecodeError as exc:
        errors.append(f"config.txt — not valid TOML: {exc}")
        return None

    count_before = len(errors)
    check_settings(raw, errors)

    def setting(section: str, key: str, kind: str, required: bool = True):
        block = raw.get(section, {})
        if not isinstance(block, dict) or key not in block:
            if required:
                errors.append(f"config.txt — missing {key} under [{section}]")
            return None
        value = block[key]
        if not _KINDS[kind](value):
            errors.append(f"config.txt — {key} under [{section}] must be {kind}")
            return None
        return value

    for key in ("trading_name", "address", "email"):
        setting("business", key, "text")

    # The switch decides whether new invoices carry GST. The date stays beside
    # it, so invoices from before it never do and the BAS knows where to start.
    gst_registered = setting("tax", "gst_registered", "true or false")
    gst_from = setting("tax", "gst_registered_from", "a date like 2026-11-30, without quotes",
                       required=bool(gst_registered))
    if gst_registered:
        setting("tax", "abn", "text")
    shares = {key: setting("tax", key, "a number") for key in ("tax_set_aside", "super_rate")}
    for key, share in shares.items():
        if share is not None and not 0 <= share < 1:
            errors.append(f"config.txt — {key} under [tax] must be a share like 0.3, "
                          "from 0 up to 1")

    home = setting("currency", "home", "text")
    source = setting("currency", "source", "text")
    fx = {}
    for code, block in raw.get("currency", {}).items():
        if not isinstance(block, dict):
            continue  # home and source, checked above
        rate, as_at = block.get("rate"), block.get("as_at")
        if not _KINDS["a number"](rate) or rate <= 0:
            errors.append(f"config.txt — rate under [currency.{code}] must be a number above 0")
        elif not _KINDS["a date like 2026-11-30, without quotes"](as_at):
            errors.append(
                f"config.txt — as_at under [currency.{code}] must be a date like 2026-11-30, without quotes"
            )
        else:
            fx[code.upper()] = FxRate(Decimal(rate), as_at)

    prefix = setting("invoicing", "number_prefix", "text")
    padding = setting("invoicing", "number_padding", "a whole number")
    if padding is not None and padding < 1:
        errors.append("config.txt — number_padding under [invoicing] must be 1 or more")
    earlier = setting("invoicing", "earlier_prefixes", 'a list in square brackets, like ["INV-"]',
                      required=False)
    terms = setting("invoicing", "payment_terms_days", "a whole number")
    if terms is not None and terms < 0:
        errors.append("config.txt — payment_terms_days under [invoicing] can't be negative")
    override = setting(
        "invoicing", "invoice_date", "a date like 2026-11-30, without quotes", required=False
    )
    # Optional, so a config.txt from before these settings keeps working.
    # Defaults: a fixed price buys a deliverable, so its hours stay internal;
    # a booked week is time, so its hours show.
    show_fixed = setting("invoicing", "show_fixed_price_hours", "true or false", required=False)
    show_week = setting("invoicing", "show_week_rate_hours", "true or false", required=False)

    payment = raw.get("payment", {})
    if not isinstance(payment, dict):
        payment = {}
    note = setting("payment", "note", "text", required=False) or ""
    blocks = {code.upper(): block for code, block in payment.items() if isinstance(block, dict)}

    if len(errors) > count_before:
        return None
    return Config(
        raw=raw,
        invoice_date=override or today,
        invoice_date_set=override is not None,
        gst_registered=gst_registered,
        gst_from=gst_from,
        tax_set_aside=Decimal(shares["tax_set_aside"]),
        super_rate=Decimal(shares["super_rate"]),
        home_currency=home.upper(),
        fx_source=source,
        fx=fx,
        number_prefix=prefix,
        number_padding=padding,
        earlier_prefixes=tuple(earlier or ()),
        terms_days=terms,
        payment=blocks,
        payment_note=note,
        show_hours={"": True,
                    "week rate": True if show_week is None else show_week,
                    "fixed price": False if show_fixed is None else show_fixed},
        year_dir=base.parent,
    )


# ---- clients.txt ------------------------------------------------------------


@dataclass(frozen=True)
class Client:
    name: str
    care_of: str
    address: str
    country: str  # spelled as in COUNTRIES
    email: str
    reference: str
    tier: str  # one of TIERS
    currency: str  # uppercased ISO 4217 code
    projects: tuple[str, ...]
    line: str

    @property
    def gst_treatment(self) -> str:
        return "domestic" if self.country == HOME_COUNTRY else "export"


def load_clients(base: Path, currencies: set[str] | None, errors: list[str]) -> list[Client]:
    """`currencies` is every currency config.txt knows; None skips that check."""
    table = read_table(base, "clients.txt", errors)
    if table is None:
        return []
    col = columns(table, ["Client", "Care of", "Address", "Email", "Remarks",
                          "Tier", "Currency", "Active Projects"], errors)
    if col is None:
        return []

    clients = []
    for row in table.rows:
        cell = lambda name: row.cells[col[name]]
        problems_before = len(errors)

        name = cell("Client")
        if not name:
            errors.append(row_error("clients.txt", "empty Client", row.line))

        tier = cell("Tier").casefold()
        if tier not in TIERS:
            errors.append(row_error("clients.txt", f'unknown Tier value "{cell("Tier")}"',
                                    row.line, ", ".join(TIERS)))

        currency = cell("Currency").upper()
        if currencies is not None and currency not in currencies:
            errors.append(row_error(
                "clients.txt", f'unknown Currency value "{cell("Currency")}"', row.line,
                ", ".join(sorted(currencies)) + " (the currencies in config.txt)",
            ))

        address = cell("Address")
        typed_country = address.rsplit(",", 1)[-1].strip()
        country = _COUNTRY_BY_FOLDED.get(typed_country.casefold())
        if country is None:
            errors.append(row_error(
                "clients.txt", f'unknown country "{typed_country}" at the end of Address',
                row.line, "an address ending with a country name after its last comma, "
                "e.g. Australia, Sweden, United Kingdom, United States",
            ))

        if len(errors) == problems_before:
            projects = tuple(p.strip() for p in cell("Active Projects").split(",") if p.strip())
            clients.append(Client(name, cell("Care of"), address, country, cell("Email"),
                                  cell("Remarks"), tier, currency, projects, row.line))

    # Neither duplicate can be resolved by guessing which row is meant.
    by_name: dict[str, list[Client]] = {}
    for c in clients:
        by_name.setdefault(c.name.casefold(), []).append(c)
    for same in by_name.values():
        if len(same) > 1:
            errors.append(row_error("clients.txt", f'client "{same[0].name}" is listed twice',
                                    "\n  ".join(c.line for c in same)))

    by_project: dict[str, list[Client]] = {}
    for c in clients:
        for p in c.projects:
            by_project.setdefault(p.casefold(), []).append(c)
    for project, owners in by_project.items():
        if len({c.name.casefold() for c in owners}) > 1:
            shown = next(p for p in owners[0].projects if p.casefold() == project)
            errors.append(row_error(
                "clients.txt", f'project "{shown}" is listed under more than one client',
                "\n  ".join(c.line for c in owners),
            ))
    return clients


# ---- rates.txt --------------------------------------------------------------

UNITS = ("hour", "day", "week")


@dataclass(frozen=True)
class RateCard:
    block_hours: dict[str, Decimal]  # unit -> hours in one block: 1, 8, 40
    rates: dict[str, dict[str, Decimal]]  # tier -> unit -> AUD
    # What the rate card PDFs print, as written in rates.txt: the headers, each
    # tier's name and discount, and the explanatory rows as (heading, text).
    headers: dict[str, str]  # "tier", "discount", and each unit -> header text
    shown: dict[str, tuple[str, str]]  # tier -> (name as written, discount)
    notes: tuple[tuple[str, str], ...]


def load_rates(base: Path, errors: list[str]) -> RateCard | None:
    table = read_table(base, "rates.txt", errors)
    if table is None:
        return None
    col = columns(table, ["Tier", "Hour", "Day", "Week"], errors)
    if col is None:
        return None

    # The block size is read from the header — the 8 in "Day (8 hr)" — so the
    # rate card clients read and the rule the script applies can't drift apart.
    block_hours = {"hour": Decimal(1)}
    for unit in ("day", "week"):
        header = table.header[col[unit.title()]]
        number = re.search(r"\d+(\.\d+)?", header)
        if number is None:
            errors.append(row_error("rates.txt", f'the "{header}" header has no number of hours, '
                                    f'e.g. "{unit.title()} (8 hr)"', table.line))
        else:
            block_hours[unit] = Decimal(number.group())

    # The Discount column is display only, so it is optional.
    discount = next((i for i, h in enumerate(table.header)
                     if h.casefold().startswith("discount")), None)
    headers = {"tier": table.header[col["Tier"]],
               "discount": "" if discount is None else table.header[discount],
               **{u: table.header[col[u.title()]] for u in UNITS}}

    rates: dict[str, dict[str, Decimal]] = {}
    shown: dict[str, tuple[str, str]] = {}
    notes = []
    for row in table.rows:
        figures = {u: parse_money(row.cells[col[u.title()]]) for u in UNITS}
        if all(f is None for f in figures.values()):
            # An explanatory row, like "How it's charged": its first cell is
            # the heading, the rest is text for clients, in whichever columns.
            heading = row.cells[col["Tier"]].replace("**", "").strip()
            text = " ".join(c for i, c in enumerate(row.cells) if i != col["Tier"] and c)
            if heading or text:
                notes.append((heading, text))
            continue
        if any(f is None for f in figures.values()):
            errors.append(row_error("rates.txt", "a rate in this row is not a dollar figure",
                                    row.line, "figures like $120.00 or $3,000.00 in every rate column"))
            continue
        typed = row.cells[col["Tier"]]
        tier = typed.casefold()
        if tier not in TIERS:
            errors.append(row_error("rates.txt", f'unknown Tier value "{typed}"', row.line,
                                    ", ".join(TIERS)))
        elif tier in rates:
            errors.append(row_error("rates.txt", f'tier "{typed}" is listed twice', row.line))
        elif any(f <= 0 for f in figures.values()):
            errors.append(row_error("rates.txt", "a rate must be more than zero", row.line))
        else:
            rates[tier] = figures
            shown[tier] = (typed, "" if discount is None else row.cells[discount])

    if len(block_hours) < len(UNITS):
        return None
    return RateCard(block_hours, rates, headers, shown, tuple(notes))


# ---- timesheet.txt ----------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    date: date
    hours: Decimal
    task: str
    project: str
    billing: str  # one of BILLING_TYPES
    tag: str  # names the booked week or the fixed-price agreement; empty when hourly
    amount: Decimal | None  # a fixed-price charge, or a week's custom price
    line: str
    date_text: str = ""  # as pasted, when it was a relative date like "Last Thursday"


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def notion_relative_date(text: str, pasted: date) -> date | str:
    """A date Notion still shows relatively, as of the day it was pasted.

    For about a week Notion shows a date as "Yesterday" or "Last Thursday"
    instead of the date itself, and pastes it that way. Past forms become a
    date; a future form ("Tomorrow", "Next Friday", "Friday") or anything else
    comes back as the reason it can't be used.
    """
    words = text.lstrip("@").strip().casefold().split()
    if words == ["today"]:
        return pasted
    if words == ["yesterday"]:
        return pasted - timedelta(days=1)
    if len(words) == 2 and words[0] == "last" and words[1] in WEEKDAYS:
        back = (pasted.weekday() - WEEKDAYS.index(words[1])) % 7 or 7  # 1 to 7 days
        return pasted - timedelta(days=back)
    if (words == ["tomorrow"] or (len(words) == 1 and words[0] in WEEKDAYS)
            or (len(words) == 2 and words[0] in ("next", "this") and words[1] in WEEKDAYS)):
        return "is a future date in Notion's words; work can't be dated in the future"
    return "is not a date"


def load_timesheet(base: Path, errors: list[str]) -> tuple[list[Entry], str, date | None]:
    """The rows, the header row as pasted (to write unsent rows back out), and
    the day relative dates were read as of, if any were used."""
    table = read_table(base, "timesheet.txt", errors)
    if table is None:
        return [], "", None
    col = columns(table, ["Date", "Hours", "Task", "Project", "Billing type", "Week rate tag",
                          "Amount"], errors)
    if col is None:
        return [], table.line, None
    # Relative dates are as of the day the table was copied out of Notion,
    # which is the day timesheet.txt was saved, not necessarily today.
    pasted = date.fromtimestamp((base / "timesheet.txt").stat().st_mtime)
    relative_used = False

    def bad(problem: str, row: Row, allowed: str | None = None):
        errors.append(row_error("timesheet.txt", problem, row.line, allowed))

    entries = []
    for row in table.rows:
        cell = lambda name: row.cells[col[name]]
        problems_before = len(errors)

        typed_date, date_text = cell("Date").lstrip("@").strip(), ""
        try:
            day = datetime.strptime(typed_date, "%B %d, %Y").date()
        except ValueError:
            day = notion_relative_date(typed_date, pasted)
            if isinstance(day, str):
                bad(f'Date "{cell("Date")}" {day}', row,
                    "dates like November 2, 2026, or Notion's Today, Yesterday or "
                    "Last Thursday from the last week")
                day = None
            else:
                date_text, relative_used = cell("Date"), True

        billing = cell("Billing type").casefold()
        hours = None
        if not cell("Hours") and billing == "fixed price":
            # A payment or a purchase with no hours of its own. Elsewhere an
            # empty Hours is refused: on an hourly row it would undercharge.
            hours = Decimal(0)
        elif not _PLAIN_NUMBER.fullmatch(cell("Hours")):
            bad(f'Hours "{cell("Hours")}" is not a number', row,
                "hours like 3, 1.25 or 0; empty only on a fixed-price row")
        elif (Decimal(cell("Hours")) * 4) % 1:
            bad(f'Hours "{cell("Hours")}" is not on the quarter hour', row,
                "whole multiples of 0.25, like 1, 1.25, 1.5 or 1.75")
        else:
            hours = Decimal(cell("Hours"))

        if not cell("Task"):
            bad("empty Task", row)
        if not cell("Project"):
            bad("empty Project", row)

        tag, typed_amount = cell("Week rate tag"), cell("Amount")
        amount = None
        if billing not in BILLING_TYPES:
            bad(f'unknown Billing type value "{cell("Billing type")}"', row,
                "empty, week rate, fixed price")
        elif not billing:
            if tag:
                bad(f'tag "{tag}" is filled in but Billing type is empty', row,
                    "no tag on an hourly row")
            if typed_amount:
                bad(f'Amount "{typed_amount}" is filled in but Billing type is empty', row,
                    "no amount on an hourly row")
        else:
            # The tag prints on the invoice, so every week and fixed-price row has one.
            # A number where a tag belongs is refused, not reinterpreted.
            if not tag:
                bad(f"{billing} row has no tag", row,
                    "a tag naming the booked week or the agreement")
            elif parse_money(tag) is not None:
                bad(f'tag "{tag}" is a number', row,
                    "a tag naming the booked week or the agreement, e.g. Lantern build "
                    "week — agreed 14 Oct. Amounts go in the Amount column.")
            # On a fixed-price row an amount is a charge. On a week rate row it is
            # that week's custom price, used instead of the rate card's.
            if typed_amount:
                amount = parse_money(typed_amount)
                if amount is None or amount <= 0:
                    bad(f'Amount "{typed_amount}" is not an amount', row,
                        "empty, or an amount like 1500 or 1,500.00")

        if len(errors) == problems_before:
            entries.append(Entry(day, hours, cell("Task"), cell("Project"), billing, tag,
                                 amount, row.line, date_text))
    return entries, table.line, pasted if relative_used else None


# ---- invoices_ledger.csv ----------------------------------------------------
# Written by the script, apart from the opening rows entered by hand, so its
# errors name a line number: unlike a Notion paste, the line is the thing to fix.


@dataclass(frozen=True)
class LedgerWork:
    invoice_no: str
    client: str
    date: date
    hours: Decimal
    task: str
    project: str
    billing_type: str
    tag: str  # the row's week or fixed-price tag, kept in the description column


@dataclass(frozen=True)
class LedgerCharge:
    invoice_no: str
    invoice_date: date
    client: str
    unit: str
    description: str
    amount_aud: Decimal
    currency: str
    amount: Decimal  # in `currency`, as invoiced
    period: str  # YYYY-MM; may be empty on an opening row entered by hand
    gst: Decimal  # in `currency`; 0 where none was charged
    gst_aud: Decimal
    carried: bool = False  # copied from last year's ledger, still unpaid at its end


@dataclass(frozen=True)
class Ledger:
    work: tuple[LedgerWork, ...]
    charges: tuple[LedgerCharge, ...]
    raw: bytes | None  # the file exactly as read; None before the first commit
    # From the payment and set_aside rows: the latest row for an invoice is its
    # current value, and a payment row with no date takes the paid date back.
    paid: dict[str, date] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)


def parse_ledger(raw: bytes, errors: list[str]) -> Ledger:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        errors.append("invoices_ledger.csv — not UTF-8 text. Save it from Numbers as CSV "
                      "(UTF-8).")
        return Ledger((), (), raw)
    reader = csv.reader(io.StringIO(text, newline=""))
    header = next(reader, None)
    if header != LEDGER_COLUMNS:
        errors.append("invoices_ledger.csv — the header row doesn't match the columns the script "
                      "writes:\n  " + ",".join(LEDGER_COLUMNS))
        return Ledger((), (), raw)
    work, charges = [], []
    paid: dict[str, date] = {}
    notes: dict[str, str] = {}
    for cells in reader:
        line = reader.line_num
        if not any(cells):
            continue
        if len(cells) != len(LEDGER_COLUMNS):
            errors.append(f"invoices_ledger.csv — line {line}: has {len(cells)} fields, "
                          f"expected {len(LEDGER_COLUMNS)}")
            continue
        row = dict(zip(LEDGER_COLUMNS, cells))
        try:
            if row["row_type"] == "work":
                work.append(LedgerWork(row["invoice_no"], row["client"],
                                       date.fromisoformat(row["date"]),
                                       Decimal(row["hours"]), row["task"], row["project"],
                                       row["billing_type"].casefold(), row["description"]))
            elif row["row_type"] in ("charge", "carried"):
                gst = Decimal(row["gst_amount"] or 0)
                charges.append(LedgerCharge(row["invoice_no"],
                                            date.fromisoformat(row["invoice_date"]),
                                            row["client"], row["unit"], row["description"],
                                            Decimal(row["amount_aud"]),
                                            row["currency"].upper(), Decimal(row["amount"]),
                                            row["period"], gst,
                                            cents(gst * Decimal(row["fx_rate"] or 1)),
                                            carried=row["row_type"] == "carried"))
            elif row["row_type"] == "payment":
                if row["date"]:
                    paid[row["invoice_no"]] = date.fromisoformat(row["date"])
                else:
                    paid.pop(row["invoice_no"], None)
            elif row["row_type"] == "set_aside":
                notes[row["invoice_no"]] = row["description"]
            else:
                errors.append(f'invoices_ledger.csv — line {line}: row_type "{row["row_type"]}" '
                              "is not work, charge, carried, payment or set_aside")
        except (ValueError, InvalidOperation):
            errors.append(f"invoices_ledger.csv — line {line}: a date isn't YYYY-MM-DD or a "
                          f"number isn't a number\n  {','.join(cells)}")
    return Ledger(tuple(work), tuple(charges), raw, paid, notes)


def load_ledger(base: Path, config: Config, errors: list[str]) -> Ledger:
    """invoices_ledger.csv, in the financial year's folder, so each year keeps its own."""
    # Files left where earlier versions kept them. Reading none would restart
    # the numbering, and the summary's paid dates would never be found.
    for old in (base / "ledger.csv", config.invoices_dir / "ledger.csv",
                config.year_dir / "ledger.csv"):
        if old.exists():
            errors.append(f"invoices_ledger.csv — found in {old.parent}. The ledger is now "
                          f"invoices_ledger.csv in {config.year_dir}: rename it and move it "
                          "there.")
    old = config.invoices_dir / "summary.csv"
    if old.exists():
        errors.append(f"summary.csv — found in {old.parent}. It now lives in "
                      f"{config.year_dir}: move it there.")
    try:
        raw = config.ledger_path.read_bytes()
    except FileNotFoundError:
        return Ledger((), (), None)  # first run: created on the first commit
    return parse_ledger(raw, errors)


def previous_year_dir(year_dir: Path) -> Path | None:
    """The folder beside this one named with both years one lower: FY26-27 for FY27-28."""
    found = list(re.finditer(r"(\d{2})-(\d{2})", year_dir.name))
    if not found:
        return None
    m = found[-1]
    years = f"{(int(m[1]) - 1) % 100:02d}-{(int(m[2]) - 1) % 100:02d}"
    return year_dir.with_name(year_dir.name[:m.start()] + years + year_dir.name[m.end():])


def carry_forward(config: Config, errors: list[str]) -> tuple[str | None, list[list[str]]]:
    """Last year's unpaid invoices, as the first rows of this year's new ledger.

    Their charge rows are copied as they were with row_type `carried`, and
    each one's latest set aside note goes with it. Their payments are then
    recorded this year, so a cash-basis BAS finds them in the quarter they're
    paid. Read once, when this year has no ledger yet; an old year's folder
    is otherwise never needed.
    """
    folder = previous_year_dir(config.year_dir)
    if folder is None or not (folder / "invoices_ledger.csv").exists():
        return None, []
    raw = (folder / "invoices_ledger.csv").read_bytes()
    found: list[str] = []
    last = parse_ledger(raw, found)
    if found:
        errors += [f"{folder.name}/{e}" for e in found]
        return None, []
    unpaid = {c.invoice_no for c in last.charges} - set(last.paid)
    clients = {c.invoice_no: c.client for c in last.charges}
    rows = [["carried", *cells[1:]]
            for cells in list(csv.reader(io.StringIO(raw.decode("utf-8"), newline="")))[1:]
            if len(cells) == len(LEDGER_COLUMNS) and cells[0] in ("charge", "carried")
            and cells[1] in unpaid]
    for number in sorted(unpaid & set(last.notes)):
        row = dict.fromkeys(LEDGER_COLUMNS, "")
        row.update(row_type="set_aside", invoice_no=number, client=clients[number],
                   description=last.notes[number])
        rows.append([row[k] for k in LEDGER_COLUMNS])
    return folder.name, rows


def last_years_invoices(config: Config) -> tuple[LedgerCharge, ...] | None:
    """Last year's charges, for the summary's last 12 months, which cross the
    turn of the year. Read only; None if last year's folder or ledger isn't
    there or can't be read. Its carried rows are left out: they're copies."""
    folder = previous_year_dir(config.year_dir)
    path = folder / "invoices_ledger.csv" if folder is not None else None
    if path is None or not path.exists():
        return None
    found: list[str] = []
    last = parse_ledger(path.read_bytes(), found)
    return None if found else tuple(c for c in last.charges if not c.carried)


# ---- summary.csv: what you type into it -------------------------------------

# The two columns typed into summary.csv, found by header ignoring capitals and
# written in capitals so they stand out as the ones to type in.
PAID_ON = "paid on"
SET_ASIDE = "set aside"  # free text; a note starting "done" means all moved
NOT_PAID = "not paid"  # typed as PAID ON to take back a paid date
INVOICE_NO = "invoice no."  # the column the typed values are matched by
NOTHING = "-"  # written where a Total row has no value; read as empty


@dataclass(frozen=True)
class Change:
    """A value typed into summary.csv that the ledger doesn't have yet."""
    number: str
    column: str  # PAID_ON or SET_ASIDE
    old: str  # as recorded; "" when nothing is
    new: str  # as typed; "" for a paid date taken back


def load_marks(path: Path, errors: list[str]
               ) -> tuple[dict[str, date | None], dict[str, str], bytes | None]:
    """The PAID ON dates and SET ASIDE notes typed into summary.csv, and the file.

    Both are by invoice number; a paid date of None is "not paid". What
    differs from the ledger is recorded in it on commit (see typed_changes);
    nothing else typed in the summary is kept. Columns are found by their
    header, ignoring capitals, so rows sorted in an editor still match up, and
    a summary from before a column existed reads as nothing typed in it.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, {}, None
    try:
        text = raw.decode("utf-8-sig")  # an editor may add a byte-order mark
    except UnicodeDecodeError:
        errors.append("summary.csv — not UTF-8 text. Save it as CSV (UTF-8).")
        return {}, {}, raw
    reader = csv.reader(io.StringIO(text, newline=""))
    header = [h.strip().casefold() for h in next(reader, [])]
    columns = {name: header.index(name) for name in (PAID_ON, SET_ASIDE) if name in header}
    if not columns:
        return {}, {}, raw
    # "invoice" is the name in summaries from before "invoice no.".
    named = [name for name in (INVOICE_NO, "invoice") if name in header]
    if not named:
        errors.append(f'summary.csv — the "{INVOICE_NO}" column is missing, so what you '
                      "typed can't be matched to invoices. Put the header row back.")
        return {}, {}, raw
    at = header.index(named[0])

    def cell(cells: list[str], col: int) -> str:
        """A cell's text; a lone dash, as on the Total rows, is nothing."""
        value = cells[col].strip() if col < len(cells) else ""
        return "" if value == NOTHING else value

    paid: dict[str, date | None] = {}
    notes: dict[str, str] = {}
    for cells in reader:
        line = reader.line_num
        number = cell(cells, at)
        for name, col in columns.items():
            value = cell(cells, col)
            if not value:
                continue
            if not number:
                # Rows without one are rebuilt, so this would be lost.
                errors.append(f'summary.csv — line {line}: {name} "{value}" is in a row with '
                              "no invoice number. Put it on the invoice's own row.")
                continue
            if name == SET_ASIDE:
                if number in notes:
                    errors.append(f"summary.csv — line {line}: {number} has a set aside note "
                                  "twice. Keep one.")
                else:
                    notes[number] = value
                continue
            try:
                if value.casefold() == NOT_PAID:
                    day = None
                elif not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError
                else:
                    day = date.fromisoformat(value)
            except ValueError:
                errors.append(f'summary.csv — line {line}: paid on "{value}" for {number} '
                              f'isn\'t a date like 2026-11-12, or "{NOT_PAID}"')
                continue
            if number in paid:
                errors.append(f"summary.csv — line {line}: {number} has a paid on date twice. "
                              "Keep one.")
                continue
            paid[number] = day
    return paid, notes, raw


def typed_changes(ledger: Ledger, paid: dict[str, date | None],
                  notes: dict[str, str]) -> list[Change]:
    """What was typed into summary.csv that the ledger doesn't already say.

    A blank cell never appears here, so a stale copy of the summary can't
    take back a recorded date or note: only "not paid" takes a date back.
    """
    changes = []
    for number, day in sorted(paid.items()):
        recorded = ledger.paid.get(number)
        if day != recorded:
            changes.append(Change(number, PAID_ON, recorded.isoformat() if recorded else "",
                                  day.isoformat() if day else ""))
    for number, note in sorted(notes.items()):
        if note != ledger.notes.get(number, ""):
            changes.append(Change(number, SET_ASIDE, ledger.notes.get(number, ""), note))
    return changes


def set_aside_done(note: str) -> bool:
    """A set aside note starting "done", in any capitals, means it's all moved."""
    return note.strip().casefold().startswith("done")


# ---- All inputs -------------------------------------------------------------


@dataclass(frozen=True)
class Inputs:
    config: Config
    clients: tuple[Client, ...]
    rates: RateCard
    entries: tuple[Entry, ...]
    ledger: Ledger
    timesheet_header: str  # as pasted, for timesheet_not_sent.txt
    relative_as_of: date | None = None  # set when Notion's relative dates were read
    # Paid dates and set aside notes as they will be after this commit: the
    # ledger's, with the changes typed into summary.csv applied.
    paid: dict[str, date] = field(default_factory=dict)
    summary_raw: bytes | None = None  # summary.csv as read, to catch edits mid-run
    set_aside: dict[str, str] = field(default_factory=dict)
    changes: tuple[Change, ...] = ()  # typed into summary.csv, recorded on commit
    # Last year's unpaid invoices, when this year has no ledger yet: the year
    # folder's name and the rows commit writes first. Already in `ledger`.
    carried_from: str | None = None
    carried: tuple[list[str], ...] = ()
    # Last year's invoices, read only for the summary's last 12 months; None
    # when last year's folder isn't beside this one or its ledger can't be read.
    last_year: tuple[LedgerCharge, ...] | None = None


def load_inputs(base: Path, today: date, errors: list[str]) -> Inputs | None:
    """Read and type-check every input file, collecting every problem.

    Returns None if anything failed. Checks that compare one file with another
    run only on inputs that loaded cleanly, so a bad row can't set off a
    chain of misleading follow-on errors.
    """
    config = load_config(base, today, errors)
    currencies = {config.home_currency, *config.fx} if config else None
    clients = load_clients(base, currencies, errors)
    rates = load_rates(base, errors)
    entries, header, relative_as_of = load_timesheet(base, errors)
    ledger = load_ledger(base, config, errors) if config else None
    carried_from, carried = None, []
    if ledger is not None and ledger.raw is None:
        carried_from, carried = carry_forward(config, errors)
        if carried:
            # As if already written, so the summary, the reminders and the
            # numbering see them; raw stays None, as nothing is on disk yet.
            found: list[str] = []
            ledger = replace(parse_ledger(csv_text([LEDGER_COLUMNS, *carried]).encode(), found),
                             raw=None)
    typed_paid, typed_notes, summary_raw = (load_marks(config.summary_path, errors) if config
                                            else ({}, {}, None))
    if errors:
        return None
    changes = typed_changes(ledger, typed_paid, typed_notes)
    paid, notes = dict(ledger.paid), dict(ledger.notes)
    for c in changes:
        if c.column == SET_ASIDE:
            notes[c.number] = c.new
        elif c.new:
            paid[c.number] = date.fromisoformat(c.new)
        else:
            paid.pop(c.number, None)
    return Inputs(config, tuple(clients), rates, tuple(entries), ledger, header, relative_as_of,
                  paid=paid, summary_raw=summary_raw, set_aside=notes, changes=tuple(changes),
                  carried_from=carried_from if carried else None, carried=tuple(carried),
                  last_year=last_years_invoices(config))


# ---- Cross-file checks ------------------------------------------------------


def _same_tag(tag: str) -> str:
    return " ".join(tag.split()).casefold()


def validate(inputs: Inputs, errors: list[str]) -> None:
    """The checks that compare one file with another. Every failure is an error.

    Settings that only matter for an invoice (rates, payment details, the
    exchange rate) are checked for the clients being billed, so a client with
    nothing in this timesheet can't stop the run.
    """
    config, ledger = inputs.config, inputs.ledger
    owner = {p: c for c in inputs.clients for p in c.projects}

    # Unknown project. A dropped row means undercharging, which nobody sees.
    billed: list[tuple[Entry, Client]] = []
    for e in inputs.entries:
        client = owner.get(e.project)
        if client is None:
            errors.append(row_error(
                "timesheet.txt", f'unknown Project value "{e.project}"', e.line,
                ", ".join(sorted(owner)) + " (the Active Projects in clients.txt)",
            ))
        else:
            billed.append((e, client))

    # Work after the invoice date: usually a mistyped date, or an invoice_date
    # override left in config.txt from last month.
    source = " (set by invoice_date in config.txt)" if config.invoice_date_set else ""
    for e in inputs.entries:
        if e.date > config.invoice_date:
            errors.append(row_error(
                "timesheet.txt",
                f"dated after the invoice date, {config.invoice_date.isoformat()}{source}",
                e.line,
            ))

    # Duplicate lines. Pasting loses Notion's page IDs, so this compares content;
    # two genuinely separate entries trip it only if their Task text is identical.
    retell = "If these really are separate pieces of work, make their Task text differ in Notion."
    already = {}
    for w in ledger.work:
        already.setdefault((w.date, w.project, w.hours, w.task), w.invoice_no)
    batch: dict[tuple, list[Entry]] = {}
    for e in inputs.entries:
        key = (e.date, e.project, e.hours, e.task)
        batch.setdefault(key, []).append(e)
        if key in already:
            where = (f"billed, on {already[key]}" if already[key]
                     else "logged, as fixed-price work with nothing charged that month")
            errors.append(row_error(
                "timesheet.txt", f"this line may already be {where}", e.line,
            ) + f"\n  {retell}")
    for same in batch.values():
        if len(same) > 1:
            errors.append(row_error(
                "timesheet.txt", "the same line appears more than once",
                "\n  ".join(e.line for e in same),
            ) + f"\n  {retell}")

    # Week tags. Every row with one tag becomes one week charge, so the tag has
    # to belong to one client and must not have been billed. A week may cross a
    # month end: compute charges it in the month it ends.
    weeks: dict[str, list[tuple[Entry, Client]]] = {}
    for e, client in billed:
        if e.billing == "week rate":
            weeks.setdefault(e.tag, []).append((e, client))
    # Week tags are kept on work rows. Ledgers written before that kept the tag
    # as the week charge's description, so those are read too.
    billed_tags = {_same_tag(ch.description): ch.invoice_no
                   for ch in ledger.charges if ch.unit == "week"}
    billed_tags.update({_same_tag(w.tag): w.invoice_no for w in ledger.work
                        if w.billing_type == "week rate" and w.tag})
    spellings: dict[str, list[str]] = {}
    for tag, rows in weeks.items():
        lines = "\n  ".join(e.line for e, _ in rows)
        if len({c.name for _, c in rows}) > 1:
            errors.append(row_error(
                "timesheet.txt", f'week rate tag "{tag}" is on projects of more than one client',
                lines,
            ))
        if len({e.amount for e, _ in rows if e.amount is not None}) > 1:
            errors.append(row_error(
                "timesheet.txt", f'week rate tag "{tag}" has different Amounts on its rows',
                lines, "one custom price for the week, on one row or the same on every row",
            ))
        if _same_tag(tag) in billed_tags:
            errors.append(row_error(
                "timesheet.txt",
                f'week rate tag "{tag}" was already billed, on {billed_tags[_same_tag(tag)]}',
                lines, "a new tag for each booked week",
            ))
        spellings.setdefault(_same_tag(tag), []).append(tag)
    for variants in spellings.values():
        if len(variants) > 1:
            # Two spellings would bill two weeks for what is surely one.
            errors.append(
                "timesheet.txt — week rate tags differ only in capitals or spacing: "
                + ", ".join(f'"{v}"' for v in variants)
                + "\n  Make every row of one booked week carry exactly the same tag."
            )

    # New numbers continue from the highest with number_prefix, so every number
    # has to be readable as a prefix + digits: number_prefix, or one named in
    # earlier_prefixes, whose numbers are kept as they were sent. Anything else
    # is a typo the numbering would otherwise skip over.
    prefix = config.number_prefix
    # Carried invoices keep last year's numbers, which never count here.
    own = (*ledger.work, *(c for c in ledger.charges if not c.carried))
    odd = sorted({n for n in (r.invoice_no for r in own)
                  if n and all(sequence_of(n, p) is None
                               for p in (prefix, *config.earlier_prefixes))})
    # A paid on date for an invoice that doesn't exist, or one that can't be
    # right, would quietly skew what's owed and what to put aside.
    issued = {c.invoice_no: c.invoice_date for c in ledger.charges}
    for number, day in sorted(inputs.paid.items()):
        if number not in issued:
            errors.append(f"summary.csv — paid on {day.isoformat()} for {number}, which isn't "
                          "in invoices_ledger.csv. Check the invoice number.")
        elif day < issued[number]:
            errors.append(f"summary.csv — {number} is paid on {day.isoformat()}, before it "
                          f"was issued on {issued[number].isoformat()}")
        elif day > config.invoice_date:
            errors.append(f"summary.csv — {number} is paid on {day.isoformat()}, after this "
                          f"run's invoice date ({config.invoice_date.isoformat()})")
    for number in sorted(set(inputs.set_aside) - set(issued)):
        errors.append(f"summary.csv — a set aside note for {number}, which isn't in "
                      "invoices_ledger.csv. Check the invoice number.")

    for number in odd:
        hint = ("" if number.startswith(prefix) else
                ". If it is from an earlier numbering, add that prefix to earlier_prefixes "
                "under [invoicing] in config.txt")
        errors.append(f'invoices_ledger.csv — invoice number "{number}" is not number_prefix '
                      f'"{prefix}" followed by digits{hint}')

    # Per billed client: a rate for its tier, a way to pay, and today's rate.
    clients = sorted({c.name: c for _, c in billed}.values(), key=lambda c: c.name)
    for c in clients:
        if c.tier not in inputs.rates.rates:
            errors.append(f'rates.txt — no rates for tier "{c.tier}", used by {c.name}')
    by_currency: dict[str, list[str]] = {}
    for c in clients:
        by_currency.setdefault(c.currency, []).append(c.name)
    for currency, names in sorted(by_currency.items()):
        who = ", ".join(names)
        if currency not in config.payment:
            errors.append(f"config.txt — no [payment.{currency}] block, so there is no way "
                          f"to pay the invoice for {who}")
        if currency != config.home_currency:
            fx = config.fx[currency]
            if fx.as_at != config.invoice_date:
                errors.append(
                    f"config.txt — as_at under [currency.{currency}] is {fx.as_at.isoformat()} "
                    f"but the invoice date is {config.invoice_date.isoformat()}{source}. "
                    f"Update rate and as_at to that day's rate (needed for {who})."
                )


def check_inputs(base: Path, today: date, errors: list[str]) -> Inputs | None:
    """Load everything, then compare the files with each other. None on any error."""
    for name in TEMPLATE_FILES:
        if not (base / name).is_file():
            errors.append(f"{name} — not found in {base}. Copy the template/ folder in "
                          "beside bookkeeping.py.")
    inputs = load_inputs(base, today, errors)
    if inputs is None or errors:
        return None
    validate(inputs, errors)
    return None if errors else inputs


# ---- Charges ----------------------------------------------------------------

GST_RATE = Decimal("0.10")  # unchanged since GST began in 2000
CENT = Decimal("0.01")
_LINE_ORDER = {"week": 0, "day": 1, "hour": 2, "fixed": 3}  # within one date


def cents(amount: Decimal) -> Decimal:
    """Round to the cent, halves up, as the ATO wants.

    Python's default is banker's rounding, which sends an exact half to the
    even cent instead. Getting this wrong is silent, so every rounding in the
    script goes through here.
    """
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_hours(hours: Decimal) -> str:
    return format(hours.normalize(), "f")  # 40, 34.5, 1.25


def short_date(d: date) -> str:
    return f"{d.day} {d:%b}"  # 16 Nov


@dataclass(frozen=True)
class Line:
    date: date  # for ordering: the first day the line covers
    unit: str  # week, day, hour or fixed
    project: str  # more than one, comma-separated, for a day spanning projects
    # The Charge column: "Week rate: <tag>", "Daily", "Hourly" or "Fixed price: <tag>".
    charge: str
    qty: Decimal
    rate: Decimal  # in the invoice's currency
    amount: Decimal
    amount_aud: Decimal
    gst: Decimal | None  # None when not registered for GST

    @property
    def description(self) -> str:
        """The line as one piece of text, as the ledger records it."""
        return f"{self.project} — {self.charge}"


@dataclass(frozen=True)
class Invoice:
    number: str
    client: Client
    month: date  # first day of the month the work was done
    date: date
    due_date: date
    fx_rate: Decimal  # AUD per unit of the client's currency; 1 at home
    gst_treatment: str  # domestic, export, or unregistered
    lines: tuple[Line, ...]
    entries: tuple[Entry, ...]  # the timesheet rows it covers, recorded under it
    show_hours: dict[str, bool]  # from config.txt: billing type -> hours shown

    def hours_shown(self, entry: Entry) -> bool:
        return self.show_hours[entry.billing]

    @property
    def work_log(self) -> tuple[Entry, ...]:
        """Every row the invoice covers, by date. Rows whose hours are hidden
        still appear, with their billing type where the hours would be."""
        return tuple(sorted(self.entries, key=lambda e: e.date))

    @property
    def hours(self) -> Decimal:
        """The hours the work log shows, so its total never reveals hidden ones."""
        return sum((e.hours for e in self.work_log if self.hours_shown(e)), Decimal(0))

    @property
    def subtotal(self) -> Decimal:
        return sum((line.amount for line in self.lines), Decimal(0))

    @property
    def gst(self) -> Decimal:
        return sum((line.gst or Decimal(0) for line in self.lines), Decimal(0))

    @property
    def total(self) -> Decimal:
        return self.subtotal + self.gst


@dataclass(frozen=True)
class Batch:
    invoices: tuple[Invoice, ...]
    # Rows for a client with no invoice this run. They are not sent and not
    # recorded; commit writes them to timesheet_not_sent.txt for Notion.
    not_sent: tuple[tuple[Entry, Client], ...]
    week_report: tuple[str, ...]
    # Rows from the invoice date's own month, which isn't over yet. Held back
    # the same way as not_sent, and listed separately.
    held_back: tuple[tuple[Entry, Client], ...] = ()


def sequence_of(number: str, prefix: str) -> int | None:
    """7 for INV-007 with prefix INV-; None for a number from another numbering."""
    rest = number[len(prefix):]
    if not number.startswith(prefix) or not (rest.isascii() and rest.isdigit()):
        return None
    return int(rest)


def highest_invoice_number(ledger: Ledger, prefix: str) -> int:
    """The highest number with this prefix; an earlier numbering's are skipped."""
    numbers = [sequence_of(r.invoice_no, prefix)
               for r in (*ledger.work, *(c for c in ledger.charges if not c.carried))]
    return max((n for n in numbers if n is not None), default=0)


def charge_lines(entries: list[Entry], client: Client, card: RateCard,
                 fx: Decimal | None, gst_registered: bool) -> list[Line]:
    """Price one client's month as one line per project and kind of charge.

    The charging rules work per block, never across the month: a week is one
    tagged block, a day is one date, and a fixed price is the rows carrying
    an amount. Only the invoice lines gather blocks up by project: each
    booked week keeps its own line (it prints its tag), while days add up to
    "2 days" and hours to "8.75 h". `fx` is AUD per unit of a foreign currency.
    """
    tier = card.rates[client.tier]

    def priced(day: date, unit: str, project: str, charge: str, qty: Decimal,
               rate: Decimal) -> Line:
        amount = cents(qty * rate)  # rounded per line, the taxable-supply rule
        amount_aud = amount if fx is None else cents(amount * fx)
        if not gst_registered:
            gst = None
        elif client.gst_treatment == "domestic":
            gst = cents(amount * GST_RATE)
        else:
            gst = Decimal("0.00")
        return Line(day, unit, project, charge, qty, rate, amount, amount_aud, gst)

    def from_card(day: date, unit: str, project: str, charge: str, qty: Decimal) -> Line:
        # The rate card is in AUD; a foreign client's rate is converted at
        # the invoice date and rounded to the cent before multiplying.
        rate = tier[unit] if fx is None else cents(tier[unit] / fx)
        return priced(day, unit, project, charge, qty, rate)

    def projects(rows: list[Entry]) -> str:
        return ", ".join(dict.fromkeys(r.project for r in rows))

    lines = []
    weeks: dict[str, list[Entry]] = {}
    fixed: dict[tuple[str, str], list[Entry]] = {}
    hourly: dict[date, list[Entry]] = {}
    for e in entries:
        if e.billing == "week rate":
            weeks.setdefault(e.tag, []).append(e)
        elif e.billing == "fixed price":
            if e.amount is not None:
                fixed.setdefault((e.project, e.tag), []).append(e)
        else:
            hourly.setdefault(e.date, []).append(e)

    # Every row carrying one tag collapses into one week charge, however many
    # hours or days it covers, and those rows bill nothing else. An Amount on
    # the week's rows is a custom price, in the client's own currency, used
    # instead of the rate card (validate makes sure the rows agree on it).
    for tag, rows in weeks.items():
        first, charge = min(r.date for r in rows), f"Week rate: {tag}"
        custom = next((r.amount for r in rows if r.amount is not None), None)
        if custom is None:
            lines.append(from_card(first, "week", projects(rows), charge, Decimal(1)))
        else:
            lines.append(priced(first, "week", projects(rows), charge, Decimal(1), custom))

    # Amounts are already in the client's own currency.
    for (project, tag), rows in fixed.items():
        lines.append(priced(min(r.date for r in rows), "fixed", project, f"Fixed price: {tag}",
                            Decimal(1), sum((r.amount for r in rows), Decimal(0))))

    # The day rule is per client per date, across projects. Only plain hourly
    # rows count toward it: week and fixed-price hours are already paid for. A
    # day that spans projects names all of them, so does its remainder.
    blocks: dict[tuple[str, str], tuple[date, Decimal]] = {}

    def add(project: str, unit: str, day: date, qty: Decimal) -> None:
        first, total = blocks.get((project, unit), (day, Decimal(0)))
        blocks[(project, unit)] = (min(first, day), total + qty)

    day_hours = card.block_hours["day"]
    for day, rows in sorted(hourly.items()):
        hours = sum((r.hours for r in rows), Decimal(0))
        if hours >= day_hours:
            add(projects(rows), "day", day, Decimal(1))
            if hours > day_hours:
                add(projects(rows), "hour", day, hours - day_hours)
        else:
            for r in rows:
                if r.hours:
                    add(r.project, "hour", day, r.hours)
    names = {"day": "Daily", "hour": "Hourly"}
    for (project, unit), (first, qty) in blocks.items():
        lines.append(from_card(first, unit, project, names[unit], qty))

    # Projects in the order they first appear, then week, day, hourly, fixed.
    first_seen: dict[str, date] = {}
    for line in sorted(lines, key=lambda line: line.date):
        first_seen.setdefault(line.project, line.date)
    lines.sort(key=lambda line: (first_seen[line.project], line.project,
                                 _LINE_ORDER[line.unit], line.date))
    return lines


def week_report(entries: tuple[Entry, ...], card: RateCard) -> list[str]:
    """One line per booked week, marked when it differs from 40 hours over 5 days.

    A week's span is reported, not refused: weeks run long or short by
    agreement. Two weeks sharing a tag show up here as double the hours.
    """
    nominal_hours = card.block_hours["week"]
    nominal_days = int(nominal_hours / card.block_hours["day"])
    weeks: dict[str, list[Entry]] = {}
    for e in entries:
        if e.billing == "week rate":
            weeks.setdefault(e.tag, []).append(e)
    def span(rows: list[Entry]) -> str:
        return f"{short_date(min(r.date for r in rows))} to {short_date(max(r.date for r in rows))}"

    width = max((len(tag) for tag in weeks), default=0)
    span_width = max((len(span(rows)) for rows in weeks.values()), default=0)

    report = []
    for tag, rows in sorted(weeks.items(), key=lambda kv: min(r.date for r in kv[1])):
        hours = sum((r.hours for r in rows), Decimal(0))
        days = len({r.date for r in rows})
        notes = []
        if hours < nominal_hours:
            notes.append(f"{fmt_hours(nominal_hours - hours)}h under")
        elif hours > nominal_hours:
            notes.append(f"{fmt_hours(hours - nominal_hours)}h over")
        if days != nominal_days:
            notes.append(f"{days} days worked")
        text = f"  {'!' if notes else ' '} {tag:<{width}}  {fmt_hours(hours):>6}h  "
        if notes:
            text += f"{span(rows):<{span_width}}   <- " + ", ".join(notes)
        else:
            text += span(rows)
        report.append(text)
    return report


def compute(inputs: Inputs) -> Batch:
    """Cut the checked inputs into invoices: one per client per work month.

    A month with nothing to charge (fixed-price work between payments, logged
    with no amount) makes no invoice of its own. Notion is the source of
    truth, so what is pasted is sent: those rows go on the client's latest
    invoice this run, whatever its project or month. A client with no invoice
    this run gets no $0 invoice either; their rows are not sent or recorded,
    and go back to Notion through timesheet_not_sent.txt.
    """
    config, card = inputs.config, inputs.rates
    clients = {c.name: c for c in inputs.clients}
    owner = {p: c for c in inputs.clients for p in c.projects}

    # A booked week that crosses a month end is charged once, in the month it
    # ends: all its rows go on that month's invoice.
    week_ends: dict[str, date] = {}
    for e in inputs.entries:
        if e.billing == "week rate":
            week_ends[e.tag] = max(week_ends.get(e.tag, e.date), e.date)

    # The month the invoice is dated in isn't over, so its work waits: a month
    # is invoiced once it has ended. A week ending this month waits with it.
    this_month = config.invoice_date.replace(day=1)
    groups: dict[tuple[date, str], list[Entry]] = {}
    held_back = []
    for e in inputs.entries:
        day = week_ends[e.tag] if e.billing == "week rate" else e.date
        if day.replace(day=1) >= this_month:
            held_back.append((e, owner[e.project]))
            continue
        groups.setdefault((day.replace(day=1), owner[e.project].name), []).append(e)

    # Numbered in date order: by month, then client name within a month.
    number = highest_invoice_number(inputs.ledger, config.number_prefix)
    invoices, uncharged = [], []
    for month, name in sorted(groups):
        client, entries = clients[name], groups[(month, name)]
        home = client.currency == config.home_currency
        fx = None if home else config.fx[client.currency].rate
        lines = charge_lines(entries, client, card, fx, config.gst_on(config.invoice_date))
        if not lines:
            uncharged.append((month, name))
            continue
        number += 1
        invoices.append(Invoice(
            number=f"{config.number_prefix}{number:0{config.number_padding}d}",
            client=client,
            month=month,
            date=config.invoice_date,
            due_date=config.invoice_date + timedelta(days=config.terms_days),
            fx_rate=Decimal(1) if home else fx,
            gst_treatment=(client.gst_treatment if config.gst_on(config.invoice_date)
                           else "unregistered"),
            lines=tuple(lines),
            entries=tuple(entries),
            show_hours=config.show_hours,
        ))

    latest = {inv.client.name: i for i, inv in enumerate(invoices)}  # by month, so last wins
    not_sent = []
    for month, name in uncharged:
        rows = tuple(groups[(month, name)])
        if name in latest:
            i = latest[name]
            invoices[i] = replace(invoices[i], entries=invoices[i].entries + rows)
        else:
            not_sent.extend((e, clients[name]) for e in rows)
    held = {e for e, _ in held_back}
    billed = tuple(e for e in inputs.entries if e not in held)
    return Batch(tuple(invoices), tuple(not_sent), tuple(week_report(billed, card)),
                 tuple(held_back))


# ---- PDFs -------------------------------------------------------------------

TEMPLATE_FILES = ("template/invoice.html", "template/invoice.css", "template/rate_card.html")


def long_date(d: date) -> str:
    return f"{d.day} {d:%B %Y}"  # 11 December 2026


def _money(value) -> str:
    return f"{Decimal(value):,.2f}"


def _lines(text: str):
    """A multi-line config value as HTML lines, escaped before the <br>s go in."""
    return markupsafe.Markup("<br>").join(text.strip().splitlines())


def template_env(base: Path) -> jinja2.Environment:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(base / "template"),
        autoescape=True,  # task text like "R&D" must reach the PDF intact
    )
    env.filters["money"] = _money
    env.filters["lines"] = _lines
    return env


def invoice_context(inv: Invoice, config: Config, draft: bool) -> dict:
    """Everything template/invoice.html reads, by the names it uses."""
    client = inv.client
    return {
        "draft": draft,
        "business": config.raw["business"],
        "tax": {"gst_registered": config.gst_on(inv.date),
                "abn": config.raw["tax"].get("abn"), "gst_rate": GST_RATE},
        "invoice": {"number": inv.number, "date": long_date(inv.date),
                    "due_date": long_date(inv.due_date), "period": f"{inv.month:%B %Y}"},
        "client": {"name": client.name, "care_of": client.care_of, "address": client.address,
                   "email": client.email, "reference": client.reference,
                   "currency": client.currency, "gst_treatment": client.gst_treatment},
        "charges": [{"project": l.project, "charge": l.charge, "qty": quantity(l),
                     "rate": None if l.unit == "fixed" else l.rate, "amount": l.amount}
                    for l in inv.lines],
        "totals": {"subtotal": inv.subtotal, "gst": inv.gst, "total": inv.total,
                   "hours": fmt_hours(inv.hours),
                   "has_hours": any(inv.hours_shown(e) for e in inv.work_log)},
        "pay": config.payment[client.currency],
        "payment": {"note": config.payment_note},
        "terms_days": config.terms_days,
        # Every row; one whose hours are hidden shows its billing type instead,
        # and one with no hours of its own, a purchase or a payment, a dash.
        "work": [{"date": f"{e.date.day} {e.date:%b %Y}", "project": e.project,
                  "task": e.task,
                  "hours": (("–" if e.hours == 0 else fmt_hours(e.hours))
                            if inv.hours_shown(e) else e.billing)}
                 for e in inv.work_log],
    }


def quantity(line: Line) -> str:
    """The Qty column: 1 week, 2 days, 8.75 h, or nothing for a fixed price."""
    if line.unit == "fixed":
        return ""
    if line.unit == "hour":
        return f"{fmt_hours(line.qty)} h"
    return f"{fmt_hours(line.qty)} {line.unit}{'' if line.qty == 1 else 's'}"


def render_html(env: jinja2.Environment, inv: Invoice, config: Config, draft: bool) -> str:
    return env.get_template("invoice.html").render(invoice_context(inv, config, draft))


def write_pdf(base: Path, env: jinja2.Environment, inv: Invoice, config: Config,
              draft: bool, path: Path) -> None:
    """Render one invoice to `path`, refusing to replace a file already there.

    Invoice numbers come from the ledger's high-water mark, so an existing
    file means something is wrong upstream, and overwriting it would hide that.
    """
    pdf = render_pdf(base, env, inv, config, draft)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as f:  # x: fail if it exists, atomically
        f.write(pdf)


def render_pdf(base: Path, env: jinja2.Environment, inv: Invoice, config: Config,
               draft: bool) -> bytes:
    html = render_html(env, inv, config, draft)
    return weasyprint.HTML(string=html, base_url=str(base / "template")).write_pdf()


RATE_CARDS = "rate cards"  # the folder commit saves them in


# Rate card files are numbered rather than named for their tier, so the file
# a client receives doesn't announce which tier they're on.
CARD_NUMERALS = {"base": "I", "discounted": "II", "subsidised": "III"}


def rate_cards(base: Path, inputs: Inputs, today: date) -> dict[str, bytes]:
    """One rate card PDF per tier: "Rate card_I.pdf" (base) to "_III" (subsidised)."""
    return {name: weasyprint.HTML(string=html, base_url=str(base / "template")).write_pdf()
            for name, html in rate_card_pages(base, inputs, today).items()}


def rate_card_pages(base: Path, inputs: Inputs, today: date) -> dict[str, str]:
    """Each tier's rate card as HTML, by file name.

    Each lists its own tier and every dearer one, base first, so a client is
    shown their rates beside the full ones and never a cheaper tier's. A card
    with base alone leaves out the Discount column.
    """
    card, config = inputs.rates, inputs.config
    env = template_env(base)
    present = [t for t in TIERS if t in card.rates]  # dearest first
    pages = {}
    for i, tier in enumerate(present):
        listed = present[:i + 1]
        context = {
            "business": config.raw["business"],
            "tax": {"gst_registered": config.gst_on(today),
                    "abn": config.raw["tax"].get("abn")},
            "as_at": long_date(today),
            "headers": card.headers,
            "units": UNITS,
            "show_discount": len(listed) > 1 and bool(card.headers["discount"]),
            "rows": [{"tier": card.shown[t][0], "discount": card.shown[t][1],
                      "rates": card.rates[t]} for t in listed],
            "notes": [{"heading": h, "text": text} for h, text in card.notes],
        }
        pages[f"Rate card_{CARD_NUMERALS[tier]}.pdf"] = (
            env.get_template("rate_card.html").render(context))
    return pages


# ---- The preview summary ----------------------------------------------------


def year_before(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:  # 29 February
        return d.replace(year=d.year - 1, day=28)


def year_to_date(ledger: Ledger, batch: Batch | None, end: date) -> Decimal:
    """Invoiced this financial year up to `end`'s month, in AUD before GST.

    By the month each invoice covers, as the summary's year row is. Summing
    amount_aud rather than amount keeps SEK invoices from being added to AUD
    ones. Carried invoices are last year's, so they don't count.
    """
    first, last = f"{financial_year_start(end):%Y-%m}", f"{end:%Y-%m}"
    total = sum((c.amount_aud for c in ledger.charges
                 if first <= (c.period or f"{c.invoice_date:%Y-%m}") <= last), Decimal(0))
    if batch is not None:
        total += sum((l.amount_aud for inv in batch.invoices
                      if first <= f"{inv.month:%Y-%m}" <= last for l in inv.lines), Decimal(0))
    return total


def preview_summary(inputs: Inputs, batch: Batch, preview: Path) -> list[str]:
    """What the run prints before asking for `commit`. Empty sections are left out."""
    config = inputs.config
    note = " (set in config.txt)" if config.invoice_date_set else ""
    out = [f"Invoice date  {long_date(config.invoice_date)}{note}", ""]

    if batch.invoices:
        width = max(len(i.client.name) for i in batch.invoices)
        for inv in batch.invoices:
            out.append(f"  {inv.number}  {inv.month:%b %Y}  {inv.client.name:<{width}}  "
                       f"{inv.client.currency}  {inv.total:>12,.2f}")
    else:
        out.append("  No invoices: nothing in timesheet.txt charges anything this run.")

    if inputs.carried_from:
        carried: dict[str, list[LedgerCharge]] = {}
        for c in inputs.ledger.charges:
            carried.setdefault(c.invoice_no, []).append(c)
        nw = max(len(number) for number in carried)
        cw = max(len(cs[0].client) for cs in carried.values())
        out += ["", f"Carried from {inputs.carried_from}, unpaid at its end: written first "
                    "to this year's ledger on commit"]
        for number, cs in carried.items():
            owed = sum((c.amount + c.gst for c in cs), Decimal(0))
            out.append(f"  {number:<{nw}}  {cs[0].client:<{cw}}  {cs[0].currency} {owed:>12,.2f}")

    # What was typed into summary.csv since the last commit, so a stale copy
    # saved over a newer one shows up here rather than going unnoticed.
    if inputs.changes:
        nw = max(len(c.number) for c in inputs.changes)
        out += ["", "Typed into summary.csv, recorded in the ledger on commit"]
        for c in inputs.changes:
            if c.column == PAID_ON:
                new, was = c.new or NOT_PAID, c.old
            else:
                new, was = f'"{c.new}"', f'"{c.old}"' if c.old else ""
            line = f"  {c.number:<{nw}}  {c.column.upper():<9}  {new}"
            out.append(f"{line}  (was {was})" if was else line)

    # Invoices already sent and past their terms with no paid on date, so a
    # late payer gets noticed. The amount is what the client owes, GST included.
    sent: dict[str, list[LedgerCharge]] = {}
    for c in inputs.ledger.charges:
        sent.setdefault(c.invoice_no, []).append(c)
    terms = timedelta(days=config.terms_days)
    late = sorted((cs[0].invoice_date + terms, number, cs) for number, cs in sent.items()
                  if number not in inputs.paid
                  and cs[0].invoice_date + terms < config.invoice_date)
    if late:
        nw = max(len(number) for _, number, _ in late)
        cw = max(len(cs[0].client) for _, _, cs in late)
        out += ["", "Overdue, with no paid on date in summary.csv"]
        for due, number, cs in late:
            owed = sum((c.amount + c.gst for c in cs), Decimal(0))
            out.append(f"  {number:<{nw}}  {cs[0].client:<{cw}}  due {long_date(due):<17}  "
                       f"{cs[0].currency} {owed:>12,.2f}")

    # Paid invoices whose set aside note doesn't start "done", however late the
    # payment came, with the note so a parked job says why.
    to_move = sorted((day, number) for number, day in inputs.paid.items()
                     if not set_aside_done(inputs.set_aside.get(number, "")))
    if to_move:
        nw = max(len(number) for _, number in to_move)
        out += ["", "Paid, still to set aside"]
        for day, number in to_move:
            note = inputs.set_aside.get(number)
            line = f"  {number:<{nw}}  paid {long_date(day):<17}"
            out.append(f'{line}  "{note}"' if note else line.rstrip())

    # A reminder of what the work log will show, for the kinds of row in this run.
    kinds = [k for k in ("fixed price", "week rate")
             if any(e.billing == k for inv in batch.invoices for e in inv.entries)]
    if kinds:
        shown = ", ".join(f"{k} {'shown' if config.show_hours[k] else 'hidden'}" for k in kinds)
        out += ["", f"Hours on the invoices: {shown} (set in config.txt)"]

    if batch.week_report:
        out += ["", "Booked weeks", *batch.week_report]

    def listing(rows: list[Entry]) -> list[str]:
        # Laid out like the timesheet, without the task text, to stay short.
        rows = sorted(rows, key=lambda e: e.date)
        dates = [full_date(e.date) for e in rows]
        hours = [fmt_hours(e.hours) for e in rows]
        dw, hw = max(4, *map(len, dates)), max(5, *map(len, hours))
        return [f"  {'Date':<{dw}}  {'Hours':>{hw}}  Project",
                *(f"  {d:<{dw}}  {h:>{hw}}  {e.project}" for d, h, e in zip(dates, hours, rows))]

    # A forgotten fixed-price amount would never be billed and never complain,
    # so every fixed-price row that charged nothing is shown here.
    unsent = {e for e, _ in (*batch.not_sent, *batch.held_back)}
    uncharged = [e for e in inputs.entries
                 if e.billing == "fixed price" and e.amount is None and e not in unsent]
    if uncharged:
        out += ["", "Fixed-price hours with no charge", *listing(uncharged)]

    if batch.held_back:
        out += ["", f"Not invoiced yet: {config.invoice_date:%B %Y}",
                *listing([e for e, _ in batch.held_back])]
    if batch.not_sent:
        names = ", ".join(sorted({c.name for _, c in batch.not_sent}))
        out += ["", f"Not sent: no invoice this run for {names}",
                *listing([e for e, _ in batch.not_sent])]
    if batch.held_back or batch.not_sent:
        out.append(f"  On commit these go to {NOT_SENT}, to paste back into Notion.")
    if inputs.relative_as_of is not None:
        out += ["", "Recent Notion dates (Yesterday, Last Thursday) read as of "
                    f"{long_date(inputs.relative_as_of)}, the day timesheet.txt was saved."]

    fy = financial_year_start(config.invoice_date)
    out += ["", f"Invoiced this financial year ({fy.year}–{(fy.year + 1) % 100:02d}): "
                f"A${year_to_date(inputs.ledger, batch, config.invoice_date):,.2f} before GST, "
                "including this run"]

    if batch.invoices:
        drafts = "The draft invoice" + ("s" if len(batch.invoices) > 1 else "")
        listed = f"{drafts}, summary.csv and the rate cards"
    else:
        listed = "The rate cards and summary.csv"
    out += ["", f"{listed} are open in Finder: {preview}"]
    out += ["", f"On commit, invoices go to {config.invoices_dir}, and invoices_ledger.csv "
                f"and summary.csv to {config.year_dir}"]
    if inputs.ledger.raw is None and batch.invoices:
        # A new financial year's folder starts a new ledger, and numbering with it.
        out.append(f"  No invoices_ledger.csv there yet: numbering starts at "
                   f"{batch.invoices[0].number}, and commit makes one.")
    return out


NOT_SENT = "timesheet_not_sent.txt"


def full_date(d: date) -> str:
    return f"{d:%B} {d.day}, {d.year}"  # November 2, 2026, as Notion writes it


def not_sent_table(inputs: Inputs, batch: Batch) -> bytes | None:
    """The rows held back or not sent this run, ready to paste back into Notion.

    Rows are as pasted, except that a relative date ("Last Thursday") is
    written out in full, since pasted back it would stay that text forever.
    """
    rows = [e for e, _ in (*batch.held_back, *batch.not_sent)]
    if not rows:
        return None

    def line(e: Entry) -> str:
        return e.line.replace(e.date_text, full_date(e.date), 1) if e.date_text else e.line

    return pipe_table(inputs.timesheet_header, [line(e) for e in rows])


def pipe_table(header: str, rows: list[str]) -> bytes:
    """A pasted table's header row and a divider, then `rows`, ready to save."""
    width = len(split_row(header) or [])
    lines = [header, "| " + " | ".join(["---"] * width) + " |", *rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


def open_in_finder(path: Path) -> None:
    subprocess.run(["open", str(path)], check=False)


# ---- Commit -----------------------------------------------------------------

def csv_text(rows: list[list[str]]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    return buffer.getvalue()


def stage(path: Path, data: bytes) -> Path:
    """Write `data` to a temporary file beside `path`, ready to os.replace() over it.

    Beside, not in the system temp folder: the invoicing folder may be on
    another drive (pCloud), and a rename only replaces a file in one step
    within a single filesystem.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp)


def replace_atomically(path: Path, data: bytes) -> None:
    """Write `data` to `path` so the file on disk is always the old or the new one."""
    tmp = stage(path, data)
    try:
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ---- Ledger protection ------------------------------------------------------


def committed_copy(ledger: Path) -> Path:
    """The hidden copy of a ledger as its last commit wrote it."""
    return ledger.with_name(f".{ledger.name}.committed")


def protect(ledger: Path) -> None:
    """After a commit: keep a copy of the ledger as written, and make both read-only.

    Read-only is best effort, since a sync service may not keep the
    permission; the copy is the real guard (see ledger_unchanged).
    """
    replace_atomically(committed_copy(ledger), ledger.read_bytes())
    for path in (ledger, committed_copy(ledger)):
        try:
            os.chmod(path, 0o444)
        except OSError:
            pass


def ledger_unchanged(ledger: Path, ask) -> bool:
    """True if the ledger is as its last commit left it, or the person accepts it as is.

    Each mode writes its ledger only on commit, so a ledger that differs
    from its copy was changed outside the script: by hand, by a sync
    conflict, or by mistake. The rows that differ are shown, and only a
    typed `accept` lets the run go on. A ledger with no copy yet (the first
    run of this version, or a new year) is taken as it is.
    """
    copy = committed_copy(ledger)
    if not copy.exists():
        return True
    now = ledger.read_bytes() if ledger.exists() else b""
    then = copy.read_bytes()
    if now == then:
        return True
    old = then.decode("utf-8", "replace").splitlines()
    new = now.decode("utf-8", "replace").splitlines()
    removed = [line for line in old if line not in new]
    added = [line for line in new if line not in old]

    def listed(label: str, lines: list[str]) -> list[str]:
        shown = [f"  {label} {line}" for line in lines[:10]]
        return shown + ([f"  … and {len(lines) - 10} more"] if len(lines) > 10 else [])

    what = "is missing" if not ledger.exists() else "was changed outside the script"
    print(f"\n{ledger.name} {what} since its last commit:", file=sys.stderr)
    print("\n".join(listed("removed:", removed) + listed("added:  ", added)), file=sys.stderr)
    try:
        answer = ask(f"\nIf you made this change on purpose, type accept to keep {ledger.name} "
                     "as it is now. Anything else stops: ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip() != "accept":
        print("\nStopped. Nothing was written.", file=sys.stderr)
        return False
    if ledger.exists():
        replace_atomically(copy, now)
    else:
        copy.unlink()
    return True


def ledger_rows(batch: Batch, config: Config) -> list[list[str]]:
    """The rows one commit appends: each invoice's work rows, then its charges."""
    issued = config.invoice_date.isoformat()

    def row(**cells: str) -> list[str]:
        return [cells.get(column, "") for column in LEDGER_COLUMNS]

    def work(e: Entry, client: Client, number: str, period: str) -> list[str]:
        return row(row_type="work", invoice_no=number, invoice_date=issued, client=client.name,
                   date=e.date.isoformat(), hours=fmt_hours(e.hours), task=e.task,
                   project=e.project, billing_type=e.billing, ref=client.reference,
                   description=e.tag, period=period)

    rows = []
    for inv in batch.invoices:
        home = inv.client.currency == config.home_currency
        period = f"{inv.month:%Y-%m}"
        rows += [work(e, inv.client, inv.number, period) for e in inv.entries]
        rows += [row(row_type="charge", invoice_no=inv.number, invoice_date=issued, period=period,
                     client=inv.client.name, ref=inv.client.reference,
                     description=l.description, unit=l.unit, qty=fmt_hours(l.qty),
                     rate=f"{l.rate:.2f}", amount=f"{l.amount:.2f}",
                     currency=inv.client.currency, fx_rate=str(inv.fx_rate), fx_date=issued,
                     fx_source="" if home else config.fx_source,
                     amount_aud=f"{l.amount_aud:.2f}", tier=inv.client.tier,
                     gst_treatment=inv.gst_treatment,
                     gst_amount="" if l.gst is None else f"{l.gst:.2f}")
                 for l in inv.lines]
    return rows


# The summary's billing-type columns, by charge unit.
SUMMARY_TYPES = (("hour", "hourly"), ("day", "daily"), ("week", "week rate"),
                 ("fixed", "fixed price"))


def financial_year_start(d: date) -> date:
    """1 July of the Australian financial year `d` falls in."""
    return date(d.year if d.month >= 7 else d.year - 1, 7, 1)


@dataclass(frozen=True)
class SummaryInvoice:
    """One invoice as summary.csv shows it, in AUD."""
    month: str  # the month it covers
    client: str
    number: str
    issued: str  # the invoice's date, as YYYY-MM-DD
    paid_on: date | None
    hours: Decimal
    by_type: dict[str, Decimal]
    total: Decimal  # ex GST
    gst: Decimal
    tax: Decimal  # to put aside for tax, from the total ex GST
    to_super: Decimal  # to move into super, from the total ex GST


def summary_rows(ledger: Ledger, config: Config,
                 last_year: tuple[LedgerCharge, ...] | None = None) -> list[list[str]]:
    """summary.csv: every invoice, grouped by the month it covers, all in AUD.

    It is for reading, not for sums, and is built from the ledger alone. Each
    invoice row has its invoice no. and date, as on the invoice, for
    bookkeeping. Then the money: its invoice total, GST included, as on the
    invoice and the bank statement; PAID ON, typed in by hand; its GST; what
    to put aside from it for tax and for super, at the shares set in
    config.txt of the amount before GST, so a late payment can be dealt with
    on its own; the salary, what's left for the spending account: the amount
    before GST less tax and super, since the GST is the ATO's; and SET ASIDE,
    typed in by hand. Both typed columns show what the ledger now records.
    Then the work: its hours (every hour on it, charged or not), and its
    amount before GST by billing type. A month's Total row has a dash where
    it has no single value: invoice no., date, PAID ON and SET ASIDE.
    Each month ends with a Total row adding up the same columns, then a blank
    row. Then the financial year to date, "FY26-27", in the same columns, and
    last "Last 12 months": the invoices of the 12 months up to the run's
    invoice date, by invoice date, before GST, the GST turnover registration
    is measured on. Those can reach back into last year, so `last_year` is
    last year's ledger, when it's to hand.
    """
    end = config.invoice_date
    hours: dict[str, Decimal] = {}
    for w in ledger.work:
        if w.invoice_no:
            hours[w.invoice_no] = hours.get(w.invoice_no, Decimal(0)) + w.hours
    charges: dict[str, list[LedgerCharge]] = {}
    for c in ledger.charges:
        charges.setdefault(c.invoice_no, []).append(c)

    invoices = []
    for number, cs in charges.items():
        by_type: dict[str, Decimal] = {}
        for c in cs:
            by_type[c.unit] = by_type.get(c.unit, Decimal(0)) + c.amount_aud
        total = sum((c.amount_aud for c in cs), Decimal(0))
        invoices.append(SummaryInvoice(
            month=cs[0].period or f"{cs[0].invoice_date:%Y-%m}",  # an opening row may lack one
            client=cs[0].client, number=number, issued=cs[0].invoice_date.isoformat(),
            paid_on=ledger.paid.get(number), hours=hours.get(number, Decimal(0)),
            by_type=by_type,
            total=total, gst=sum((c.gst_aud for c in cs), Decimal(0)),
            tax=cents(total * config.tax_set_aside), to_super=cents(total * config.super_rate)))
    invoices.sort(key=lambda i: (i.month, i.number))

    def money(d: Decimal | None) -> str:
        return "" if not d else f"{d:.2f}"  # blank, not 0.00, where there is none

    def add(amounts) -> Decimal:
        return sum(amounts, Decimal(0))

    def by_type_of(group: list[SummaryInvoice]) -> dict[str, Decimal]:
        types: dict[str, Decimal] = {}
        for i in group:
            for unit, amount in i.by_type.items():
                types[unit] = types.get(unit, Decimal(0)) + amount
        return types

    def total(group: list[SummaryInvoice]) -> str:
        """The invoice total with GST, as on the invoice and the bank statement."""
        return f"{add(i.total + i.gst for i in group):.2f}"

    def shares(group: list[SummaryInvoice]) -> list[str]:
        """GST, tax, super and salary, added up: where the invoice's money goes."""
        return [money(add(i.gst for i in group)), money(add(i.tax for i in group)),
                money(add(i.to_super for i in group)),
                money(add(i.total - i.tax - i.to_super for i in group))]

    def work(group: list[SummaryInvoice]) -> list[str]:
        """Hours, and the amount before GST by billing type, added up."""
        types = by_type_of(group)
        return [fmt_hours(add(i.hours for i in group)),
                *(money(types.get(unit)) for unit, _ in SUMMARY_TYPES)]

    names = [name for _, name in SUMMARY_TYPES]
    # Which invoice, then the money: the total, PAID ON beside it to match
    # against the bank statement, where the money goes, and SET ASIDE after
    # that. Then the work.
    header = ["month", "client", INVOICE_NO, "date", "invoice total", PAID_ON.upper(), "GST",
              "tax", "super", "salary", SET_ASIDE.upper(), "hours", *names]
    out = [header]
    for month in sorted({i.month for i in invoices}):
        group = [i for i in invoices if i.month == month]
        out += [[month, i.client, i.number, i.issued, total([i]),
                 i.paid_on.isoformat() if i.paid_on else "", *shares([i]),
                 ledger.notes.get(i.number, ""), *work([i])]
                for i in group]
        # A dash where a month has no single value, so the row reads as a total.
        out.append([month, "Total", NOTHING, NOTHING, total(group), NOTHING, *shares(group),
                    NOTHING, *work(group)])
        out.append([])

    fy = financial_year_start(end)
    this_year = [i for i in invoices if f"{fy:%Y-%m}" <= i.month <= f"{end:%Y-%m}"]
    out.append([f"FY{fy.year % 100:02d}-{(fy.year + 1) % 100:02d}", "", "", "",
                total(this_year), "", *shares(this_year), "", *work(this_year)])
    # Carried invoices are left out: last year's own copies are in `last_year`.
    start = year_before(end)
    window = sum((c.amount_aud for c in (*(c for c in ledger.charges if not c.carried),
                                          *(last_year or ()))
                  if start < c.invoice_date <= end), Decimal(0))
    rolling = [""] * len(header)
    rolling[0] = "Last 12 months"
    rolling[header.index("invoice total")] = f"{window:.2f}"
    out.append(rolling)
    return out


def appended_ledger(inputs: Inputs, batch: Batch) -> tuple[bytes, list[list[str]]]:
    """invoices_ledger.csv as it will be after this commit, and the rows it gains.

    The existing bytes are kept exactly; the new rows only ever follow them.
    """
    old = inputs.ledger.raw
    if old is None:
        old = csv_text([LEDGER_COLUMNS]).encode()
    elif not old.endswith(b"\n"):
        old += b"\n"
    rows = [*inputs.carried, *ledger_rows(batch, inputs.config), *change_rows(inputs)]
    return old + csv_text(rows).encode("utf-8"), rows


def change_rows(inputs: Inputs) -> list[list[str]]:
    """A payment or set_aside row for each value typed into summary.csv that
    the ledger doesn't have yet. Nothing already in the ledger is changed."""
    clients = {c.invoice_no: c.client for c in inputs.ledger.charges}
    rows = []
    for c in inputs.changes:
        row = dict.fromkeys(LEDGER_COLUMNS, "")
        row.update(invoice_no=c.number, client=clients.get(c.number, ""))
        if c.column == PAID_ON:
            row.update(row_type="payment", date=c.new)
        else:
            row.update(row_type="set_aside", description=c.new)
        rows.append([row[k] for k in LEDGER_COLUMNS])
    return rows


def summary_after(inputs: Inputs, batch: Batch) -> bytes:
    """summary.csv as it will be after this commit, built for the preview."""
    new_ledger, _ = appended_ledger(inputs, batch)
    rows = summary_rows(parse_ledger(new_ledger, []), inputs.config, inputs.last_year)
    return csv_text(rows).encode("utf-8")


def commit(base: Path, inputs: Inputs, batch: Batch, summary: bytes,
           cards: dict[str, bytes]) -> list[str]:
    """Keep the run: final PDFs, then the ledger, then the reviewed summary.csv.

    Returns the problems found before anything is written; an empty list
    means it all went through. The ledger is the record, so if anything fails
    before it is replaced, the files this commit wrote are removed again and
    the folder is as it was. `summary` is the summary.csv shown in the
    preview; the ledger check below is what keeps it correct.
    """
    config = inputs.config
    folder_of_invoices = config.invoices_dir
    ledger_path = config.ledger_path
    summary_path = config.summary_path

    def shown(path: Path) -> str:
        """A path as the person reads it: from the financial year's folder."""
        try:
            return str(path.relative_to(config.year_dir))
        except ValueError:
            return str(path)

    targets = {inv.number: folder_of_invoices / f"{inv.month:%Y-%m}" / f"{inv.number}.pdf"
               for inv in batch.invoices}

    problems = []
    for path in targets.values():
        if path.exists():
            # Numbers continue from the ledger, so a file here means an earlier
            # commit stopped partway or the file was put there by hand.
            problems.append(f"{shown(path)} — already exists, but invoices_ledger.csv has no "
                            "record of it. If it was never sent, delete it and run again.")
    current = ledger_path.read_bytes() if ledger_path.exists() else None
    if current != inputs.ledger.raw:
        problems.append("invoices_ledger.csv — changed while the drafts were open. Run again, "
                        "so this run is checked against the new version.")
    # summary.csv holds the paid on dates typed into it; replacing a version
    # saved after the run read it would lose them.
    current = summary_path.read_bytes() if summary_path.exists() else None
    if current != inputs.summary_raw:
        problems.append("summary.csv — changed while the drafts were open. Run again, so "
                        "what you typed in it is kept.")
    if problems:
        return problems

    # Re-render rather than move the drafts: a draft is a different document.
    # Rendering everything first means a template problem stops the commit
    # before a single file exists.
    env = template_env(base)
    pdfs = {inv.number: render_pdf(base, env, inv, config, draft=False)
            for inv in batch.invoices}
    new_ledger, rows = appended_ledger(inputs, batch)

    not_sent = not_sent_table(inputs, batch)

    written: list[Path] = []
    made: list[Path] = []
    staged_summary = staged_not_sent = None
    try:
        if not folder_of_invoices.exists():
            folder_of_invoices.mkdir()
            made.append(folder_of_invoices)
        staged_summary = stage(summary_path, summary)
        if not_sent is not None:
            staged_not_sent = stage(base / NOT_SENT, not_sent)
        for inv in batch.invoices:
            path = targets[inv.number]
            if not path.parent.exists():
                path.parent.mkdir()
                made.append(path.parent)
            with open(path, "xb") as f:
                written.append(path)
                f.write(pdfs[inv.number])
        if rows:
            replace_atomically(ledger_path, new_ledger)
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        for staged in (staged_summary, staged_not_sent):
            if staged is not None:
                staged.unlink(missing_ok=True)
        for folder in reversed(made):  # empty now, so this can't remove anything else
            folder.rmdir()
        print("\nThe commit did not finish. The files it had written were removed and "
              "invoices_ledger.csv is unchanged.", file=sys.stderr)
        raise

    # Protected even when nothing was added, so the first run of this
    # version starts guarding a ledger it didn't write.
    if ledger_path.exists():
        try:
            protect(ledger_path)
        except OSError as exc:
            print(f"{ledger_path.name}: its committed copy could not be saved ({exc}). The "
                  "next commit saves it.", file=sys.stderr)

    if written:
        print(f"\nCommitted {len(written)} invoice{'s' if len(written) != 1 else ''}:")
        print("\n".join(f"  {shown(path)}" for path in written))
    else:
        print("\nNo invoices this run.")
    if rows:
        print(f"{shown(ledger_path)}: {len(rows)} rows added.")

    # The summary is already fully written beside its target, so all that is
    # left is one rename. It is derived from the ledger, so even if that fails
    # nothing is lost: the next commit rebuilds it.
    try:
        os.replace(staged_summary, summary_path)
        print(f"{shown(summary_path)}: replaced with the one in the preview.")
    except OSError as exc:
        staged_summary.unlink(missing_ok=True)
        print(f"summary.csv could not be replaced ({exc}). The invoices and "
              "invoices_ledger.csv are kept; summary.csv is rebuilt on the next commit.",
              file=sys.stderr)

    # Rows not sent go back to Notion. An old file is removed, so a stale list
    # can't be pasted back by mistake.
    try:
        if staged_not_sent is not None:
            os.replace(staged_not_sent, base / NOT_SENT)
            print(f"{NOT_SENT}: {len(batch.held_back) + len(batch.not_sent)} rows not sent. "
                  "Paste them back into Notion.")
        else:
            (base / NOT_SENT).unlink(missing_ok=True)
    except OSError as exc:
        if staged_not_sent is not None:
            staged_not_sent.unlink(missing_ok=True)
        print(f"{NOT_SENT} could not be written ({exc}). The rows not sent are listed "
              "above; put them back in Notion by hand.", file=sys.stderr)

    # Its rows are in the ledger now, or in timesheet_not_sent.txt, so the
    # timesheet is emptied down to its header: a later run made only to
    # record payments then isn't stopped by these rows being billed already.
    if inputs.entries:
        try:
            replace_atomically(base / "timesheet.txt", pipe_table(inputs.timesheet_header, []))
            print("timesheet.txt: emptied down to its header.")
        except OSError as exc:
            print(f"timesheet.txt could not be emptied ({exc}). Delete its rows by hand "
                  "before the next run.", file=sys.stderr)

    # The rate cards replace the last ones. Like summary.csv they are derived,
    # so a failure here costs nothing the next commit won't redo.
    try:
        folder = base / RATE_CARDS
        folder.mkdir(exist_ok=True)
        for old in [*folder.glob("Rate card_*.pdf"), *folder.glob("Rate card (*).pdf")]:
            if old.name not in cards:
                old.unlink()
        for name, pdf in cards.items():
            replace_atomically(folder / name, pdf)
        print(f"{RATE_CARDS}/: {len(cards)} rate cards, dated today.")
    except OSError as exc:
        print(f"The rate cards could not be saved ({exc}). The next commit saves them.",
              file=sys.stderr)
    return []


NOTION_FILES = ("clients.txt", "rates.txt", "timesheet.txt", "expenses.txt")


def report_errors(errors: list[str]) -> None:
    print("\n\n".join(errors), file=sys.stderr)
    pasted = any(e.startswith(NOTION_FILES) for e in errors)
    print("\n" + (FIX_IN_NOTION if pasted else "Nothing was written."), file=sys.stderr)


EXIT_COMMITTED, EXIT_REFUSED, EXIT_DISCARDED = 0, 1, 2


def run(base: Path, today: date, ask=input, open_folder=open_in_finder) -> int:
    """One full run against the invoicing folder at `base`. Returns the exit code.

    Two gates: nothing is rendered until every check passes, and nothing is
    kept until a person has read the drafts and typed `commit`. The drafts
    live in a fresh temporary folder outside `base`, deleted whatever happens.

    `today`, `ask` and `open_folder` are parameters so tests can pin the date,
    answer the prompt and skip Finder; the command line passes the real ones.
    """
    if not ledger_unchanged(base.parent / "invoices_ledger.csv", ask):
        return EXIT_REFUSED
    errors: list[str] = []
    inputs = check_inputs(base, today, errors)
    if inputs is None:
        report_errors(errors)
        return EXIT_REFUSED
    batch = compute(inputs)

    preview = Path(tempfile.mkdtemp(prefix="invoice-preview-"))
    try:
        env = template_env(base)
        for inv in batch.invoices:
            write_pdf(base, env, inv, inputs.config, True, preview / f"{inv.number}.pdf")
        # The summary.csv this commit would leave, so the totals get read too.
        summary = summary_after(inputs, batch)
        (preview / "summary.csv").write_bytes(summary)
        not_sent = not_sent_table(inputs, batch)
        if not_sent is not None:
            (preview / NOT_SENT).write_bytes(not_sent)
        # Drawn every run, so a current, dated rate card is always to hand.
        cards = rate_cards(base, inputs, today)
        for name, pdf in cards.items():
            (preview / name).write_bytes(pdf)
        print("\n".join(preview_summary(inputs, batch, preview)))
        open_folder(preview)

        try:
            answer = ask("\nType commit to keep them, anything else to discard: ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer.strip() != "commit":
            print("\nDiscarded. Nothing was written.")
            return EXIT_DISCARDED
        problems = commit(base, inputs, batch, summary, cards)
        if problems:
            report_errors(problems)
            return EXIT_REFUSED
        return EXIT_COMMITTED
    finally:
        shutil.rmtree(preview, ignore_errors=True)


# ---- Expenses and the BAS ---------------------------------------------------
# The `bas` mode: expenses pasted from Notion into expenses.txt are recorded in
# expenses_ledger.csv, and once a quarter has ended, the three simpler-BAS
# figures are worked out from them and from the payments in
# invoices_ledger.csv. Cash basis: a sale counts when it's paid.

EXPENSE_COLUMNS = [
    "row_type",  # expense or report
    "date", "supplier", "what", "total", "currency", "gst", "business_pct", "receipt", "note",
    "fx_rate", "fx_date", "fx_source", "total_aud", "gst_aud",
    "recorded",  # the day the row was committed
    "quarter", "g1", "gst_1a", "gst_1b", "invoices",  # report rows only
]
FRANKFURTER = "Frankfurter (frankfurter.dev)"


@dataclass(frozen=True)
class Expense:
    date: date
    supplier: str
    what: str
    total: Decimal  # in `currency`, as paid
    currency: str
    gst: Decimal  # in `currency`, as on the receipt; 0 if none or not claimable
    business_pct: Decimal  # 0 to 100
    receipt: str  # a file name in Expenses/ without its extension; may be empty
    note: str
    fx_rate: Decimal  # AUD per one unit of `currency`; 1 for AUD
    fx_date: date | None  # the day the rate is for; None for AUD
    fx_source: str
    total_aud: Decimal
    gst_aud: Decimal
    recorded: date | None = None  # None while only pasted
    line: str = ""  # as pasted, for messages

    @property
    def credit(self) -> Decimal:
        """The GST credit claimed: the GST in AUD times the business share."""
        return cents(self.gst_aud * self.business_pct / 100)

    @property
    def key(self) -> tuple:
        """What makes two expenses the same purchase, for the duplicate check."""
        return (self.date, self.supplier.casefold(), self.what.casefold(), self.total,
                self.currency)


@dataclass(frozen=True)
class Report:
    quarter: str  # its name, like "2026 Oct–Dec"
    recorded: date
    g1: Decimal
    gst_1a: Decimal
    gst_1b: Decimal
    invoices: tuple[str, ...]  # whose payments made up G1


@dataclass(frozen=True)
class ExpensesLedger:
    expenses: tuple[Expense, ...]
    reports: tuple[Report, ...]
    raw: bytes | None  # the file exactly as read; None before the first commit


def parse_expenses_ledger(raw: bytes, errors: list[str]) -> ExpensesLedger:
    name = "expenses_ledger.csv"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        errors.append(f"{name} — not UTF-8 text.")
        return ExpensesLedger((), (), raw)
    reader = csv.reader(io.StringIO(text, newline=""))
    if next(reader, None) != EXPENSE_COLUMNS:
        errors.append(f"{name} — the header row doesn't match the columns the script "
                      "writes:\n  " + ",".join(EXPENSE_COLUMNS))
        return ExpensesLedger((), (), raw)
    expenses, reports = [], []
    for cells in reader:
        line = reader.line_num
        if not any(cells):
            continue
        if len(cells) != len(EXPENSE_COLUMNS):
            errors.append(f"{name} — line {line}: has {len(cells)} fields, "
                          f"expected {len(EXPENSE_COLUMNS)}")
            continue
        row = dict(zip(EXPENSE_COLUMNS, cells))
        try:
            if row["row_type"] == "expense":
                expenses.append(Expense(
                    date.fromisoformat(row["date"]), row["supplier"], row["what"],
                    Decimal(row["total"]), row["currency"], Decimal(row["gst"]),
                    Decimal(row["business_pct"]), row["receipt"], row["note"],
                    Decimal(row["fx_rate"]),
                    date.fromisoformat(row["fx_date"]) if row["fx_date"] else None,
                    row["fx_source"], Decimal(row["total_aud"]), Decimal(row["gst_aud"]),
                    date.fromisoformat(row["recorded"])))
            elif row["row_type"] == "report":
                reports.append(Report(row["quarter"], date.fromisoformat(row["recorded"]),
                                      Decimal(row["g1"]), Decimal(row["gst_1a"]),
                                      Decimal(row["gst_1b"]), tuple(row["invoices"].split())))
            else:
                errors.append(f'{name} — line {line}: row_type "{row["row_type"]}" is not '
                              "expense or report")
        except (ValueError, InvalidOperation):
            errors.append(f"{name} — line {line}: a date isn't YYYY-MM-DD or a number isn't "
                          f"a number\n  {','.join(cells)}")
    return ExpensesLedger(tuple(expenses), tuple(reports), raw)


# ---- Quarters ---------------------------------------------------------------


@dataclass(frozen=True)
class Quarter:
    start: date
    end: date

    @property
    def name(self) -> str:
        """Like "2026 Oct–Dec": the calendar year of its first month, then its months."""
        return f"{self.start.year} {self.start:%b}–{self.end:%b}"


def quarters_of(year_start: date) -> tuple[Quarter, ...]:
    """The financial year's quarters: Jul–Sep, Oct–Dec, Jan–Mar, Apr–Jun."""
    firsts = [date(year_start.year + (6 + 3 * i) // 12, (6 + 3 * i) % 12 + 1, 1)
              for i in range(5)]
    return tuple(Quarter(a, b - timedelta(days=1)) for a, b in zip(firsts, firsts[1:]))


def folder_year_start(year_dir: Path) -> date | None:
    """1 July of the financial year a folder is named for: FY26-27 starts 1 July 2026."""
    found = list(re.finditer(r"(\d{2})-(\d{2})", year_dir.name))
    if not found or (int(found[-1][1]) + 1) % 100 != int(found[-1][2]):
        return None
    return date(2000 + int(found[-1][1]), 7, 1)


# ---- expenses.txt -------------------------------------------------------------


def fetch_rate(currency: str, day: date) -> tuple[Decimal, date]:
    """AUD per one `currency` on `day`, from Frankfurter: the European Central
    Bank's reference rates, the same source as for invoices. On a day with no
    rate it gives the last working day's; the date returned is the one used."""
    url = f"https://api.frankfurter.dev/v1/{day.isoformat()}?from={currency}&to=AUD"
    with urllib.request.urlopen(url, timeout=20) as response:
        data = json.load(response, parse_float=Decimal)
    return Decimal(data["rates"]["AUD"]), date.fromisoformat(data["date"])


def list_receipts(folder: Path) -> dict[str, list[str]]:
    """The files in Expenses/, by name without extension and ignoring capitals."""
    found: dict[str, list[str]] = {}
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.is_file() and not path.name.startswith("."):
                found.setdefault(path.stem.casefold(), []).append(path.name)
    return found


def notion_date(text: str, pasted: date) -> tuple[date | str, bool]:
    """A date as Notion pastes it, or why it isn't one, and whether it was relative."""
    text = text.lstrip("@").strip()
    try:
        return datetime.strptime(text, "%B %d, %Y").date(), False
    except ValueError:
        day = notion_relative_date(text, pasted)
        return day, isinstance(day, date)


def load_expenses(base: Path, today: date, year_start: date, receipts: dict[str, list[str]],
                  book: ExpensesLedger, errors: list[str]
                  ) -> tuple[list[Expense], str, date | None]:
    """The pasted expenses, checked and in AUD; the header row as pasted (to empty
    the file on commit); and the day relative dates were read as of, if any were."""
    table = read_table(base, "expenses.txt", errors)
    if table is None:
        return [], "", None
    col = columns(table, ["Date paid", "Supplier", "What", "Total", "Currency", "GST",
                          "Business %", "Receipt", "Note"], errors)
    if col is None:
        return [], table.line, None
    pasted = date.fromtimestamp((base / "expenses.txt").stat().st_mtime)
    relative_used = False
    recorded = {e.key for e in book.expenses}
    in_paste: set[tuple] = set()
    rates: dict[tuple[str, date], tuple[Decimal, date]] = {}
    expenses = []

    def bad(problem: str, row: Row, allowed: str | None = None):
        errors.append(row_error("expenses.txt", problem, row.line, allowed))

    for row in table.rows:
        cell = lambda name: row.cells[col[name]]
        problems_before = len(errors)

        day, relative = notion_date(cell("Date paid"), pasted)
        if isinstance(day, str):
            bad(f'Date paid "{cell("Date paid")}" {day}', row,
                "dates like November 2, 2026, or Notion's Today, Yesterday or Last Thursday "
                "from the last week")
        elif day > today:
            bad(f'Date paid "{cell("Date paid")}" is after today', row)
        elif day < year_start:
            bad(f'Date paid "{cell("Date paid")}" is before this financial year, which '
                f"starts {long_date(year_start)}", row,
                "this year's expenses; record earlier ones in last year's folder")
        relative_used |= relative

        for name in ("Supplier", "What"):
            if not cell(name):
                bad(f"empty {name}", row)
        total = parse_money(cell("Total"))
        if total is None or total == 0:
            bad(f'Total "{cell("Total")}" is not an amount', row,
                "what was paid, like 55.00, $1,320.00 or 450")
        currency = cell("Currency").upper() or "AUD"
        if not re.fullmatch(r"[A-Z]{3}", currency):
            bad(f'Currency "{cell("Currency")}" is not a currency code', row,
                "empty for AUD, or a three-letter code like SEK or USD")
        gst = parse_money(cell("GST"))
        if gst is None:
            bad(f'GST "{cell("GST")}" is not an amount', row,
                "the GST shown on the receipt, or 0 if none")
        elif total is not None and gst * 11 > total:
            bad(f'GST "{cell("GST")}" is more than an eleventh of Total', row,
                "the GST shown on the receipt, which is at most an eleventh of the total")
        share = cell("Business %").rstrip("%").strip()
        pct = Decimal(share) if _PLAIN_NUMBER.fullmatch(share) else None
        if pct is None or pct > 100:
            bad(f'Business % "{cell("Business %")}" is not a share from 0 to 100', row,
                "0 to 100, like 100 or 50%")
        receipt = cell("Receipt")
        if receipt:
            files = receipts.get(receipt.casefold(), [])
            if not files:
                bad(f'Receipt "{receipt}" matches no file in Expenses/', row,
                    "a file name in Expenses/, without its extension")
            elif len(files) > 1:
                bad(f'Receipt "{receipt}" matches more than one file in Expenses/: '
                    f"{', '.join(files)}", row, "one file per receipt")
        elif gst:
            bad("no Receipt for an expense with GST", row,
                "the receipt's file name in Expenses/, without its extension")
        if len(errors) > problems_before:
            continue

        rate, rate_day, source = Decimal(1), None, ""
        if currency != "AUD":
            try:
                if (currency, day) not in rates:
                    rates[(currency, day)] = fetch_rate(currency, day)
            except (OSError, ValueError, KeyError) as exc:  # no internet, or no such rate
                bad(f"no {currency} rate for {day.isoformat()} from Frankfurter ({exc})", row,
                    "a currency code Frankfurter knows, run on a computer that's online")
                continue
            (rate, rate_day), source = rates[(currency, day)], FRANKFURTER
        expense = Expense(day, cell("Supplier"), cell("What"), total, currency, gst, pct,
                          receipt, cell("Note"), rate, rate_day, source, cents(total * rate),
                          cents(gst * rate), None, row.line)
        if expense.key in recorded:
            bad("this expense may already be recorded, in expenses_ledger.csv", row,
                "a purchase not recorded yet. If it really is a second one, make its What "
                "differ in Notion.")
        elif expense.key in in_paste:
            bad("this expense is in the paste twice", row)
        else:
            in_paste.add(expense.key)
            expenses.append(expense)
    return expenses, table.line, pasted if relative_used else None


# ---- The BAS ----------------------------------------------------------------


@dataclass(frozen=True)
class BasInputs:
    config: Config
    ledger: Ledger  # invoices_ledger.csv: the payments behind G1 and 1A
    book: ExpensesLedger  # expenses_ledger.csv
    expenses: tuple[Expense, ...]  # pasted this run
    header: str  # expenses.txt's header row as pasted, to empty it on commit
    receipts: dict[str, list[str]]  # Expenses/, by name without extension
    quarters: tuple[Quarter, ...]  # this folder's financial year
    quarter: Quarter | None  # reported this run
    no_report: str  # why there's no report this run, when there isn't
    relative_as_of: date | None = None


def load_bas(base: Path, today: date, errors: list[str]) -> BasInputs | None:
    """Everything the `bas` mode reads, checked; None if anything failed."""
    for name in ("template/bas.html", "template/invoice.css"):
        if not (base / name).is_file():
            errors.append(f"{name} — not found in {base}. Copy the template/ folder in "
                          "beside bookkeeping.py.")
    config = load_config(base, today, errors)
    if config is None:
        return None
    year_start = folder_year_start(config.year_dir)
    if year_start is None:
        errors.append(f"{config.year_dir.name} — can't tell which financial year this folder "
                      "is for. Name it like FY26-27.")
    ledger = load_ledger(base, config, errors)
    typed_paid, typed_notes, _ = load_marks(config.summary_path, errors)
    book_path = config.year_dir / "expenses_ledger.csv"
    book = (parse_expenses_ledger(book_path.read_bytes(), errors) if book_path.exists()
            else ExpensesLedger((), (), None))
    if errors:
        return None
    # G1 counts payments from the ledger, so one typed but not recorded yet
    # would be left out without a word.
    waiting = [c.number for c in typed_changes(ledger, typed_paid, typed_notes)
               if c.column == PAID_ON]
    if waiting:
        errors.append(f"summary.csv — PAID ON for {', '.join(waiting)} isn't in "
                      "invoices_ledger.csv yet. Run Make invoices and type commit first, so "
                      "the BAS counts it.")
        return None
    receipts = list_receipts(config.year_dir / "Expenses")
    expenses, header, relative_as_of = load_expenses(base, today, year_start, receipts, book,
                                                     errors)
    if errors:
        return None

    quarters = quarters_of(year_start)
    ended = [q for q in quarters if q.end < today]
    quarter, no_report = None, ""
    if not config.gst_registered:
        no_report = "No BAS: gst_registered is false in config.txt."
    elif not ended:
        no_report = "No BAS this run: no quarter of this financial year has ended yet."
    elif ended[-1].end < config.gst_from:
        no_report = f"No BAS this run: GST registration took effect after {ended[-1].name}."
    elif (config.year_dir / "BAS" / f"{ended[-1].name}.pdf").exists():
        no_report = (f"No BAS this run: BAS/{ended[-1].name}.pdf already exists. To redo it "
                     "before lodging, delete it and run again.")
    else:
        quarter = ended[-1]
    return BasInputs(config, ledger, book, tuple(expenses), header, receipts, quarters,
                     quarter, no_report, relative_as_of)


@dataclass(frozen=True)
class Sale:
    number: str
    client: str
    paid_on: date
    total: Decimal  # AUD, before GST
    gst: Decimal  # AUD

    @property
    def g1(self) -> Decimal:
        return self.total + self.gst


def sales_paid(ledger: Ledger, config: Config, start: date, end: date) -> list[Sale]:
    """Invoices issued once registered and paid from `start` to `end`, in AUD.

    GST-free exports count too: G1 is all sales. A SEK invoice counts at its
    AUD value at its invoice date's rate, as the ledger recorded it.
    """
    by_number: dict[str, list[LedgerCharge]] = {}
    for c in ledger.charges:
        by_number.setdefault(c.invoice_no, []).append(c)
    sales = []
    for number, cs in by_number.items():
        paid = ledger.paid.get(number)
        if paid is None or not start <= paid <= end or not config.gst_on(cs[0].invoice_date):
            continue
        sales.append(Sale(number, cs[0].client, paid,
                          sum((c.amount_aud for c in cs), Decimal(0)),
                          sum((c.gst_aud for c in cs), Decimal(0))))
    return sorted(sales, key=lambda s: (s.paid_on, s.number))


@dataclass(frozen=True)
class Bas:
    quarter: Quarter
    start: date  # the quarter's first day, or the GST date of effect if later
    sales: tuple[Sale, ...]
    purchases: tuple[Expense, ...]

    @property
    def g1(self) -> Decimal:
        return sum((s.g1 for s in self.sales), Decimal(0))

    @property
    def gst_1a(self) -> Decimal:
        return sum((s.gst for s in self.sales), Decimal(0))

    @property
    def gst_1b(self) -> Decimal:
        return sum((e.credit for e in self.purchases), Decimal(0))


def make_bas(inputs: BasInputs) -> Bas:
    q, config = inputs.quarter, inputs.config
    start = max(q.start, config.gst_from)
    purchases = sorted((e for e in (*inputs.book.expenses, *inputs.expenses)
                        if start <= e.date <= q.end), key=lambda e: e.date)
    return Bas(q, start, tuple(sales_paid(inputs.ledger, config, start, q.end)),
               tuple(purchases))


def whole_dollars(amount: Decimal) -> str:
    """What the ATO's form takes: whole dollars, the cents dropped."""
    return f"{int(amount):,}"


def late_items(inputs: BasInputs) -> list[str]:
    """Anything dated in a quarter that already has a report but wasn't counted in it.

    An expense recorded after the report was made, or an invoice whose paid
    date falls in that quarter but wasn't in its G1. Listed for the
    accountant to decide; never added to a figure.
    """
    config = inputs.config
    if config.gst_from is None:
        return []
    latest = {r.quarter: r for r in inputs.book.reports}
    lines = []
    for q in inputs.quarters:
        report = latest.get(q.name)
        if report is None:
            continue
        start = max(q.start, config.gst_from)
        for s in sales_paid(inputs.ledger, config, start, q.end):
            if s.number not in report.invoices:
                lines.append(f"  {q.name}  {s.number}  paid {long_date(s.paid_on)}  "
                             f"G1 {s.g1:,.2f}  GST {s.gst:,.2f}")
        for e in (*inputs.book.expenses, *inputs.expenses):
            if start <= e.date <= q.end and (e.recorded is None or e.recorded > report.recorded):
                lines.append(f"  {q.name}  {long_date(e.date)}  {e.supplier}  "
                             f"GST credit {e.credit:,.2f}")
    return lines


def bas_preview(inputs: BasInputs, bas: Bas | None, preview: Path | None) -> list[str]:
    """What the `bas` run prints before asking for `commit`."""
    config = inputs.config
    out = []
    if inputs.expenses:
        sw = max(len(e.supplier) for e in inputs.expenses)
        out.append(f"Expenses to record: {len(inputs.expenses)}")
        for e in inputs.expenses:
            line = (f"  {long_date(e.date):<17}  {e.supplier:<{sw}}  A${e.total_aud:>10,.2f}  "
                    f"GST {e.gst_aud:>8,.2f}  {e.business_pct}%")
            if e.currency != "AUD":
                line += (f"  ({e.currency} {e.total:,.2f} at {e.fx_rate} on "
                         f"{long_date(e.fx_date)})")
            out.append(line)
    else:
        out.append("No expenses in expenses.txt.")
    named = {e.receipt.casefold() for e in (*inputs.book.expenses, *inputs.expenses)}
    forgotten = [name for stem, names in inputs.receipts.items() if stem not in named
                 for name in names]
    if forgotten:
        out += ["", "In Expenses/ but named by no expense (forgotten?)",
                *(f"  {name}" for name in forgotten)]
    if inputs.relative_as_of is not None:
        out += ["", "Recent Notion dates (Yesterday, Last Thursday) read as of "
                    f"{long_date(inputs.relative_as_of)}, the day expenses.txt was saved."]

    if bas is None:
        out += ["", inputs.no_report]
    else:
        out += ["", f"BAS {bas.quarter.name}: {long_date(bas.start)} to "
                    f"{long_date(bas.quarter.end)}, cash basis",
                f"  G1  Total sales          ${whole_dollars(bas.g1):>10}   ({bas.g1:,.2f})",
                f"  1A  GST on sales         ${whole_dollars(bas.gst_1a):>10}   "
                f"({bas.gst_1a:,.2f})",
                f"  1B  GST on purchases     ${whole_dollars(bas.gst_1b):>10}   "
                f"({bas.gst_1b:,.2f})",
                f"  From {len(bas.sales)} invoice{'s' if len(bas.sales) != 1 else ''} paid and "
                f"{len(bas.purchases)} expense{'s' if len(bas.purchases) != 1 else ''}."]
    late = late_items(inputs)
    if late:
        out += ["", "Dated in a quarter already reported, and not counted in its BAS. "
                    "Ask your accountant:", *late]
    if preview is not None:
        out += ["", f"The draft report is open in Finder: {preview}"]
    out += ["", f"On commit, expenses go to {config.year_dir / 'expenses_ledger.csv'}"
                + (f", and the report to {config.year_dir / 'BAS'}" if bas else "")]
    return out


def bas_pdf(base: Path, bas: Bas, config: Config, today: date, draft: bool) -> bytes:
    """The quarter's report: the three figures to type in, then what's behind them."""
    env = template_env(base)
    html = env.get_template("bas.html").render({
        "draft": draft,
        "business": config.raw["business"],
        "abn": config.raw["tax"].get("abn"),
        "quarter": bas.quarter.name,
        "period": f"{long_date(bas.start)} to {long_date(bas.quarter.end)}",
        "made": long_date(today),
        "gst_from": long_date(config.gst_from),
        "figures": [{"label": label, "whole": f"${whole_dollars(amount)}",
                     "cents": f"{amount:,.2f}"}
                    for label, amount in (("G1 Total sales", bas.g1),
                                          ("1A GST on sales", bas.gst_1a),
                                          ("1B GST on purchases", bas.gst_1b))],
        "sales": [{"number": s.number, "client": s.client, "paid_on": long_date(s.paid_on),
                   "total": s.total, "gst": s.gst, "g1": s.g1} for s in bas.sales],
        "purchases": [{"date": long_date(e.date), "supplier": e.supplier, "what": e.what,
                       "total": e.total_aud, "gst": e.gst_aud, "pct": e.business_pct,
                       "credit": e.credit} for e in bas.purchases],
    })
    return weasyprint.HTML(string=html, base_url=str(base / "template")).write_pdf()


def expense_row(e: Expense, recorded: date) -> list[str]:
    row = dict.fromkeys(EXPENSE_COLUMNS, "")
    row.update(row_type="expense", date=e.date.isoformat(), supplier=e.supplier, what=e.what,
               total=str(e.total), currency=e.currency, gst=str(e.gst),
               business_pct=str(e.business_pct), receipt=e.receipt, note=e.note,
               fx_rate=str(e.fx_rate), fx_date=e.fx_date.isoformat() if e.fx_date else "",
               fx_source=e.fx_source, total_aud=f"{e.total_aud:.2f}",
               gst_aud=f"{e.gst_aud:.2f}", recorded=recorded.isoformat())
    return [row[k] for k in EXPENSE_COLUMNS]


def report_row(bas: Bas, recorded: date) -> list[str]:
    row = dict.fromkeys(EXPENSE_COLUMNS, "")
    row.update(row_type="report", recorded=recorded.isoformat(), quarter=bas.quarter.name,
               g1=f"{bas.g1:.2f}", gst_1a=f"{bas.gst_1a:.2f}", gst_1b=f"{bas.gst_1b:.2f}",
               invoices=" ".join(s.number for s in bas.sales))
    return [row[k] for k in EXPENSE_COLUMNS]


def commit_bas(base: Path, inputs: BasInputs, bas: Bas | None, report: bytes | None,
               today: date) -> list[str]:
    """Keep the run: the report first, then the expenses ledger, which goes last.

    Returns the problems found before anything is written. If anything fails
    before the ledger is replaced, the report is removed again.
    """
    config = inputs.config
    book_path = config.year_dir / "expenses_ledger.csv"
    report_path = config.year_dir / "BAS" / f"{bas.quarter.name}.pdf" if bas else None
    problems = []
    current = book_path.read_bytes() if book_path.exists() else None
    if current != inputs.book.raw:
        problems.append("expenses_ledger.csv — changed while the draft was open. Run again, so "
                        "this run is checked against the new version.")
    if report_path is not None and report_path.exists():
        problems.append(f"BAS/{report_path.name} — already exists. To redo it before lodging, "
                        "delete it and run again.")
    if problems:
        return problems

    rows = [expense_row(e, today) for e in inputs.expenses]
    if bas is not None:
        rows.append(report_row(bas, today))
    old = inputs.book.raw if inputs.book.raw is not None else csv_text([EXPENSE_COLUMNS]).encode()
    if not old.endswith(b"\n"):
        old += b"\n"

    made: list[Path] = []
    written = None
    try:
        if report_path is not None:
            if not report_path.parent.exists():
                report_path.parent.mkdir()
                made.append(report_path.parent)
            with open(report_path, "xb") as f:
                written = report_path
                f.write(report)
        replace_atomically(book_path, old + csv_text(rows).encode("utf-8"))
    except BaseException:
        if written is not None:
            written.unlink(missing_ok=True)
        for folder in reversed(made):
            folder.rmdir()
        print("\nThe commit did not finish. The report was removed and expenses_ledger.csv is "
              "unchanged.", file=sys.stderr)
        raise
    try:
        protect(book_path)
    except OSError as exc:
        print(f"expenses_ledger.csv: its committed copy could not be saved ({exc}). The next "
              "commit saves it.", file=sys.stderr)

    print(f"\nexpenses_ledger.csv: {len(inputs.expenses)} expense"
          f"{'s' if len(inputs.expenses) != 1 else ''} recorded.")
    if bas is not None:
        print(f"BAS/{report_path.name}: saved. Type these into the ATO's form: "
              f"G1 ${whole_dollars(bas.g1)}, 1A ${whole_dollars(bas.gst_1a)}, "
              f"1B ${whole_dollars(bas.gst_1b)}.")
    if inputs.expenses:
        try:
            replace_atomically(base / "expenses.txt", pipe_table(inputs.header, []))
            print("expenses.txt: emptied down to its header.")
        except OSError as exc:
            print(f"expenses.txt could not be emptied ({exc}). Delete its rows by hand before "
                  "the next run.", file=sys.stderr)
    return []


def run_bas(base: Path, today: date, ask=input, open_folder=open_in_finder) -> int:
    """One `bas` run: record the pasted expenses and, once a quarter has ended,
    make its report. Like an invoices run, nothing is kept until `commit`."""
    for name in ("invoices_ledger.csv", "expenses_ledger.csv"):
        if not ledger_unchanged(base.parent / name, ask):
            return EXIT_REFUSED
    errors: list[str] = []
    inputs = load_bas(base, today, errors)
    if inputs is None:
        report_errors(errors)
        return EXIT_REFUSED
    bas = make_bas(inputs) if inputs.quarter is not None else None
    if not inputs.expenses and bas is None:
        print("\n".join(bas_preview(inputs, None, None)[:-2]))
        print("\nNothing to record. Nothing was written.")
        return EXIT_DISCARDED

    preview = Path(tempfile.mkdtemp(prefix="bas-preview-"))
    try:
        if bas is not None:
            (preview / f"{bas.quarter.name}.pdf").write_bytes(
                bas_pdf(base, bas, inputs.config, today, draft=True))
        print("\n".join(bas_preview(inputs, bas, preview if bas else None)))
        if bas is not None:
            open_folder(preview)
        try:
            answer = ask("\nType commit to keep them, anything else to discard: ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer.strip() != "commit":
            print("\nDiscarded. Nothing was written.")
            return EXIT_DISCARDED
        report = bas_pdf(base, bas, inputs.config, today, draft=False) if bas else None
        problems = commit_bas(base, inputs, bas, report, today)
        if problems:
            report_errors(problems)
            return EXIT_REFUSED
        return EXIT_COMMITTED
    finally:
        shutil.rmtree(preview, ignore_errors=True)


USAGE = """Usage:
  uv run bookkeeping.py invoices   make this month's invoices
  uv run bookkeeping.py bas        record expenses and make the quarter's BAS report"""


def main(args: list[str] | None = None) -> int:
    args = sys.argv[1:] if args is None else args
    mode = args[0] if len(args) == 1 else None
    if mode not in ("invoices", "bas"):
        print(USAGE, file=sys.stderr)
        return EXIT_REFUSED
    try:
        if mode == "invoices":
            return run(SCRIPT_DIR, date.today())
        return run_bas(SCRIPT_DIR, date.today())
    except KeyboardInterrupt:  # the preview folder is already gone by now
        print("\nStopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
