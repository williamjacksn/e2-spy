import calendar
import contextlib
import datetime as dt
import functools
import io
import json
import logging
import pathlib
import secrets
import signal
import sys
import types
import typing

import flask
import waitress
import werkzeug.exceptions
import whitenoise
import xlsxwriter

from e2_spy import config, tasks, versions
from e2_spy.db import AppDatabase, E2Database

log = logging.getLogger(__name__)

logging.basicConfig(
    filename=str(config.APP_LOG),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
)


def _make_xlsx(
    data: list, col_names: list, headers: list, table_name: str, filename: str
) -> werkzeug.Response:
    output = io.BytesIO()
    workbook_options = {
        "default_date_format": "yyyy-mm-dd",
        "in_memory": True,
    }
    workbook = xlsxwriter.Workbook(output, workbook_options)
    text_wrap = workbook.add_format({"text_wrap": True})
    money = workbook.add_format({"num_format": "$#,##0.00;[Red]$#,##0.00"})
    worksheet = workbook.add_worksheet()
    col_widths = [len(h) for h in headers]
    for i, row in enumerate(data, start=1):
        for j, col_name in enumerate(col_names):
            if col_name in ("amount", "unit_price"):
                col_data = row[col_name]
                worksheet.write_number(i, j, col_data, money)
                col_widths[j] = max(col_widths[j], len(str(col_data)))
            elif col_name == "gl_account":
                col_data = row[col_name]
                worksheet.write(i, j, col_data)
                col_widths[j] = max(10, len(str(col_data)))
            elif col_name == "job_notes":
                col_data = flask.g.db.job_notes_get(row["job_number"])
                worksheet.write_string(i, j, col_data, text_wrap)
                col_widths[j] = 40
            elif col_name == "job_number":
                col_data = row[col_name]
                worksheet.write(i, j, col_data)
                col_widths[j] = max(
                    14, len(col_data)
                )  # 14 is a good width for 'Job Number'
            elif col_name == "part_active":
                col_data = row[col_name]
                worksheet.write(i, j, col_data)
                # column header is 'Active', it is longer than any value (TRUE or FALSE)
                col_widths[j] = 9
            elif col_name == "part_description":
                col_data = row[col_name]
                worksheet.write_string(i, j, col_data)
                col_widths[j] = 100
            else:
                col_data = row[col_name]
                worksheet.write(i, j, col_data)
                col_widths[j] = max(col_widths[j], len(str(col_data)))
    for i, width in enumerate(col_widths):
        worksheet.set_column(i, i, width)
    table_options = {"name": table_name, "columns": [{"header": h} for h in headers]}
    worksheet.add_table(0, 0, len(data), len(headers) - 1, table_options)
    workbook.close()
    response = flask.make_response(output.getvalue())
    response.headers.update(
        {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        }
    )
    return response


def today() -> dt.date:
    """Return the current date in the server's local timezone."""
    return dt.datetime.now(dt.UTC).astimezone().date()


def str_to_date(s: str | None) -> dt.date:
    if s is None:
        s = "1970-01-01"
    return dt.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=dt.UTC).date()


def get_database() -> AppDatabase:
    """Get a connection to the database"""
    return AppDatabase(str(config.APP_DB_PATH))


def get_e2_database(_db: AppDatabase) -> E2Database:
    cnx_details = {
        "server": _db.e2_hostname,
        "user": _db.e2_user,
        "password": _db.e2_password,
        "database": _db.e2_database,
    }
    return E2Database(cnx_details)


app = flask.Flask(__name__)

whitenoise_root = pathlib.Path(__file__).resolve().with_name("static")
app.wsgi_app = whitenoise.WhiteNoise(  # ty:ignore[invalid-assignment]
    app.wsgi_app, root=whitenoise_root, prefix="static/"
)

app_db = get_database()
app_db.migrate()
app.secret_key = app_db.secret_key


@app.errorhandler(werkzeug.exceptions.InternalServerError)
def handle_internal_server_error(e: werkzeug.exceptions.InternalServerError) -> str:
    flask.g.exception = e.original_exception
    return flask.render_template("internal-server-error.html")


@app.before_request
def before_request() -> None:
    log.debug(
        f"{flask.request.method} {flask.request.path} -> {flask.request.endpoint}"
    )
    flask.g.versions = versions
    flask.g.db = get_database()
    flask.session.permanent = True
    flask.g.session_id = flask.session.setdefault("session_id", secrets.token_urlsafe())
    flask.g.unlocked_pages = flask.g.db.get_unlocked_pages(flask.g.session_id)


def page_lock(f: typing.Callable) -> typing.Callable:
    @functools.wraps(f)
    def decorated_function(*args, **kwargs) -> str | werkzeug.Response:  # noqa: ANN002, ANN003
        log.debug(
            f"Checking if session {flask.g.session_id} "
            f"has unlocked page {flask.request.endpoint}"
        )
        if flask.request.endpoint in flask.g.unlocked_pages:
            log.debug("Page is unlocked")
            flask.g.unlocked = True
        else:
            log.debug("Page is locked")
            return flask.render_template("locked-page.html")
        return f(*args, **kwargs)

    return decorated_function


@app.get("/")
def index() -> str | werkzeug.Response:
    """Render the front page"""
    if flask.g.db.e2_database_configured:
        return flask.render_template("index.html")
    return flask.redirect(flask.url_for("settings"))


@app.get("/action-summary")
def action_summary() -> str:
    e2db = get_e2_database(flask.g.db)
    try:
        start_date = str_to_date(flask.request.values.get("start_date"))
    except (TypeError, ValueError):
        start_date = None
    try:
        end_date = str_to_date(flask.request.values.get("end_date"))
    except (TypeError, ValueError):
        end_date = None
    if start_date is None:
        if end_date is None:
            start_date = today().replace(day=1)
            end_date = today()
        else:
            start_date = end_date + dt.timedelta(days=-30)
    else:
        if end_date is None:
            end_date = start_date + dt.timedelta(days=30)
        elif start_date > end_date:
            start_date, end_date = end_date, start_date
    flask.g.start_date = start_date
    flask.g.end_date = end_date
    flask.g.selected_users = flask.request.values.getlist("users")
    flask.g.rows = e2db.action_summary(start_date, end_date, flask.g.selected_users)
    flask.g.available_users = e2db.get_followup_user_code_list()
    return flask.render_template("action-summary.html")


@app.get("/closed-jobs")
def closed_jobs() -> str:
    e2db = get_e2_database(flask.g.db)
    flask.g.rows = e2db.closed_jobs()
    return flask.render_template("closed-jobs.html")


@app.get("/closed-jobs.xlsx")
def closed_jobs_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    rows = e2db.closed_jobs()
    headers = [
        "Job Number",
        "Part Number",
        "Part Description",
        "Order Number",
        "Customer Code",
        "Customer PO Number",
        "Date Closed",
        "Job Notes",
    ]
    col_names = [
        "job_number",
        "part_number",
        "part_description",
        "order_number",
        "customer_code",
        "customer_po_number",
        "date_closed",
        "job_notes",
    ]
    return _make_xlsx(rows, col_names, headers, "ClosedJobs", "Closed Jobs.xlsx")


@app.get("/contacts")
def contacts() -> str:
    e2db = get_e2_database(flask.g.db)
    flask.g.rows = e2db.contacts_list()
    return flask.render_template("contacts.html")


@app.get("/contacts.xlsx")
def contacts_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    rows = e2db.contacts_list()
    headers = [
        "Contact Type",
        "Customer Name",
        "Vendor Name",
        "Contact Name",
        "Phone Number",
        "Email",
        "Title",
    ]
    col_names = [
        "contact_type",
        "customer_name",
        "vendor_name",
        "contact_name",
        "phone_number",
        "email",
        "title",
    ]
    return _make_xlsx(rows, col_names, headers, "Contacts", "Contacts.xlsx")


@app.get("/customers")
def customers() -> str:
    e2db = get_e2_database(flask.g.db)
    flask.g.rows = e2db.customer_list()
    return flask.render_template("customers.html")


@app.get("/customers.xlsx")
def customers_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    rows = e2db.customer_list()
    headers = [
        "Customer ID",
        "Customer Name",
        "Street Address",
        "City",
        "State",
        "ZIP Code",
        "Address Type",
    ]
    col_names = [
        "customer_code",
        "customer_name",
        "street_address",
        "city",
        "state_code",
        "postal_code",
        "address_type",
    ]
    return _make_xlsx(rows, col_names, headers, "Customers", "Customers.xlsx")


@app.get("/days-since-last-activity")
def days_since_last_activity() -> str:
    e2db = get_e2_database(flask.g.db)
    flask.g.rows = e2db.days_since_last_activity()
    return flask.render_template("days-since-last-activity.html")


@app.get("/days-since-last-activity.xlsx")
def days_since_last_activity_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    rows = e2db.days_since_last_activity()
    headers = [
        "Job Number",
        "Part Number",
        "Part Description",
        "Current Step",
        "Next Step",
        "Actual Start Date",
        "Actual End Date",
        "Days Since Last Activity",
        "Job Notes",
    ]
    col_names = [
        "job_number",
        "part_number",
        "part_description",
        "current_step",
        "next_step",
        "actual_start_date",
        "actual_end_date",
        "days_since_last_activity",
        "job_notes",
    ]
    return _make_xlsx(
        rows,
        col_names,
        headers,
        "DaysSinceLastActivity",
        "Days Since Last Activity.xlsx",
    )


@app.get("/income-statements")
@page_lock
def income_statements() -> str:
    try:
        start_date = str_to_date(flask.request.values.get("start_date"))
    except (TypeError, ValueError):
        start_date = None
    try:
        end_date = str_to_date(flask.request.values.get("end_date"))
    except (TypeError, ValueError):
        end_date = None
    if start_date is None:
        if end_date is None:
            start_date = today().replace(day=1)
            end_date = today()
        else:
            start_date = end_date.replace(day=1)
    else:
        if end_date is None:
            end_date = today()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    flask.g.start_date = start_date
    flask.g.end_date = end_date
    flask.g.department = flask.request.values.get("department", "shop")
    e2db = get_e2_database(flask.g.db)
    flask.g.rows = e2db.income_statement(
        flask.g.department, flask.g.start_date, flask.g.end_date
    )
    flask.g.period_list = e2db.period_list(flask.g.start_date, flask.g.end_date)
    flask.g.total = sum(
        [
            row.get("total_amount")
            for row in flask.g.rows
            if row.get("gl_group_code") in ("40", "50", "60", "70", "80", "90", "99")
        ]
    )
    flask.g.revenue_total = sum(
        [
            row.get("total_amount")
            for row in flask.g.rows
            if row.get("gl_group_code") in ("40", "90")
        ]
    )
    flask.g.expense_total = sum(
        [
            row.get("total_amount")
            for row in flask.g.rows
            if row.get("gl_group_code") in ("50", "60", "70", "80", "99")
        ]
    )
    return flask.render_template("income-statements.html")


@app.get("/income-statements.xlsx")
@page_lock
def income_statements_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    department = flask.request.values.get("department", "")
    start_date = str_to_date(flask.request.values.get("start_date"))
    end_date = str_to_date(flask.request.values.get("end_date"))
    rows = e2db.income_statement(department, start_date, end_date)
    headers = ["GL Code", "Account Description", "Account Type", "Amount"]
    col_names = ["gl_account", "description", "account_type", "total_amount"]
    filename = f"Income Statement ({department}, {start_date} to {end_date}).xlsx"
    return _make_xlsx(rows, col_names, headers, "IncomeStatement", filename)


@app.get("/inventory-count-sheet")
def inventory_count_sheet() -> str:
    e2db = get_e2_database(flask.g.db)
    flask.g.selected_product_codes = flask.request.values.getlist("product-code")
    flask.g.include_active_parts = "include-active-parts" in flask.request.values
    flask.g.include_inactive_parts = "include-inactive-parts" in flask.request.values
    if not (flask.g.include_active_parts or flask.g.include_inactive_parts):
        flask.g.include_active_parts = flask.g.include_inactive_parts = True
    flask.g.rows = e2db.inventory_count_sheet(
        flask.g.selected_product_codes,
        flask.g.include_active_parts,
        flask.g.include_inactive_parts,
    )
    flask.g.product_codes = e2db.product_codes()
    return flask.render_template("inventory-count-sheet.html")


@app.get("/inventory-count-sheet.xlsx")
def inventory_count_sheet_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    selected_product_codes = flask.request.values.getlist("product-code")
    include_active_parts = "include-active-parts" in flask.request.values
    include_inactive_parts = "include-inactive-parts" in flask.request.values
    if not (include_active_parts or include_inactive_parts):
        include_active_parts = include_inactive_parts = True
    rows = e2db.inventory_count_sheet(
        selected_product_codes, include_active_parts, include_inactive_parts
    )
    headers = [
        "Part number",
        "Revision",
        "Active",
        "Part description",
        "Product code",
        "Location",
        "Quantity",
    ]
    col_names = [
        "part_number",
        "revision",
        "part_active",
        "part_description",
        "product_code",
        "location",
        "quantity",
    ]
    return _make_xlsx(
        rows, col_names, headers, "InventoryCountSheet", "Inventory Count Sheet.xlsx"
    )


@app.post("/job-notes/form")
def job_notes_form() -> str:
    db: AppDatabase = flask.g.db
    flask.g.job_number = flask.request.values.get("job_number")
    flask.g.job_notes = db.job_notes_get(flask.g.job_number)
    return flask.render_template("job-notes-form.html")


@app.post("/job-notes/in-place")
def job_notes_in_place() -> str:
    db: AppDatabase = flask.g.db
    flask.g.job_number = flask.request.values.get("job_number")
    flask.g.job_notes = flask.request.values.get("notes")
    if flask.g.job_notes:
        db.job_notes_update(flask.g.job_number, flask.g.job_notes)
    else:
        db.job_notes_delete(flask.g.job_number)
    return flask.render_template("job-notes-in-place.html")


@app.get("/job-performance")
def job_performance() -> str:
    e2db = get_e2_database(flask.g.db)
    try:
        start_date = str_to_date(flask.request.values.get("start_date"))
    except (TypeError, ValueError):
        start_date = None
    try:
        end_date = str_to_date(flask.request.values.get("end_date"))
    except (TypeError, ValueError):
        end_date = None
    if start_date is None:
        if end_date is None:
            start_date = today() - dt.timedelta(days=7)
            end_date = today()
        else:
            start_date = end_date + dt.timedelta(days=-7)
    else:
        if end_date is None:
            end_date = start_date + dt.timedelta(days=7)
        elif start_date > end_date:
            start_date, end_date = end_date, start_date
    flask.g.start_date = start_date
    flask.g.end_date = end_date
    flask.g.rows = e2db.job_performance(start_date, end_date)
    return flask.render_template("job-performance.html")


@app.get("/job-performance.xlsx")
def job_performance_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    get_all = flask.request.values.get("get_all") == "true"
    start_date = str_to_date(flask.request.values.get("start_date", "2022-01-01"))
    end_date = str_to_date(flask.request.values.get("end_date", "2022-01-01"))
    rows = e2db.job_performance(start_date, end_date, get_all)
    headers = [
        "Job Number",
        "Part Number",
        "Part Description",
        "Part Revision Date",
        "Product Code",
        "Date Closed",
        "Estimated Hours",
        "Actual Hours",
        "Qty to Make",
        "Performance",
        "Job Notes",
    ]
    col_names = [
        "job_number",
        "part_number",
        "part_description",
        "part_revision_date",
        "product_code",
        "date_closed",
        "total_estimated_hours",
        "total_actual_hours",
        "quantity_to_make",
        "performance",
        "job_notes",
    ]
    if get_all:
        record_range = "all"
    else:
        record_range = f"{start_date} to {end_date}"
    return _make_xlsx(
        rows,
        col_names,
        headers,
        "JobPerformance",
        f"Job Performance ({record_range}).xlsx",
    )


@app.get("/loading-summary")
def loading_summary() -> str:
    """Render the Loading Summary report"""
    e2db = get_e2_database(flask.g.db)
    flask.g.status_options = ("Current", "Future", "Pending")
    flask.g.selected_status_options = flask.request.values.getlist("status")
    if not flask.g.selected_status_options:
        flask.g.selected_status_options = ["Pending"]
    flask.g.work_centers = e2db.get_work_centers_list()
    flask.g.selected_work_centers = flask.request.values.getlist("work-center")
    if not flask.g.selected_work_centers:
        flask.g.selected_work_centers = ["ASSEMBLY"]
    flask.g.rows = e2db.get_loading_summary(
        flask.g.selected_work_centers, flask.g.selected_status_options
    )
    return flask.render_template("loading-summary.html")


@app.get("/loading-summary.xlsx")
def loading_summary_xlsx() -> werkzeug.Response:
    """Generate the Loading Summary report as an Excel file"""
    e2db = get_e2_database(flask.g.db)
    selected_status_options = flask.request.values.getlist("status")
    if not selected_status_options:
        selected_status_options = ["Pending"]
    selected_work_centers = flask.request.values.getlist("work-center")
    if not selected_work_centers:
        selected_work_centers = e2db.get_work_centers_list()
    rows = e2db.get_loading_summary(selected_work_centers, selected_status_options)
    col_names = [
        "step_status",
        "job_number",
        "work_center",
        "priority",
        "part_number",
        "part_description",
        "quantity_to_make",
        "quantity_open",
        "start_date",
        "end_date",
        "due_date",
        "hours_scheduled",
        "next_step",
    ]
    headers = [
        "Status",
        "Job Number",
        "Work Center",
        "Priority",
        "Part Number",
        "Description",
        "Qty to Make",
        "Qty Open",
        "Start Date",
        "End Date",
        "Due Date",
        "Estimated Hours",
        "Next Step",
    ]
    return _make_xlsx(
        rows, col_names, headers, "LoadingSummary", "Loading Summary.xlsx"
    )


@app.post("/lock")
def lock() -> werkzeug.Response:
    endpoint = flask.request.values.get("endpoint")
    log.debug(f"Got a request from session {flask.g.session_id} to lock {endpoint}")
    flask.g.db.lock_page(flask.g.session_id, endpoint)
    flask.g.db.lock_page(flask.g.session_id, f"{endpoint}_xlsx")
    return flask.redirect(flask.url_for("index"))


@app.get("/open-sales-report")
def open_sales_report() -> str:
    e2db = get_e2_database(flask.g.db)
    flask.g.rows = e2db.open_sales_report()
    return flask.render_template("open-sales-report.html")


@app.get("/open-sales-report.xlsx")
def open_sales_report_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    rows = e2db.open_sales_report()
    col_names = [
        "job_number",
        "priority",
        "order_type",
        "status",
        "parent_job_number",
        "part_number",
        "part_description",
        "current_step",
        "quantity_to_make",
        "quantity_open",
        "customer_code",
        "customer_po",
        "sales_amount",
        "order_date",
        "ship_by_date",
        "scheduled_end_date",
        "vendor",
        "vendor_po",
        "po_date",
        "po_due_date",
        "job_notes",
    ]
    headers = [
        "Job Number",
        "Job Priority",
        "Order Type",
        "Hold Status",
        "Parent Job Number",
        "Part Number",
        "Part Description",
        "Current Step",
        "Qty to Make",
        "Qty Open",
        "Customer Code",
        "Customer PO",
        "Sales Amount",
        "Order Date",
        "Ship By Date",
        "Scheduled End Date",
        "Vendor",
        "Vendor PO",
        "PO Date",
        "PO Due Date",
        "Job Notes",
    ]
    return _make_xlsx(
        rows, col_names, headers, "OpenSalesReport", "Open Sales Report.xlsx"
    )


@app.get("/paperless-parts/quote-items")
def paperless_parts_quote_items() -> str:
    start_val = flask.request.values.get("start")
    if start_val is None:
        today_date = today()
        if today_date.isoweekday() < 7:
            start_date = today_date - dt.timedelta(days=today_date.isoweekday())
        else:
            start_date = today_date
    else:
        start_date = str_to_date(start_val)

    end_val = flask.request.values.get("end")
    if end_val is None:
        end_date = start_date + dt.timedelta(days=7)
    else:
        end_date = str_to_date(end_val)

    if start_date > end_date:
        start_date, end_date = end_date, start_date

    db = AppDatabase(str(config.APP_DB_PATH))
    parts = db.paperless_parts_quote_items_parts_in_range(start_date, end_date)

    e2db = get_e2_database(db)
    part_numbers = list({r["part_number"] for r in parts})
    part_dates = e2db.part_dates(part_numbers)

    new_part_numbers = set()
    for r in parts:
        this_pn = r["part_number"]
        quote_sent = r["quote_sent_date"]
        if this_pn not in new_part_numbers:
            if this_pn not in part_dates:
                new_part_numbers.add(this_pn)
            else:
                entered_date = part_dates[this_pn]["entered_date"]
                log.debug(
                    f"{this_pn} quote sent {quote_sent}, part entered {entered_date}"
                )
                if quote_sent < entered_date:
                    new_part_numbers.add(this_pn)
    new_part_count = len(new_part_numbers)
    log.debug(f"New part numbers: {new_part_numbers}")

    return flask.render_template(
        "paperless-parts/quote-items.html",
        ctx={
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
            "parts": parts,
            "part_dates": part_dates,
            "new_part_numbers": new_part_numbers,
            "new_part_count": new_part_count,
        },
    )


@app.get("/paperless-parts/quotes/<int:quote_number>")
def paperless_parts_quotes_detail(quote_number: int) -> list[dict]:
    db: AppDatabase = flask.g.db
    qs = db.paperless_parts_quote_details_list_for_quote(quote_number)
    return [json.loads(q["payload"]) for q in qs]


@app.get("/paperless-parts/quotes/truncate")
def paperless_parts_quotes_dump() -> str:
    flask.g.db.paperless_parts_quote_details_delete_all()
    return "ok"


@app.get("/paperless-parts/sync")
def paperless_parts_sync() -> werkzeug.Response:
    tasks.scheduler.add_job(tasks.paperless_parts_sync)
    return flask.redirect(flask.url_for("index"))


def sales_summary_dates(
    start_date: dt.date | None, end_date: dt.date | None
) -> tuple[dt.date, dt.date]:
    if start_date is None:
        if end_date is None:
            # no start_date or end_date: use the current month
            start_date = today().replace(day=1)
            end_date = start_date.replace(
                day=calendar.monthrange(start_date.year, start_date.month)[1]
            )
        else:
            # end_date without start_date, start at beginning of the month of end_date
            start_date = end_date.replace(day=1)
    else:
        if end_date is None:
            # start_date without end_date: end at end of month of start_date
            end_date = start_date.replace(
                day=calendar.monthrange(start_date.year, start_date.month)[1]
            )
        elif start_date > end_date:
            # start_date must always be earlier than end_date
            start_date, end_date = end_date, start_date
    return start_date, end_date


@app.get("/sales-summary")
def sales_summary() -> str:
    e2db = get_e2_database(flask.g.db)
    try:
        start_date = str_to_date(flask.request.values.get("start_date"))
    except (TypeError, ValueError):
        start_date = None
    try:
        end_date = str_to_date(flask.request.values.get("end_date"))
    except (TypeError, ValueError):
        end_date = None
    start_date, end_date = sales_summary_dates(start_date, end_date)
    flask.g.start_date = start_date
    flask.g.end_date = end_date
    flask.g.rows = e2db.sales_summary(start_date, end_date)
    return flask.render_template("sales-summary.html")


@app.get("/sales-summary.xlsx")
def sales_summary_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    try:
        start_date = str_to_date(flask.request.values.get("start_date"))
    except (TypeError, ValueError):
        start_date = None
    try:
        end_date = str_to_date(flask.request.values.get("end_date"))
    except (TypeError, ValueError):
        end_date = None
    start_date, end_date = sales_summary_dates(start_date, end_date)
    headers = [
        "Invoice Number",
        "Invoice Date",
        "Period",
        "Customer Code",
        "Customer Name",
        "Job Number",
        "Market",
        "Part Number",
        "Revision",
        "Qty Ordered",
        "Qty Shipped",
        "Unit",
        "Unit Price",
        "Product Code",
        "Salesman",
        "Part Description",
        "GL Account",
        "GL Account Description",
        "Amount",
    ]
    col_names = [
        "invoice_number",
        "invoice_date",
        "period",
        "customer_code",
        "customer_name",
        "job_number",
        "market",
        "part_number",
        "revision",
        "qty_ordered",
        "qty_shipped",
        "unit",
        "unit_price",
        "product_code",
        "salesman",
        "part_description",
        "gl_account",
        "gl_account_description",
        "amount",
    ]
    rows = e2db.sales_summary(start_date, end_date)
    return _make_xlsx(
        rows,
        col_names,
        headers,
        "SalesSummary",
        f"Sales Summary ({start_date} to {end_date}).xlsx",
    )


@app.get("/service-vendors")
def service_vendors() -> str:
    e2db = get_e2_database(flask.g.db)
    flask.g.rows = e2db.service_vendors_list()
    return flask.render_template("service-vendors.html")


@app.get("/service-vendors.xlsx")
def service_vendors_xlsx() -> werkzeug.Response:
    e2db = get_e2_database(flask.g.db)
    rows = e2db.service_vendors_list()
    col_names = ["service_code", "vendor_code", "is_default", "lead_time_days"]
    headers = ["Service Code", "Vendor Code", "Is Default", "Lead Time (Days)"]
    return _make_xlsx(
        rows, col_names, headers, "ServiceVendors", "Service Vendors.xlsx"
    )


@app.get("/settings")
def settings() -> str:
    """Render the /settings page"""
    return flask.render_template("settings.html")


@app.post("/settings/paperless-parts")
def settings_paperless_parts() -> werkzeug.Response:
    """Handle a POST request to save settings for Paperless Parts to the database"""
    flask.g.db.paperless_parts_api_key = flask.request.values.get(
        "paperless-parts-api-key"
    )
    return flask.redirect(flask.url_for("settings"))


@app.post("/settings/save")
def settings_save() -> werkzeug.Response:
    """Handle a POST request to save settings to the database"""
    flask.g.db.e2_database = flask.request.values.get("e2-database")
    flask.g.db.e2_hostname = flask.request.values.get("e2-hostname")
    flask.g.db.e2_password = flask.request.values.get("e2-password")
    flask.g.db.e2_user = flask.request.values.get("e2-user")
    return flask.redirect(flask.url_for("index"))


@app.get("/test")
@page_lock
def test() -> str:
    return "OK"


@app.post("/unlock")
def unlock() -> werkzeug.Response:
    endpoint = flask.request.values.get("endpoint", "")
    password = flask.request.values.get("password")
    log.debug(f"Got a request from session {flask.g.session_id} to unlock {endpoint}")
    if flask.g.db.check_page_password(endpoint, password):
        flask.g.db.unlock_page(flask.g.session_id, endpoint)
        flask.g.db.unlock_page(flask.g.session_id, f"{endpoint}_xlsx")
    return flask.redirect(flask.url_for(endpoint))


def main() -> None:
    tasks.scheduler.start()
    tasks.scheduler.add_job(tasks.paperless_parts_sync, "cron", day="*", hour="3")
    waitress.serve(app, port=config.PORT, threads=8)


def handle_sigterm(_signal: int, _frame: types.FrameType | None) -> None:
    sys.exit()


if __name__ == "__main__":
    with open(config.ERR_LOG, "a") as f, contextlib.redirect_stderr(f):
        signal.signal(signal.SIGTERM, handle_sigterm)
        main()
