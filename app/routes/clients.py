from flask import Blueprint, render_template, redirect, url_for, flash, request, Response
from flask_login import login_required
from app import db
from app.models import Client, TimeEntry, Invoice
from app.services.audit import log_event
from app.services import csv_import
from datetime import datetime, timedelta
import calendar
import json

clients_bp = Blueprint("clients", __name__, url_prefix="/clients")


@clients_bp.route("/")
@login_required
def index():
    clients = Client.query.order_by(Client.is_active.desc(), Client.name).all()
    return render_template("clients/index.html", clients=clients)


@clients_bp.route("/new", methods=["GET", "POST"])
@login_required
def new():
    if request.method == "POST":
        client = Client(
            name=request.form.get("name", "").strip(),
            contact_name=request.form.get("contact_name", "").strip(),
            contact_email=request.form.get("contact_email", "").strip(),
            address=request.form.get("address", "").strip(),
            phone=request.form.get("phone", "").strip(),
            billing_mode=request.form.get("billing_mode", "hourly"),
            notes=request.form.get("notes", "").strip(),
            invoice_email_subject=request.form.get("invoice_email_subject", "").strip() or None,
            invoice_email_body=request.form.get("invoice_email_body", "").strip() or None,
        )

        if client.billing_mode == "retainer":
            client.retainer_amount = request.form.get("retainer_amount") or None
            client.retainer_hours = request.form.get("retainer_hours") or None
            client.overage_rate = request.form.get("overage_rate") or None
        else:
            client.hourly_rate = request.form.get("hourly_rate") or None

        if not client.name:
            flash("Client name is required.", "error")
        else:
            db.session.add(client)
            db.session.flush()  # so client.id is available
            log_event(
                "client.created",
                f"Created client '{client.name}' ({client.billing_mode}).",
                entity_type="client",
                entity_id=client.id,
            )
            db.session.commit()
            flash(f"Client '{client.name}' created.", "success")
            return redirect(url_for("clients.index"))

    return render_template("clients/form.html", client=None)


@clients_bp.route("/<int:client_id>/edit", methods=["GET", "POST"])
@login_required
def edit(client_id):
    client = db.get_or_404(Client, client_id)

    if request.method == "POST":
        # Capture pre-edit state to detect deactivation specifically
        was_active = client.is_active

        client.name = request.form.get("name", "").strip()
        client.contact_name = request.form.get("contact_name", "").strip()
        client.contact_email = request.form.get("contact_email", "").strip()
        client.address = request.form.get("address", "").strip()
        client.phone = request.form.get("phone", "").strip()
        client.billing_mode = request.form.get("billing_mode", "hourly")
        client.notes = request.form.get("notes", "").strip()
        client.is_active = request.form.get("is_active") == "on"
        client.auto_invoice = request.form.get("auto_invoice") == "on"
        client.invoice_email_subject = request.form.get("invoice_email_subject", "").strip() or None
        client.invoice_email_body = request.form.get("invoice_email_body", "").strip() or None

        if client.billing_mode == "retainer":
            client.retainer_amount = request.form.get("retainer_amount") or None
            client.retainer_hours = request.form.get("retainer_hours") or None
            client.overage_rate = request.form.get("overage_rate") or None
            client.hourly_rate = None
        else:
            client.hourly_rate = request.form.get("hourly_rate") or None
            client.retainer_amount = None
            client.retainer_hours = None
            client.overage_rate = None

        if not client.name:
            flash("Client name is required.", "error")
        else:
            # Distinguish deactivation from a regular edit so the audit log reads cleanly
            if was_active and not client.is_active:
                log_event(
                    "client.deactivated",
                    f"Deactivated client '{client.name}'.",
                    entity_type="client",
                    entity_id=client.id,
                )
            elif not was_active and client.is_active:
                log_event(
                    "client.reactivated",
                    f"Reactivated client '{client.name}'.",
                    entity_type="client",
                    entity_id=client.id,
                )
            else:
                log_event(
                    "client.updated",
                    f"Updated client '{client.name}'.",
                    entity_type="client",
                    entity_id=client.id,
                )
            db.session.commit()
            flash(f"Client '{client.name}' updated.", "success")
            return redirect(url_for("clients.index"))

    return render_template("clients/form.html", client=client)


@clients_bp.route("/<int:client_id>")
@login_required
def detail(client_id):
    client = db.get_or_404(Client, client_id)

    # Get year/month filter from query params, default to current month
    from datetime import date
    today = date.today()
    year = int(request.args.get("year", today.year))
    month = int(request.args.get("month", today.month))

    month_start = datetime(year, month, 1)
    month_end = datetime(year, month, calendar.monthrange(year, month)[1], 23, 59, 59)

    entries = TimeEntry.query.filter(
        TimeEntry.client_id == client_id,
        TimeEntry.started_at >= month_start,
        TimeEntry.started_at <= month_end,
    ).order_by(TimeEntry.started_at.desc()).all()

    total_minutes = sum(e.duration_minutes or 0 for e in entries if e.ended_at)
    total_hours = total_minutes / 60

    overage_hours = 0
    if client.billing_mode == "retainer" and client.retainer_hours:
        overage_hours = max(0, total_hours - float(client.retainer_hours))

    invoices = Invoice.query.filter_by(client_id=client_id).order_by(
        Invoice.issued_date.desc()
    ).all()

    # Build month navigation
    prev_month = month - 1 if month > 1 else 12
    prev_year = year if month > 1 else year - 1
    next_month = month + 1 if month < 12 else 1
    next_year = year if month < 12 else year + 1

    return render_template(
        "clients/detail.html",
        client=client,
        entries=entries,
        total_hours=round(total_hours, 2),
        overage_hours=round(overage_hours, 2),
        invoices=invoices,
        year=year,
        month=month,
        month_name=datetime(year, month, 1).strftime("%B %Y"),
        prev_month=prev_month,
        prev_year=prev_year,
        next_month=next_month,
        next_year=next_year,
    )


@clients_bp.route("/<int:client_id>/import", methods=["GET", "POST"])
@login_required
def import_hours(client_id):
    """Upload a CSV of hours for this client and show a preview."""
    client = db.get_or_404(Client, client_id)

    if request.method == "POST":
        upload = request.files.get("csv_file")
        if not upload or not upload.filename:
            flash("Choose a CSV file to upload.", "error")
            return redirect(url_for("clients.import_hours", client_id=client.id))

        data = upload.read(csv_import.MAX_BYTES + 1)
        try:
            rows, columns = csv_import.parse_csv(data)
        except csv_import.CSVImportError as e:
            flash(str(e), "error")
            return redirect(url_for("clients.import_hours", client_id=client.id))

        csv_import.annotate_rows(rows, client)
        good = [r for r in rows if not r["errors"]]
        return render_template(
            "clients/import.html",
            client=client,
            rows=rows,
            columns=columns,
            filename=upload.filename,
            payload=json.dumps(csv_import.rows_to_payload(rows)),
            error_count=len(rows) - len(good),
            selected_count=sum(1 for r in good if r["selected"]),
            selected_hours=sum(r["minutes"] for r in good if r["selected"]) / 60,
        )

    return render_template("clients/import.html", client=client, rows=None)


@clients_bp.route("/<int:client_id>/import/confirm", methods=["POST"])
@login_required
def import_hours_confirm(client_id):
    client = db.get_or_404(Client, client_id)

    try:
        payload = json.loads(request.form.get("payload", "[]"))
    except ValueError:
        payload = []
    wanted = set(request.form.getlist("include", type=int))
    rows = [r for r in csv_import.rows_from_payload(payload) if r["line"] in wanted]

    if not rows:
        flash("Nothing selected, so nothing was imported.", "warning")
        return redirect(url_for("clients.import_hours", client_id=client.id))

    entries = []
    for r in rows:
        started_at = csv_import.started_at_for(r["date"])
        entry = TimeEntry(
            client_id=client.id,
            started_at=started_at,
            ended_at=started_at + timedelta(minutes=r["minutes"]),
            duration_minutes=r["minutes"],
            description=r["notes"],
            is_billable=r["billable"],
            imported_from=csv_import.IMPORT_SOURCE,
        )
        db.session.add(entry)
        entries.append(entry)
    db.session.flush()

    total_hours = sum(r["minutes"] for r in rows) / 60
    first = min(r["date"] for r in rows)
    last = max(r["date"] for r in rows)
    log_event(
        "time_entry.imported",
        f"Imported {len(entries)} entries ({total_hours:g}h) for {client.name} from CSV.",
        entity_type="client",
        entity_id=client.id,
        meta={
            "filename": request.form.get("filename", ""),
            "entry_ids": [e.id for e in entries],
            "date_range": [first.isoformat(), last.isoformat()],
        },
    )
    db.session.commit()

    flash(f"Imported {len(entries)} entries ({total_hours:g}h).", "success")
    return redirect(url_for("clients.detail", client_id=client.id, year=last.year, month=last.month))


@clients_bp.route("/<int:client_id>/import/template.csv")
@login_required
def import_template(client_id):
    db.get_or_404(Client, client_id)
    return Response(
        csv_import.TEMPLATE_CSV,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=punch-hours-template.csv"},
    )
