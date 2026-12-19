"""
CSV time import for a single client (web upload).

Flow: the upload route calls parse_csv() and annotate_rows(), renders a
preview, and carries the importable rows to the confirm route as JSON in a
hidden field. The confirm route calls rows_from_payload() to re-validate
that JSON before inserting anything — never trust the round-trip.

Separate from scripts/import_harvest.py on purpose: that script maps many
clients by name and prompts on the CLI; this one imports into one client
chosen in the UI.

Dates carry no time of day, so entries are stored at 12:00 UTC. Noon keeps
the calendar date the same for any timezone between UTC-12 and UTC+11,
which matters because several views format started_at without converting.
"""
import csv
import io
import math
import re
from datetime import date, datetime, time, timedelta, timezone

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 2000
MAX_MINUTES = 24 * 60
MAX_NOTES = 2000
IMPORT_SOURCE = "csv_upload"

# Normalized header -> canonical field. Normalizing strips everything but
# letters/digits, so "Billable?", "Spent Date" and " HOURS " all match.
HEADER_ALIASES = {
    "date": "date", "day": "date", "spentdate": "date", "workdate": "date",
    "hours": "hours", "duration": "hours", "time": "hours", "hrs": "hours",
    "notes": "notes", "note": "notes", "description": "notes",
    "details": "notes", "desc": "notes",
    "billable": "billable",
    "client": "client",
}

DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d")

TRUE_WORDS = {"yes", "y", "true", "t", "1", "billable", "x"}
FALSE_WORDS = {"no", "n", "false", "f", "0", "nonbillable", "non-billable"}


class CSVImportError(Exception):
    """A problem with the file as a whole (not a single row)."""


def _norm_header(h):
    return re.sub(r"[^a-z0-9]", "", (h or "").lower())


def round_to_15(minutes):
    return int(math.ceil(minutes / 15) * 15)


def parse_date(raw):
    raw = (raw or "").strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def parse_hours(raw):
    """Return minutes (float) from '2.5', '2.50h', '2:30', or None."""
    raw = (raw or "").strip().lower().rstrip("h").strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d+):([0-5]\d)", raw)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    try:
        return float(raw) * 60
    except ValueError:
        return None


def parse_billable(raw):
    """True/False, None for blank (caller applies default), 'bad' for junk."""
    v = (raw or "").strip().lower()
    if not v:
        return None
    if v in TRUE_WORDS:
        return True
    if v in FALSE_WORDS:
        return False
    return "bad"


def _decode(data):
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise CSVImportError("Couldn't read the file's text encoding. Save it as CSV (UTF-8) and try again.")


def parse_csv(data):
    """
    Parse raw CSV bytes. Returns (rows, columns_found).

    Each row: {line, date, minutes, raw_minutes, notes, billable, client,
               errors: [str], warnings: [str]}
    Raises CSVImportError for file-level problems.
    """
    if len(data) > MAX_BYTES:
        raise CSVImportError("File is larger than 2 MB.")
    text = _decode(data)
    if not text.strip():
        raise CSVImportError("File is empty.")

    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        raise CSVImportError("File is empty.")

    colmap = {}
    for idx, h in enumerate(header):
        field = HEADER_ALIASES.get(_norm_header(h))
        if field and field not in colmap:
            colmap[field] = idx

    missing = [f for f in ("date", "hours") if f not in colmap]
    if missing:
        raise CSVImportError(
            "Missing required column(s): " + ", ".join(m.title() for m in missing)
            + ". The first row must be headers, e.g. Date,Hours,Notes,Billable."
        )

    def cell(row, field):
        idx = colmap.get(field)
        if idx is None or idx >= len(row):
            return ""
        return row[idx]

    rows = []
    for line_no, raw_row in enumerate(reader, start=2):
        if not any(c.strip() for c in raw_row):
            continue  # blank line
        if len(rows) >= MAX_ROWS:
            raise CSVImportError(f"More than {MAX_ROWS} rows. Split the file and import in batches.")

        errors, warnings = [], []

        d = parse_date(cell(raw_row, "date"))
        if d is None:
            errors.append(f"Unreadable date '{cell(raw_row, 'date').strip()}'")

        raw_minutes = parse_hours(cell(raw_row, "hours"))
        minutes = None
        if raw_minutes is None:
            errors.append(f"Unreadable hours '{cell(raw_row, 'hours').strip()}'")
        elif raw_minutes <= 0:
            errors.append("Hours must be more than zero")
        elif raw_minutes > MAX_MINUTES:
            errors.append("More than 24 hours in one row")
        else:
            minutes = round_to_15(raw_minutes)

        billable = parse_billable(cell(raw_row, "billable"))
        if billable == "bad":
            errors.append(f"Billable should be yes/no, got '{cell(raw_row, 'billable').strip()}'")
            billable = True
        elif billable is None:
            billable = True

        notes = cell(raw_row, "notes").strip()
        if len(notes) > MAX_NOTES:
            notes = notes[:MAX_NOTES]
            warnings.append("Notes truncated")

        rows.append({
            "line": line_no,
            "date": d,
            "raw_minutes": raw_minutes,
            "minutes": minutes,
            "notes": notes,
            "billable": billable,
            "client": cell(raw_row, "client").strip(),
            "errors": errors,
            "warnings": warnings,
            "selected": not errors,
        })

    if not rows:
        raise CSVImportError("No data rows found under the header.")

    return rows, sorted(colmap.keys())


def started_at_for(d):
    return datetime.combine(d, time(12, 0), tzinfo=timezone.utc)


def annotate_rows(rows, client):
    """
    Add warnings that need the database, and untick rows that are probably
    unwanted. Mutates rows in place.
      - Client column names a different client -> warn, untick
      - Same date + duration + notes already exists for this client -> warn, untick
      - Date falls in an existing invoice's period -> warn, stays ticked
    """
    from app.models import TimeEntry, Invoice

    good = [r for r in rows if not r["errors"]]
    if not good:
        return rows

    lo = min(r["date"] for r in good)
    hi = max(r["date"] for r in good)

    existing = TimeEntry.query.filter(
        TimeEntry.client_id == client.id,
        TimeEntry.started_at >= datetime.combine(lo, time.min, tzinfo=timezone.utc) - timedelta(days=1),
        TimeEntry.started_at <= datetime.combine(hi, time.max, tzinfo=timezone.utc) + timedelta(days=1),
    ).all()
    seen = set()
    for e in existing:
        if e.started_at is None:
            continue
        sa = e.started_at if e.started_at.tzinfo else e.started_at.replace(tzinfo=timezone.utc)
        seen.add((sa.astimezone(timezone.utc).date(), e.duration_minutes,
                  (e.description or "").strip().lower()))

    invoices = Invoice.query.filter(
        Invoice.client_id == client.id,
        Invoice.period_start.isnot(None),
        Invoice.period_end.isnot(None),
        Invoice.period_start <= hi,
        Invoice.period_end >= lo,
    ).all()

    client_name = client.name.strip().lower()
    for r in good:
        if r["client"] and r["client"].lower() != client_name:
            r["warnings"].append(f"Client column says '{r['client']}'")
            r["selected"] = False

        if (r["date"], r["minutes"], r["notes"].lower()) in seen:
            r["warnings"].append("Matches an existing entry")
            r["selected"] = False

        for inv in invoices:
            if inv.period_start <= r["date"] <= inv.period_end:
                r["warnings"].append(
                    f"In period of invoice {inv.invoice_number} ({inv.status}); won't be added to it"
                )
                break

    return rows


def rows_to_payload(rows):
    """Importable rows -> JSON-safe list for the hidden confirm field."""
    return [
        {
            "line": r["line"],
            "date": r["date"].isoformat(),
            "minutes": r["minutes"],
            "notes": r["notes"],
            "billable": bool(r["billable"]),
        }
        for r in rows if not r["errors"]
    ]


def rows_from_payload(payload):
    """Re-validate the round-tripped JSON. Silently drops anything malformed."""
    out = []
    if not isinstance(payload, list):
        return out
    for item in payload[:MAX_ROWS]:
        if not isinstance(item, dict):
            continue
        try:
            d = date.fromisoformat(str(item["date"]))
            minutes = int(item["minutes"])
            line = int(item["line"])
        except (KeyError, ValueError, TypeError):
            continue
        if minutes <= 0 or minutes > MAX_MINUTES or minutes % 15:
            continue
        out.append({
            "line": line,
            "date": d,
            "minutes": minutes,
            "notes": str(item.get("notes") or "")[:MAX_NOTES],
            "billable": bool(item.get("billable", True)),
        })
    return out


TEMPLATE_CSV = (
    "Date,Hours,Notes,Billable\n"
    "2026-12-01,2.5,Server migration,yes\n"
    "12/02/2026,1:15,Follow-up call,yes\n"
    "2026-12-03,0.5,Internal cleanup,no\n"
)
