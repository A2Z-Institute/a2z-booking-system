"""A2Z Institute staff-operated scheduling portal.

Staff create and manage appointments while speaking with clients. Students do
not choose slots; any retained student portal is a read-only timetable.
"""

from __future__ import annotations

import hmac
import csv
import io
import json
import os
import re
import secrets
import sqlite3
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from difflib import SequenceMatcher
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from backup_database import BackupError, create_backup
from database import (
    DATABASE_INTEGRITY_ERRORS,
    get_db,
    init_db,
    postgres_url,
    seed_portal_accounts,
    seed_reference_data,
)
from driving_test_pdf import DrivingTestPdfError, parse_driving_test_pdf
from free_slots import WORK_WINDOWS, compute_free_slots, intersect_free_slots
from gemini_insights import (
    GeminiInsightsError,
    gemini_configured,
    generate_booking_insights,
)
from import_clients_xlsx import import_clients
from openai_booking_chat import (
    OpenAIBookingChatError,
    generate_openai_booking_chat,
    openai_chat_configured,
)


IST = timezone(timedelta(hours=5, minutes=30))
ACTIVE_BOOKING_STATUSES = (
    "Pending",
    "Approved",
    "Not Confirmed",
    "Running Late",
    "Arrived",
    "Rescheduled",
    "No Action",
)
STAFF_DAY_START_MINUTES = 6 * 60
STAFF_DAY_END_MINUTES = (18 * 60) + 30
DEFAULT_LUNCH_START = "13:00"
DEFAULT_LUNCH_END = "14:00"
DEFAULT_LUNCH_SOURCE_PREFIX = "default-lunch"
DEFAULT_BREAK_SOURCE_PREFIX = "default-break"
DEFAULT_STAFF_BREAKS = (
    ("breakfast", "Breakfast", "09:00", "09:30"),
    ("lunch", "Lunch", DEFAULT_LUNCH_START, DEFAULT_LUNCH_END),
    ("tea", "Tea Break", "16:30", "17:00"),
)
FINAL_BOOKING_STATUSES = ("Rejected", "Cancelled", "Completed", "No-show")
VISIBLE_BOOKING_STATUSES = {"Approved", "Completed", "No-show", "Running Late"}
DRIVING_TEST_STATUSES = ("Pending", "Passed", "Failed", "Absent", "Postponed")
DRIVING_TEST_FAILED_SECTIONS = (
    "LMV", "MCY", "TRANS", "TRANS T", "TRANS R", "TR", "TR L", "TR R",
    "FL", "CRANE", "EXVTR",
)
DRIVING_TEST_TYPES = ("First attempt", "Retest")
DRIVING_TEST_RESPONSIBILITY_STATUSES = (
    "Not reviewed",
    "Under review",
    "Confirmed",
    "Partially responsible",
    "Not responsible",
)
MIN_PASSWORD_LENGTH = 5
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MANAGED_ROLES = ("student", "booking_agent", "instructor", "admin")
PERMISSION_BITS = {
    "everyone_schedule": 1,
    "write_access": 2,
    "client_database": 4,
    "export_clients": 8,
    "export_appointments": 16,
    "contact_details": 32,
    "client_notes": 64,
    "manage_own_booking_slots": 128,
}
PERMISSION_OPTIONS = (
    ("everyone_schedule", "Everyone's Schedule", "View schedules for every instructor instead of only the linked schedule."),
    ("write_access", "Write Access", "Create and save appointments and other permitted records."),
    ("client_database", "Client Database", "Open and search the client database."),
    ("export_clients", "Export Clients", "Download client data as a CSV file."),
    ("export_appointments", "Export Appointments", "Download appointment data as a CSV file."),
    ("contact_details", "Contact Details", "See client email addresses and phone numbers."),
    ("client_notes", "Client Notes", "See private client notes in staff views."),
    (
        "manage_own_booking_slots",
        "Manage Own Booking Slots",
        "Create, repeat, move, edit, and delete booking slots only on this instructor's own calendar.",
    ),
)
ALL_STAFF_PERMISSIONS = sum(PERMISSION_BITS.values())
DEFAULT_ROLE_PERMISSIONS = {
    "admin": ALL_STAFF_PERMISSIONS,
    "booking_agent": (
        PERMISSION_BITS["everyone_schedule"]
        | PERMISSION_BITS["write_access"]
        | PERMISSION_BITS["client_database"]
        | PERMISSION_BITS["export_clients"]
        | PERMISSION_BITS["contact_details"]
        | PERMISSION_BITS["client_notes"]
    ),
    "instructor": (
        PERMISSION_BITS["client_database"]
        | PERMISSION_BITS["contact_details"]
        | PERMISSION_BITS["client_notes"]
    ),
    "student": 0,
}
BRANCH_TIMEZONE_OPTIONS = (
    ("Asia/Kolkata", "India (Asia/Kolkata)"),
    ("Europe/London", "United Kingdom (Europe/London)"),
    ("UTC", "UTC"),
    ("Asia/Dubai", "United Arab Emirates (Asia/Dubai)"),
    ("Asia/Singapore", "Singapore (Asia/Singapore)"),
    ("Asia/Colombo", "Sri Lanka (Asia/Colombo)"),
    ("Asia/Dhaka", "Bangladesh (Asia/Dhaka)"),
    ("Asia/Kathmandu", "Nepal (Asia/Kathmandu)"),
    ("America/New_York", "US Eastern (America/New_York)"),
    ("America/Chicago", "US Central (America/Chicago)"),
    ("America/Denver", "US Mountain (America/Denver)"),
    ("America/Los_Angeles", "US Pacific (America/Los_Angeles)"),
    ("Australia/Sydney", "Australia Eastern (Australia/Sydney)"),
)
BRANCH_CURRENCY_OPTIONS = (
    ("INR", "Indian rupee (INR)"),
    ("GBP", "Pound sterling (GBP)"),
    ("USD", "US dollar (USD)"),
    ("EUR", "Euro (EUR)"),
    ("AED", "UAE dirham (AED)"),
    ("SGD", "Singapore dollar (SGD)"),
    ("LKR", "Sri Lankan rupee (LKR)"),
    ("BDT", "Bangladeshi taka (BDT)"),
    ("NPR", "Nepalese rupee (NPR)"),
    ("AUD", "Australian dollar (AUD)"),
)
BOOKING_SELECT = """
    SELECT b.id, b.student_name, b.mobile_number, b.student_user_id,
           b.machine_id, b.instructor_id, b.branch_id, b.target_date,
           b.start_time, b.end_time, b.validation_status, b.notes, b.class_number,
           b.instructor_mark,
           b.review_notes, b.reviewed_by, b.reviewed_at, b.cancelled_at,
           b.attendance_recorded_by, b.attendance_recorded_at,
           b.created_at, b.updated_at, b.service_id,
           COALESCE(NULLIF(b.service_name, ''), s.name, m.category)
               AS service_name,
           b.service_price_cents, b.currency,
           b.buffer_before_minutes, b.buffer_after_minutes,
           b.allow_double_booking,
           b.calendar_revision, b.series_id, b.repeat_rule,
           b.series_position, b.series_count,
           m.machine_code, m.category AS machine_category,
           m.location AS machine_location,
           i.name AS instructor_name, br.name AS branch_name,
           u.email AS student_email, u.full_name AS client_profile_name,
           COALESCE(cp.admission_number, '') AS admission_number,
           s.color AS service_color
    FROM bookings b
    JOIN machines m ON m.id = b.machine_id
    JOIN instructors i ON i.id = b.instructor_id
    JOIN branches br ON br.id = b.branch_id
    LEFT JOIN users u ON u.id = b.student_user_id
    LEFT JOIN client_profiles cp ON cp.user_id = u.id
    LEFT JOIN services s ON s.id = b.service_id
"""


app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("A2Z_SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("A2Z_SECURE_COOKIES", "0") == "1",
    A2Z_STUDENT_SELF_BOOKING=(
        os.environ.get("A2Z_STUDENT_SELF_BOOKING", "0") == "1"
    ),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    MAX_CONTENT_LENGTH=6 * 1024 * 1024,
    CSRF_ENABLED=True,
)

login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please sign in to continue."
login_manager.login_message_category = "info"


class User(UserMixin):
    def __init__(self, row):
        self.id = int(row["id"])
        self.username = row["username"]
        self.role = row["role"]
        self.instructor_id = row["instructor_id"]
        self.full_name = row["full_name"] or row["username"]
        self.email = row["email"] or ""
        self.phone = row["phone"] or ""
        self.branch_id = row["branch_id"]
        self.is_super_admin = bool(
            row["is_super_admin"] if "is_super_admin" in row.keys() else False
        )
        self._active = bool(row["is_active"] and row["login_enabled"])
        self.must_change_password = bool(row["must_change_password"])
        raw_permissions = (
            row["permission_mask"] if "permission_mask" in row.keys() else None
        )
        self.permission_mask = (
            DEFAULT_ROLE_PERMISSIONS.get(self.role, 0)
            if raw_permissions is None
            else int(raw_permissions)
        )

    @property
    def is_active(self):
        return self._active

    def has_permission(self, permission):
        if permission == "administrator":
            return self.role == "admin"
        # Every operational staff login must be able to call the customers on
        # its permitted schedule. Older imported accounts can carry a stale
        # permission mask, so contact visibility is a role guarantee rather
        # than an optional per-account flag. Branch filtering still limits
        # which customers and appointments each account can access.
        if permission == "contact_details" and self.role in {
            "admin",
            "booking_agent",
            "instructor",
        }:
            return True
        if self.role == "admin":
            return True
        bit = PERMISSION_BITS.get(permission)
        return bool(bit and self.permission_mask & bit)


def _portal_branch_id():
    """Return the signed-in user's portal, unless they are Super Admin."""
    if current_user.is_authenticated and not current_user.is_super_admin:
        return current_user.branch_id
    return None


def _require_branch_access(branch_id):
    """Reject access to another portal before any record is read or changed."""
    portal_branch_id = _portal_branch_id()
    if (
        portal_branch_id is not None
        and int(branch_id or 0) != int(portal_branch_id or 0)
    ):
        abort(403)


def _require_managed_user_access(user):
    if not user:
        abort(404)
    if "deleted_at" in user.keys() and user["deleted_at"]:
        abort(404)
    _require_branch_access(user["branch_id"])
    if not current_user.is_super_admin and bool(user["is_super_admin"]):
        abort(403)
    if (
        not current_user.is_super_admin
        and user["role"] == "admin"
        and int(user["id"]) != int(current_user.id)
    ):
        abort(403)


@login_manager.user_loader
def load_user(user_id):
    try:
        parsed_id = int(user_id)
    except (TypeError, ValueError):
        return None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (parsed_id,)).fetchone()
    if not row or not row["is_active"] or not row["login_enabled"]:
        return None
    if row["role"] == "instructor":
        with get_db() as conn:
            profile = conn.execute(
                """
                SELECT is_active, verification_status FROM instructors
                WHERE id = ?
                """,
                (row["instructor_id"],),
            ).fetchone()
        if not profile or not profile["is_active"] or profile["verification_status"] != "verified":
            return None
    return User(row)


@login_manager.unauthorized_handler
def unauthorized():
    if request.path.startswith("/api/"):
        return jsonify({"error": "Please sign in to continue."}), 401
    return redirect(url_for("login", next=request.full_path))


def role_required(*roles):
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if current_user.role not in roles:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def permission_required(*permissions):
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if not all(current_user.has_permission(item) for item in permissions):
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def super_admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if current_user.role != "admin" or not current_user.is_super_admin:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _permission_mask_from_form(role):
    if role == "admin":
        return ALL_STAFF_PERMISSIONS
    selected = set(request.form.getlist("permissions"))
    return sum(
        bit for permission, bit in PERMISSION_BITS.items() if permission in selected
    )


def _require_student_self_booking():
    """Hide the retired student booking surface unless explicitly enabled."""
    if not app.config["A2Z_STUDENT_SELF_BOOKING"]:
        abort(404)


def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


@app.before_request
def protect_mutating_requests():
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    if not app.config.get("CSRF_ENABLED", True):
        return None
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not supplied or not expected or not hmac.compare_digest(supplied, expected):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Your session expired. Refresh the page and try again."}), 400
        abort(400, description="Your session expired. Please go back, refresh, and try again.")
    return None


@app.before_request
def require_temporary_password_change():
    """Keep administrator-issued temporary passwords genuinely temporary."""
    if not current_user.is_authenticated or not current_user.must_change_password:
        return None
    allowed = {"account_password", "logout", "static"}
    if request.endpoint in allowed:
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "Change your temporary password before continuing."}), 403
    return redirect(url_for("account_password"))


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'",
    )
    if current_user.is_authenticated:
        response.headers.setdefault("Cache-Control", "private, no-store")
    if app.config["SESSION_COOKIE_SECURE"]:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


@app.context_processor
def shared_template_context():
    return {
        "csrf_token": csrf_token,
        "current_year": datetime.now(IST).year,
        "institute_phone": "+91 96335 79475",
        "student_self_booking_enabled": app.config[
            "A2Z_STUDENT_SELF_BOOKING"
        ],
    }


@app.template_filter("friendly_date")
def friendly_date(value):
    try:
        return date.fromisoformat(str(value)).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return value


@app.template_filter("friendly_time")
def friendly_time(value):
    try:
        return datetime.strptime(str(value)[:5], "%H:%M").strftime("%I:%M %p").lstrip("0")
    except (TypeError, ValueError):
        return value


@app.template_filter("activity_timestamp")
def activity_timestamp(value):
    try:
        timestamp = datetime.fromisoformat(str(value))
    except ValueError:
        return value
    # SQLite's CURRENT_TIMESTAMP is UTC and carries no offset.
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    local_time = timestamp.astimezone(IST)
    clock = local_time.strftime("%I:%M %p").lstrip("0").lower()
    return f"{local_time:%d/%m/%Y} {clock}"


def _role_home():
    if (
        current_user.role in {"admin", "booking_agent", "instructor"}
        and not app.config["A2Z_STUDENT_SELF_BOOKING"]
    ):
        return url_for("calendar_view")
    if current_user.role == "admin":
        return url_for("admin_dashboard")
    if current_user.role == "instructor":
        return url_for("instructor_dashboard")
    if current_user.role == "booking_agent":
        return url_for("calendar_view")
    return url_for("student_dashboard")


def _safe_next_url(candidate):
    if not candidate:
        return None
    parsed = urlsplit(candidate)
    if parsed.scheme or parsed.netloc or not candidate.startswith("/"):
        return None
    return candidate


def _booking_rows(
    conn,
    where="",
    params=(),
    order_by="b.target_date ASC, b.start_time ASC",
    *,
    limit=None,
    offset=0,
):
    query = BOOKING_SELECT
    if where:
        query += f" WHERE {where}"
    query += f" ORDER BY {order_by}"
    values = list(params)
    if limit is not None:
        query += " LIMIT ? OFFSET ?"
        values.extend((int(limit), max(0, int(offset))))
    return [dict(row) for row in conn.execute(query, tuple(values)).fetchall()]


def _booking_count(conn, where="", params=()):
    query = f"SELECT count(*) FROM ({BOOKING_SELECT}"
    if where:
        query += f" WHERE {where}"
    query += ") AS matching_bookings"
    return int(conn.execute(query, tuple(params)).fetchone()[0])


def _audit(conn, event_type, booking_id=None, details=None):
    actor_id = current_user.id if current_user.is_authenticated else None
    conn.execute(
        """
        INSERT INTO audit_events (actor_user_id, booking_id, event_type, details)
        VALUES (?, ?, ?, ?)
        """,
        (actor_id, booking_id, event_type, json.dumps(details or {}, ensure_ascii=True)),
    )


def _driving_test_text(value, label, maximum, *, required=False):
    cleaned = " ".join(str(value or "").split())
    if required and not cleaned:
        raise ValueError(f"Enter {label}.")
    if len(cleaned) > maximum:
        raise ValueError(f"{label.title()} must be {maximum} characters or fewer.")
    return cleaned


def _driving_test_failed_sections_from_form(*, required=False):
    submitted = request.form.getlist("failed_sections")
    if not submitted:
        legacy_value = request.form.get("failed_section")
        if legacy_value:
            submitted = str(legacy_value).split(",")

    selected = {str(value).strip().upper() for value in submitted if str(value).strip()}
    invalid = selected.difference(DRIVING_TEST_FAILED_SECTIONS)
    if invalid:
        raise ValueError("Choose valid failed test sections.")
    ordered = [section for section in DRIVING_TEST_FAILED_SECTIONS if section in selected]
    if required and not ordered:
        raise ValueError("Choose at least one failed test section.")
    return ", ".join(ordered)


def _driving_test_date(value, label="test date", *, required=True):
    cleaned = str(value or "").strip()
    if not cleaned and not required:
        return None
    try:
        return date.fromisoformat(cleaned).isoformat()
    except (TypeError, ValueError):
        raise ValueError(f"Choose a valid {label}.") from None


def _driving_test_rows(conn, clauses=None, params=None, order_by=None):
    where = list(clauses or [])
    values = list(params or [])
    portal_branch_id = _portal_branch_id()
    if portal_branch_id is not None:
        where.append("dt.branch_id = ?")
        values.append(portal_branch_id)
    query = """
        SELECT dt.*, u.full_name AS client_name, u.phone AS client_phone,
               u.email AS client_email,
               COALESCE(cp.admission_number, '') AS admission_number,
               br.name AS branch_name,
               assigned.name AS assigned_instructor_name,
               responsible.name AS responsible_instructor_name,
               COALESCE(reviewer.full_name, reviewer.username) AS reviewer_name
        FROM driving_test_candidates dt
        JOIN users u ON u.id = dt.client_id AND u.role = 'student'
        JOIN branches br ON br.id = dt.branch_id
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        LEFT JOIN instructors assigned ON assigned.id = dt.assigned_instructor_id
        LEFT JOIN instructors responsible ON responsible.id = dt.responsible_instructor_id
        LEFT JOIN users reviewer ON reviewer.id = dt.reviewed_by
    """
    if where:
        query += " WHERE " + " AND ".join(where)
    query += " ORDER BY " + (order_by or "dt.test_date DESC, dt.id DESC")
    return [dict(row) for row in conn.execute(query, values).fetchall()]


def _driving_test_training_histories(conn, attempts):
    """Return booking-derived teaching history, including duplicate client records."""
    if not attempts:
        return {}
    client_ids = sorted({int(item["client_id"]) for item in attempts})
    # Build the client identity indexes once. Previously each candidate ran a
    # separate normalized-phone query across the whole client table, which
    # made the register increasingly slow as more candidates were imported.
    client_index = _driving_test_import_phone_index(conn, active_only=False)
    related_by_client = {
        client_id: _driving_test_related_client_ids_from_index(
            client_id, client_index
        )
        for client_id in client_ids
    }
    booking_client_ids = sorted(
        {related_id for related in related_by_client.values() for related_id in related}
    )
    placeholders = ",".join("?" for _ in booking_client_ids)
    latest_test_date = max(str(item["test_date"]) for item in attempts)
    rows = [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT b.student_user_id, b.instructor_id, i.name AS instructor_name,
                   b.target_date, b.start_time, b.end_time,
                   br.name AS branch_name,
                   COALESCE(NULLIF(b.service_name, ''), s.name, m.category, 'Training')
                       AS service_name
            FROM bookings b
            JOIN instructors i ON i.id = b.instructor_id
            JOIN branches br ON br.id = b.branch_id
            LEFT JOIN services s ON s.id = b.service_id
            LEFT JOIN machines m ON m.id = b.machine_id
            WHERE b.student_user_id IN ({placeholders})
              AND b.validation_status IN ('Approved', 'Completed', 'Arrived', 'No Action')
              AND b.target_date <= ?
            ORDER BY b.target_date, b.start_time, b.id
            """,
            (*booking_client_ids, latest_test_date),
        ).fetchall()
    ]
    by_client = {}
    for row in rows:
        by_client.setdefault(int(row["student_user_id"]), []).append(row)

    histories = {}
    for attempt in attempts:
        related_ids = related_by_client[int(attempt["client_id"])]
        attempt["matched_client_count"] = len(related_ids)
        grouped = {}
        related_bookings = [
            booking
            for related_id in related_ids
            for booking in by_client.get(related_id, [])
        ]
        for booking in related_bookings:
            if str(booking["target_date"]) > str(attempt["test_date"]):
                continue
            instructor_id = int(booking["instructor_id"])
            item = grouped.setdefault(
                instructor_id,
                {
                    "instructor_id": instructor_id,
                    "instructor_name": booking["instructor_name"],
                    "sessions": 0,
                    "total_minutes": 0,
                    "latest_date": "",
                    "services": set(),
                    "branches": set(),
                },
            )
            try:
                start = datetime.strptime(booking["start_time"], "%H:%M")
                finish = datetime.strptime(booking["end_time"], "%H:%M")
                duration = max(0, int((finish - start).total_seconds() // 60))
            except (TypeError, ValueError):
                duration = 0
            item["sessions"] += 1
            item["total_minutes"] += duration
            item["latest_date"] = max(item["latest_date"], str(booking["target_date"]))
            if booking.get("service_name"):
                item["services"].add(str(booking["service_name"]))
            if booking.get("branch_name"):
                item["branches"].add(str(booking["branch_name"]))
        history = sorted(
            grouped.values(),
            key=lambda item: (-item["total_minutes"], -item["sessions"], item["instructor_name"].lower()),
        )
        latest_instructor_id = None
        if history:
            latest_instructor_id = max(
                history, key=lambda item: (item["latest_date"], item["total_minutes"])
            )["instructor_id"]
        for position, item in enumerate(history):
            item["is_primary"] = position == 0
            item["is_latest"] = item["instructor_id"] == latest_instructor_id
            item["hours_label"] = (
                f"{item['total_minutes'] // 60}h {item['total_minutes'] % 60}m"
                if item["total_minutes"] >= 60
                else f"{item['total_minutes']}m"
            )
            item["services"] = sorted(item["services"])
            item["branches"] = sorted(item["branches"])
        histories[int(attempt["id"])] = history
    return histories


def _driving_test_related_client_ids(conn, client_id):
    """Match duplicate cross-branch client records without changing client data.

    A match requires the same normalized candidate name plus either a matching
    phone number or admission number. This keeps family members who share a
    phone separate while allowing a candidate's training history to span
    branch-specific client records.
    """
    current = conn.execute(
        """
        SELECT u.id, u.full_name, u.phone, cp.secondary_phone, cp.admission_number
        FROM users u
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        WHERE u.id = ? AND u.role = 'student'
        """,
        (client_id,),
    ).fetchone()
    if not current:
        return [client_id]

    current = dict(current)
    clean_name, _ = _booking_client_identity_fields(
        current.get("full_name"), current.get("admission_number")
    )
    name_key = " ".join(clean_name.casefold().split())
    phone_keys = set()
    for value in (current.get("phone"), current.get("secondary_phone")):
        phone_keys.update(_driving_test_phone_variants(value))
    verified_phone = _driving_test_verified_phone(
        (current.get("phone"), current.get("secondary_phone"))
    )
    admission_key = " ".join(str(current.get("admission_number") or "").casefold().split())
    if not name_key or (not phone_keys and not admission_key):
        return [client_id]

    phone_sql = (
        "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE({column}, ''), "
        "' ', ''), '-', ''), '(', ''), ')', ''), '+', '')"
    )
    match_clauses = []
    match_values = []
    for phone_key in sorted(phone_keys):
        match_clauses.append(
            f"({phone_sql.format(column='u.phone')} = ? OR "
            f"{phone_sql.format(column='cp.secondary_phone')} = ?)"
        )
        match_values.extend((phone_key, phone_key))
    if admission_key:
        match_clauses.append("lower(trim(COALESCE(cp.admission_number, ''))) = ?")
        match_values.append(admission_key)

    candidates = conn.execute(
        f"""
        SELECT u.id, u.full_name, u.phone, cp.secondary_phone, cp.admission_number
        FROM users u
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        WHERE u.role = 'student' AND ({' OR '.join(match_clauses)})
        ORDER BY u.id
        """,
        match_values,
    ).fetchall()
    related = []
    for candidate_row in candidates:
        candidate = dict(candidate_row)
        candidate_name, _ = _booking_client_identity_fields(
            candidate.get("full_name"), candidate.get("admission_number")
        )
        candidate_name_key = " ".join(candidate_name.casefold().split())
        candidate_phones = set()
        for value in (candidate.get("phone"), candidate.get("secondary_phone")):
            candidate_phones.update(_driving_test_phone_variants(value))
        candidate_admission = " ".join(
            str(candidate.get("admission_number") or "").casefold().split()
        )
        same_phone = bool(phone_keys & candidate_phones)
        same_admission = bool(admission_key and admission_key == candidate_admission)
        similar_admission = _driving_test_admissions_compatible(
            admission_key, candidate_admission
        )
        same_strong_identity = bool(
            same_phone and (same_admission or similar_admission)
        )
        if (verified_phone and same_phone) or same_strong_identity or (
            _driving_test_names_compatible(clean_name, candidate_name)
            and (same_phone or same_admission)
        ):
            related.append(int(candidate["id"]))
    return related or [client_id]


def _driving_test_name_key(value):
    """Return a punctuation-insensitive name used only for import matching."""
    return " ".join(re.findall(r"[\w]+", str(value or "").casefold(), re.UNICODE))


_DRIVING_TEST_VERIFIED_NAME_PHONES = {
    ("chithiramurugan palanivel", "7356514886"),
    ("khalfan k a", "8138823819"),
    ("kurias thomas", "8086277957"),
    ("mohamed ajmal c", "7736461759"),
    ("noel k f", "9037128638"),
    ("fredy antony aby", "7907996473"),
    ("abishek n m", "9895133635"),
    ("snajin rs", "8086469733"),
    ("iqramul haqe n k", "8891506106"),
}


def _driving_test_verified_name_phone(name, phone):
    """Return whether staff explicitly verified this imported identity."""
    digits = _phone_digits(phone)
    local_phone = digits[-10:] if len(digits) >= 10 else digits
    return (_driving_test_name_key(name), local_phone) in _DRIVING_TEST_VERIFIED_NAME_PHONES


def _driving_test_verified_phone(phone_values):
    """Return whether any value is a staff-verified candidate phone."""
    verified_phones = {phone for _, phone in _DRIVING_TEST_VERIFIED_NAME_PHONES}
    for value in phone_values:
        digits = _phone_digits(value)
        if not digits:
            continue
        local_phone = digits[-10:] if len(digits) >= 10 else digits
        if local_phone in verified_phones:
            return True
    return False


def _driving_test_phone_variants(value):
    """Return equivalent Indian phone formats for reliable client matching."""
    digits = _phone_digits(value)
    if len(digits) < 8:
        return set()
    local = digits
    if len(local) == 13 and local.startswith("091"):
        local = local[-10:]
    elif len(local) == 12 and local.startswith("91"):
        local = local[-10:]
    elif len(local) == 11 and local.startswith("0"):
        local = local[1:]
    if len(local) != 10:
        return {digits}
    return {local, f"0{local}", f"91{local}", f"091{local}"}


def _driving_test_admission_key(value):
    """Return a punctuation-insensitive admission identifier."""
    return "".join(
        re.findall(r"[\w]+", str(value or "").casefold(), re.UNICODE)
    )


def _driving_test_admissions_compatible(first, second):
    """Recognize a small typo in otherwise identical admission numbers."""
    first_key = _driving_test_admission_key(first)
    second_key = _driving_test_admission_key(second)
    if not first_key or not second_key:
        return False
    if first_key == second_key:
        return True
    if min(len(first_key), len(second_key)) < 8:
        return False
    return SequenceMatcher(None, first_key, second_key).ratio() >= 0.90


def _driving_test_names_compatible(imported_name, client_name):
    """Allow harmless initials differences while rejecting a different person."""
    imported_key = _driving_test_name_key(imported_name)
    client_key = _driving_test_name_key(client_name)
    if not imported_key or not client_key:
        return False
    if imported_key == client_key:
        return True
    imported_parts = imported_key.split()
    client_parts = client_key.split()
    if bool(
        imported_parts[0] == client_parts[0]
        and (
            imported_parts[: len(client_parts)] == client_parts
            or client_parts[: len(imported_parts)] == imported_parts
        )
    ):
        return True
    imported_compact = "".join(imported_parts)
    client_compact = "".join(client_parts)
    return SequenceMatcher(None, imported_compact, client_compact).ratio() >= 0.84


def _driving_test_duplicate_identity_key(record):
    """Return a strong identity key for harmless duplicate client records."""
    clean_name, _ = _booking_client_identity_fields(
        record.get("full_name"), record.get("admission_number")
    )
    name_key = _driving_test_name_key(clean_name)
    admission_key = _driving_test_admission_key(record.get("admission_number"))
    return (name_key, admission_key) if name_key and admission_key else None


def _driving_test_import_phone_index(conn, *, active_only=True):
    """Load clients once so imports and histories avoid per-client scans."""
    values = []
    scope_clause = ""
    portal_branch_id = _portal_branch_id()
    if portal_branch_id is not None:
        scope_clause = " AND u.branch_id = ?"
        values.append(portal_branch_id)
    active_clause = " AND u.is_active = 1" if active_only else ""
    rows = conn.execute(
        f"""
        SELECT u.id, u.full_name, u.phone, u.branch_id, br.name AS branch_name,
               cp.secondary_phone, cp.admission_number
        FROM users u
        JOIN branches br ON br.id = u.branch_id
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        WHERE u.role = 'student' {active_clause} {scope_clause}
        ORDER BY u.id
        """,
        values,
    ).fetchall()
    phone_index = {}
    admission_index = {}
    records_by_id = {}
    for row in rows:
        record = dict(row)
        records_by_id[int(record["id"])] = record
        variants = set()
        variants.update(_driving_test_phone_variants(record.get("phone")))
        variants.update(_driving_test_phone_variants(record.get("secondary_phone")))
        for variant in variants:
            phone_index.setdefault(variant, []).append(record)
        admission_key = " ".join(
            str(record.get("admission_number") or "").casefold().split()
        )
        if admission_key:
            admission_index.setdefault(admission_key, []).append(record)
    return {
        "phones": phone_index,
        "admissions": admission_index,
        "records": records_by_id,
    }


def _driving_test_related_client_ids_from_index(client_id, client_index):
    """Resolve duplicate client records without another full database scan."""
    current = client_index["records"].get(int(client_id))
    if not current:
        return [int(client_id)]
    clean_name, _ = _booking_client_identity_fields(
        current.get("full_name"), current.get("admission_number")
    )
    name_key = " ".join(clean_name.casefold().split())
    phone_keys = set()
    for value in (current.get("phone"), current.get("secondary_phone")):
        phone_keys.update(_driving_test_phone_variants(value))
    verified_phone = _driving_test_verified_phone(
        (current.get("phone"), current.get("secondary_phone"))
    )
    admission_key = " ".join(
        str(current.get("admission_number") or "").casefold().split()
    )
    if not name_key or (not phone_keys and not admission_key):
        return [int(client_id)]

    candidates = {}
    for phone_key in phone_keys:
        for record in client_index["phones"].get(phone_key, []):
            candidates[int(record["id"])] = record
    if admission_key:
        for record in client_index["admissions"].get(admission_key, []):
            candidates[int(record["id"])] = record

    related = []
    for candidate_id in sorted(candidates):
        candidate = candidates[candidate_id]
        candidate_name, _ = _booking_client_identity_fields(
            candidate.get("full_name"), candidate.get("admission_number")
        )
        candidate_phones = set()
        for value in (candidate.get("phone"), candidate.get("secondary_phone")):
            candidate_phones.update(_driving_test_phone_variants(value))
        candidate_admission = " ".join(
            str(candidate.get("admission_number") or "").casefold().split()
        )
        same_phone = bool(phone_keys & candidate_phones)
        same_admission = bool(admission_key and admission_key == candidate_admission)
        similar_admission = _driving_test_admissions_compatible(
            admission_key, candidate_admission
        )
        same_strong_identity = bool(same_phone and (same_admission or similar_admission))
        if (verified_phone and same_phone) or same_strong_identity or (
            _driving_test_names_compatible(clean_name, candidate_name)
            and (same_phone or same_admission)
        ):
            related.append(candidate_id)
    return related or [int(client_id)]


def _driving_test_import_client(conn, candidate, phone_index=None):
    """Match a PDF candidate by phone, then verify the candidate name.

    The PDF application number is a government identifier and is not the A2Z
    admission number. A unique phone match is selected automatically. The
    candidate name is used only to resolve multiple records with that phone;
    unresolved ambiguity is deliberately left for manual review.
    """
    imported_name = candidate.get("candidate_name")
    phone = _phone_digits(candidate.get("phone"))
    if not _driving_test_name_key(imported_name) or len(phone) < 8:
        return None
    phone_variants = _driving_test_phone_variants(phone)
    if phone_index is not None:
        matches_by_id = {}
        for variant in phone_variants:
            for record in phone_index["phones"].get(variant, []):
                matches_by_id[int(record["id"])] = record
        phone_matches = [matches_by_id[key] for key in sorted(matches_by_id)]
    else:
        phone_sql = (
            "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE({column}, ''), "
            "' ', ''), '-', ''), '(', ''), ')', ''), '+', '')"
        )
        variant_clauses = []
        values = []
        for phone_variant in sorted(phone_variants):
            variant_clauses.append(
                f"({phone_sql.format(column='u.phone')} = ? OR "
                f"{phone_sql.format(column='cp.secondary_phone')} = ?)"
            )
            values.extend((phone_variant, phone_variant))
        scope_clause = ""
        portal_branch_id = _portal_branch_id()
        if portal_branch_id is not None:
            scope_clause = " AND u.branch_id = ?"
            values.append(portal_branch_id)
        phone_matches = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT u.id, u.full_name, u.branch_id, br.name AS branch_name,
                       cp.admission_number
                FROM users u
                JOIN branches br ON br.id = u.branch_id
                LEFT JOIN client_profiles cp ON cp.user_id = u.id
                WHERE u.role = 'student' AND u.is_active = 1
                  AND ({' OR '.join(variant_clauses)})
                  {scope_clause}
                ORDER BY u.id
                """,
                values,
            ).fetchall()
        ]
    if not phone_matches:
        return None
    if len(phone_matches) == 1:
        return phone_matches[0]

    # Identical name + admission records are harmless duplicate client copies.
    # Select a stable representative; related-client history will combine all
    # of their bookings without deleting or modifying either client record.
    candidates = phone_matches
    if _driving_test_verified_name_phone(imported_name, phone):
        return min(candidates, key=lambda item: int(item["id"]))

    admission_keys = {
        _driving_test_admission_key(item.get("admission_number"))
        for item in candidates
        if _driving_test_admission_key(item.get("admission_number"))
    }
    if len(admission_keys) == 1 and all(
        _driving_test_admission_key(item.get("admission_number")) in admission_keys
        for item in candidates
    ):
        return min(candidates, key=lambda item: int(item["id"]))

    first_admission = candidates[0].get("admission_number")
    near_admission_group = bool(first_admission) and all(
        _driving_test_admissions_compatible(
            first_admission, item.get("admission_number")
        )
        for item in candidates[1:]
    )
    if near_admission_group:
        clear_name_matches = []
        for item in candidates:
            clean_name, _ = _booking_client_identity_fields(
                item.get("full_name"), item.get("admission_number")
            )
            if _driving_test_names_compatible(imported_name, clean_name):
                clear_name_matches.append(item)
        if clear_name_matches:
            return min(clear_name_matches, key=lambda item: int(item["id"]))

    duplicate_keys = {
        key
        for key in (_driving_test_duplicate_identity_key(item) for item in candidates)
        if key
    }
    if len(duplicate_keys) == 1 and all(
        _driving_test_duplicate_identity_key(item) in duplicate_keys
        for item in candidates
    ):
        return min(candidates, key=lambda item: int(item["id"]))

    # The phone is shared by multiple client records. Use the name only to
    # disambiguate; never silently choose when more than one candidate remains.
    name_matches = []
    for record in candidates:
        clean_name, _ = _booking_client_identity_fields(
            record.get("full_name"), record.get("admission_number")
        )
        if _driving_test_names_compatible(imported_name, clean_name):
            name_matches.append(record)
    if len(name_matches) == 1:
        return name_matches[0]
    if name_matches:
        first_name, _ = _booking_client_identity_fields(
            name_matches[0].get("full_name"), name_matches[0].get("admission_number")
        )
        if all(
            _driving_test_names_compatible(
                first_name,
                _booking_client_identity_fields(
                    item.get("full_name"), item.get("admission_number")
                )[0],
            )
            for item in name_matches[1:]
        ):
            return min(name_matches, key=lambda item: int(item["id"]))
    return None


def _driving_test_import_storage():
    storage = Path(app.instance_path) / "driving_test_imports"
    storage.mkdir(parents=True, exist_ok=True)
    return storage


def _save_driving_test_import(payload, pdf_content):
    token = secrets.token_urlsafe(24)
    storage = _driving_test_import_storage()
    payload["token"] = token
    payload["created_by"] = int(current_user.id)
    payload["created_at"] = datetime.now(timezone.utc).isoformat()
    payload["confirmed"] = False
    (storage / f"{token}.json").write_text(
        json.dumps(payload, ensure_ascii=True), encoding="utf-8"
    )
    (storage / f"{token}.pdf").write_bytes(pdf_content)
    return token


def _load_driving_test_import(token):
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", str(token or "")):
        raise ValueError("This PDF preview link is invalid.")
    path = _driving_test_import_storage() / f"{token}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise ValueError("This PDF preview has expired. Upload the form again.") from None
    if int(payload.get("created_by") or 0) != int(current_user.id):
        abort(403)
    try:
        created_at = datetime.fromisoformat(payload["created_at"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("This PDF preview is invalid.") from None
    if datetime.now(timezone.utc) - created_at > timedelta(hours=8):
        raise ValueError("This PDF preview has expired. Upload the form again.")
    return payload, path


def _parse_resource_ids(machine_value, instructor_value):
    try:
        machine_id = int(machine_value)
        instructor_id = int(instructor_value)
        if machine_id < 1 or instructor_id < 1:
            raise ValueError
        return machine_id, instructor_id
    except (TypeError, ValueError):
        raise ValueError("Choose a valid machine and instructor.") from None


def _parse_service_ids(raw_value):
    if raw_value in (None, "", []):
        return []
    if isinstance(raw_value, str):
        try:
            decoded = json.loads(raw_value)
            values = decoded if isinstance(decoded, list) else raw_value.split(",")
        except json.JSONDecodeError:
            values = raw_value.split(",")
    elif isinstance(raw_value, (list, tuple)):
        values = raw_value
    else:
        values = [raw_value]
    service_ids = []
    for value in values:
        try:
            service_id = int(value)
        except (TypeError, ValueError):
            raise ValueError("Choose valid training services.") from None
        if service_id < 1 or service_id in service_ids:
            raise ValueError("Choose valid training services.")
        service_ids.append(service_id)
    if len(service_ids) > 6:
        raise ValueError("Choose no more than six services in one appointment.")
    return service_ids


def _service_catalog(conn, branch_id, instructor_id=None):
    params = [branch_id]
    instructor_clause = ""
    if instructor_id:
        instructor_clause = """
            AND (
                NOT EXISTS (
                    SELECT 1 FROM service_instructors si0
                    WHERE si0.service_id = s.id
                )
                OR EXISTS (
                    SELECT 1 FROM service_instructors si1
                    WHERE si1.service_id = s.id AND si1.instructor_id = ?
                )
            )
        """
        params.append(instructor_id)
    rows = [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT s.* FROM services s
            WHERE s.branch_id = ? AND s.is_active = 1
            {instructor_clause}
            ORDER BY lower(COALESCE(s.category, '')), lower(s.name)
            """,
            params,
        ).fetchall()
    ]
    if not rows:
        return []
    service_ids = [row["id"] for row in rows]
    placeholders = ",".join("?" for _ in service_ids)
    machine_map = {service_id: [] for service_id in service_ids}
    for row in conn.execute(
        f"""
        SELECT service_id, machine_id FROM service_machines
        WHERE service_id IN ({placeholders}) ORDER BY machine_id
        """,
        service_ids,
    ).fetchall():
        machine_map[row["service_id"]].append(row["machine_id"])
    instructor_map = {service_id: [] for service_id in service_ids}
    for row in conn.execute(
        f"""
        SELECT service_id, instructor_id FROM service_instructors
        WHERE service_id IN ({placeholders}) ORDER BY instructor_id
        """,
        service_ids,
    ).fetchall():
        instructor_map[row["service_id"]].append(row["instructor_id"])
    field_map = {service_id: [] for service_id in service_ids}
    for field in conn.execute(
        f"""
        SELECT * FROM service_intake_fields
        WHERE service_id IN ({placeholders}) AND is_active = 1
        ORDER BY service_id, sort_order, id
        """,
        service_ids,
    ).fetchall():
        item = dict(field)
        try:
            item["options"] = json.loads(item.get("options_json") or "[]")
        except json.JSONDecodeError:
            item["options"] = []
        field_map[item["service_id"]].append(item)
    for row in rows:
        row["category"] = (row.get("category") or "SERVICES").strip() or "SERVICES"
        row["machine_ids"] = machine_map[row["id"]]
        row["instructor_ids"] = instructor_map[row["id"]]
        row["intake_fields"] = field_map[row["id"]]
        row["weekday_numbers"] = [
            int(value)
            for value in (row.get("available_weekdays") or "").split(",")
            if value.strip().isdigit()
        ]
    return rows


def _selected_services(
    conn,
    branch_id,
    service_ids,
    *,
    instructor_id=None,
    machine_id=None,
    target=None,
    enforce_instructor_assignment=True,
):
    if not service_ids:
        return []
    placeholders = ",".join("?" for _ in service_ids)
    rows = [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT * FROM services
            WHERE id IN ({placeholders}) AND branch_id = ? AND is_active = 1
            """,
            (*service_ids, branch_id),
        ).fetchall()
    ]
    by_id = {row["id"]: row for row in rows}
    if len(by_id) != len(service_ids):
        raise ValueError("One of those services is no longer available.")
    ordered = [by_id[service_id] for service_id in service_ids]
    for service in ordered:
        if target is not None:
            weekdays = {
                int(value)
                for value in (service.get("available_weekdays") or "").split(",")
                if value.strip().isdigit()
            }
            if target.weekday() not in weekdays:
                raise ValueError(f"{service['name']} is not bookable on that day.")
        if instructor_id is not None and enforce_instructor_assignment:
            mapped = conn.execute(
                "SELECT count(*) FROM service_instructors WHERE service_id = ?",
                (service["id"],),
            ).fetchone()[0]
            if mapped and not conn.execute(
                """
                SELECT 1 FROM service_instructors
                WHERE service_id = ? AND instructor_id = ?
                """,
                (service["id"], instructor_id),
            ).fetchone():
                raise ValueError(f"{service['name']} is not offered by that instructor.")
        if machine_id is not None:
            mapped = conn.execute(
                "SELECT count(*) FROM service_machines WHERE service_id = ?",
                (service["id"],),
            ).fetchone()[0]
            if mapped and not conn.execute(
                """
                SELECT 1 FROM service_machines
                WHERE service_id = ? AND machine_id = ?
                """,
                (service["id"], machine_id),
            ).fetchone():
                raise ValueError("Choose equipment that supports every selected service.")
    return ordered


def _validate_intake(conn, services, raw_answers):
    if not services:
        return [], 0, 0
    service_ids = [service["id"] for service in services]
    placeholders = ",".join("?" for _ in service_ids)
    fields = [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT * FROM service_intake_fields
            WHERE service_id IN ({placeholders}) AND is_active = 1
            ORDER BY service_id, sort_order, id
            """,
            service_ids,
        ).fetchall()
    ]
    answers = raw_answers if isinstance(raw_answers, dict) else {}
    values = []
    duration_adjustment = 0
    price_adjustment = 0
    truthy = {"1", "true", "yes", "on"}
    for field in fields:
        raw = answers.get(str(field["id"]), answers.get(field["field_key"], ""))
        if isinstance(raw, (dict, list)):
            raw = json.dumps(raw, ensure_ascii=False)
        value = str(raw or "").strip()
        if field["field_type"] == "checkbox":
            checked = value.lower() in truthy
            value = "Yes" if checked else ""
            if field["is_required"] and not checked:
                raise ValueError(f"Complete the required field: {field['label']}.")
        elif field["is_required"] and not value:
            raise ValueError(f"Complete the required field: {field['label']}.")
        if field["field_type"] == "select" and value:
            try:
                choices = json.loads(field["options_json"] or "[]")
            except json.JSONDecodeError:
                choices = []
            if value not in choices:
                raise ValueError(f"Choose a valid option for {field['label']}.")
        if len(value) > 1500:
            raise ValueError(f"Keep {field['label']} under 1,500 characters.")
        if value:
            duration_adjustment += int(field["duration_adjustment_minutes"] or 0)
            price_adjustment += int(field["price_adjustment_cents"] or 0)
        values.append(
            {
                "field_id": field["id"],
                "field_key": field["field_key"],
                "field_label": field["label"],
                "value_text": value or None,
            }
        )
    return values, duration_adjustment, price_adjustment


def _minutes_to_time(value):
    value = max(0, min(23 * 60 + 59, int(value)))
    return f"{value // 60:02d}:{value % 60:02d}"


def _free_with_padding(bookings, work_windows, before_minutes, after_minutes):
    expanded = []
    for booking in bookings:
        start = _time_to_minutes(booking["start_time"])
        end = _time_to_minutes(booking["end_time"])
        expanded.append(
            {
                "start_time": _minutes_to_time(
                    start - int(booking.get("buffer_before_minutes") or 0)
                ),
                "end_time": _minutes_to_time(
                    end + int(booking.get("buffer_after_minutes") or 0)
                ),
            }
        )
    free = compute_free_slots(expanded, work_windows=work_windows)
    padded = []
    for window in free:
        start = _time_to_minutes(window["start"]) + before_minutes
        end = _time_to_minutes(window["end"]) - after_minutes
        # The calendar works in 15-minute increments. Rounding a gap that
        # starts at :15 or :45 to the next half hour made a visibly free slot
        # fail validation after an adjacent appointment ended.
        start = ((start + 14) // 15) * 15
        if start < end:
            padded.append(
                {"start": _minutes_to_time(start), "end": _minutes_to_time(end)}
            )
    return padded


def _merge_free_windows(windows):
    """Return the union of free/reserved windows without duplicate sessions."""
    intervals = sorted(
        (
            _time_to_minutes(window["start"]),
            _time_to_minutes(window["end"]),
        )
        for window in windows
        if _time_to_minutes(window["start"]) < _time_to_minutes(window["end"])
    )
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [
        {"start": _minutes_to_time(start), "end": _minutes_to_time(end)}
        for start, end in merged
    ]


def _cancel_queued_booking_notifications(conn, booking_id):
    """Stop obsolete messages before an appointment changes state or timing."""
    conn.execute(
        """
        UPDATE notification_queue
        SET status = 'cancelled', locked_at = NULL, next_attempt_at = NULL
        WHERE booking_id = ? AND status = 'queued'
        """,
        (booking_id,),
    )


def _queue_booking_notifications(conn, booking_id, event_type):
    row = conn.execute(
        """
        SELECT b.*, u.email, u.phone,
               COALESCE(cp.reminders_enabled, 1) AS reminders_enabled,
               COALESCE(cp.preferred_channel, br.reminder_channel, 'email')
                   AS preferred_channel
        FROM bookings b
        LEFT JOIN users u ON u.id = b.student_user_id
        LEFT JOIN client_profiles cp ON cp.user_id = b.student_user_id
        LEFT JOIN branches br ON br.id = b.branch_id
        WHERE b.id = ?
        """,
        (booking_id,),
    ).fetchone()
    if not row:
        return
    now = datetime.now(IST)
    appointment_at = datetime.combine(
        date.fromisoformat(row["target_date"]),
        datetime.strptime(row["start_time"], "%H:%M").time(),
        IST,
    )
    _cancel_queued_booking_notifications(conn, booking_id)
    jobs = [(event_type, now)]
    if event_type in {"appointment_approved", "appointment_rescheduled"}:
        for hours in (24, 2):
            scheduled = appointment_at - timedelta(hours=hours)
            if scheduled > now:
                jobs.append((f"reminder_{hours}h", scheduled))
    destinations = {
        "email": (row["email"] or "").strip(),
        "sms": (row["phone"] or row["mobile_number"] or "").strip(),
    }
    preferred = row["preferred_channel"]
    if preferred not in destinations or not destinations[preferred]:
        preferred = "sms" if destinations["sms"] else "email"
    for job_type, scheduled_for in jobs:
        if job_type.startswith("reminder_") and not row["reminders_enabled"]:
            continue
        destination = destinations[preferred]
        if not destination:
            continue
        conn.execute(
            """
            INSERT INTO notification_queue
                (booking_id, channel, event_type, destination, scheduled_for)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(booking_id, channel, event_type, scheduled_for)
            DO UPDATE SET
                destination = excluded.destination,
                status = CASE
                    WHEN notification_queue.status = 'sent' THEN 'sent'
                    ELSE 'queued'
                END,
                attempts = CASE
                    WHEN notification_queue.status = 'sent'
                        THEN notification_queue.attempts
                    ELSE 0
                END,
                last_error = NULL,
                locked_at = NULL,
                next_attempt_at = NULL
            """,
            (
                booking_id,
                preferred,
                job_type,
                destination,
                scheduled_for.isoformat(),
            ),
        )


def _rebuild_booking_reminders(conn, booking_id):
    """Refresh future reminders after contact, channel, or opt-out changes."""
    conn.execute(
        """
        UPDATE notification_queue
        SET status = 'cancelled', locked_at = NULL, next_attempt_at = NULL
        WHERE booking_id = ? AND status = 'queued'
          AND event_type LIKE ?
        """,
        (booking_id, "reminder_%"),
    )
    row = conn.execute(
        """
        SELECT b.*, u.email, u.phone,
               COALESCE(cp.reminders_enabled, 1) AS reminders_enabled,
               COALESCE(cp.preferred_channel, br.reminder_channel, 'email')
                   AS preferred_channel
        FROM bookings b
        LEFT JOIN users u ON u.id = b.student_user_id
        LEFT JOIN client_profiles cp ON cp.user_id = b.student_user_id
        LEFT JOIN branches br ON br.id = b.branch_id
        WHERE b.id = ?
        """,
        (booking_id,),
    ).fetchone()
    if (
        not row
        or row["validation_status"] != "Approved"
        or not row["reminders_enabled"]
    ):
        return

    now = datetime.now(IST)
    appointment_at = datetime.combine(
        date.fromisoformat(row["target_date"]),
        datetime.strptime(row["start_time"], "%H:%M").time(),
        IST,
    )
    destinations = {
        "email": (row["email"] or "").strip(),
        "sms": (row["phone"] or row["mobile_number"] or "").strip(),
    }
    preferred = row["preferred_channel"]
    if preferred not in destinations or not destinations[preferred]:
        preferred = "sms" if destinations["sms"] else "email"
    destination = destinations[preferred]
    if not destination:
        return

    for hours in (24, 2):
        scheduled = appointment_at - timedelta(hours=hours)
        if scheduled <= now:
            continue
        conn.execute(
            """
            INSERT INTO notification_queue
                (booking_id, channel, event_type, destination, scheduled_for)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(booking_id, channel, event_type, scheduled_for)
            DO UPDATE SET
                destination = excluded.destination,
                status = CASE
                    WHEN notification_queue.status = 'sent' THEN 'sent'
                    ELSE 'queued'
                END,
                attempts = CASE
                    WHEN notification_queue.status = 'sent'
                        THEN notification_queue.attempts
                    ELSE 0
                END,
                last_error = NULL,
                locked_at = NULL,
                next_attempt_at = NULL
            """,
            (
                booking_id,
                preferred,
                f"reminder_{hours}h",
                destination,
                scheduled.isoformat(),
            ),
        )


def _cancel_active_bookings(conn, booking_ids):
    """Cancel selected live bookings with revision and notification safety."""
    cancelled_ids = []
    for booking_id in dict.fromkeys(int(value) for value in booking_ids):
        cursor = conn.execute(
            """
            UPDATE bookings
            SET validation_status = 'Cancelled',
                cancelled_at = CURRENT_TIMESTAMP,
                calendar_revision = calendar_revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND validation_status IN ('Pending', 'Approved')
            """,
            (booking_id,),
        )
        if cursor.rowcount:
            cancelled_ids.append(booking_id)
            _queue_booking_notifications(
                conn, booking_id, "appointment_cancelled"
            )
    return cancelled_ids


def _save_intake_files(conn, booking_id):
    allowed_extensions = {".pdf", ".jpg", ".jpeg", ".png"}
    allowed_types = {"application/pdf", "image/jpeg", "image/png"}
    storage_dir = Path(app.instance_path) / "intake_uploads"
    for field_name, upload in request.files.items():
        if not field_name.startswith("intake_file_") or not upload.filename:
            continue
        try:
            field_id = int(field_name.removeprefix("intake_file_"))
        except ValueError:
            raise ValueError("One of the uploaded files is not linked to a valid question.") from None
        value_row = conn.execute(
            """
            SELECT id FROM booking_intake_values
            WHERE booking_id = ? AND field_id = ?
            """,
            (booking_id, field_id),
        ).fetchone()
        if not value_row:
            raise ValueError("One of the uploaded files is not linked to this appointment.")
        original_name = secure_filename(upload.filename)
        extension = Path(original_name).suffix.lower()
        if extension not in allowed_extensions or upload.mimetype not in allowed_types:
            raise ValueError("Upload a PDF, JPG, or PNG file.")
        content = upload.read(5 * 1024 * 1024 + 1)
        if len(content) > 5 * 1024 * 1024:
            raise ValueError("Keep each uploaded file under 5 MB.")
        storage_dir.mkdir(parents=True, exist_ok=True)
        storage_name = f"{secrets.token_urlsafe(18)}{extension}"
        storage_path = storage_dir / storage_name
        storage_path.write_bytes(content)
        conn.execute(
            """
            UPDATE booking_intake_values
            SET value_text = 'Uploaded file', file_name = ?, file_path = ?,
                mime_type = ?, file_size = ?
            WHERE id = ?
            """,
            (
                original_name,
                str(storage_path),
                upload.mimetype,
                len(content),
                value_row["id"],
            ),
        )


def _validate_booking_date(raw_date, *, enforce_online_window=True):
    try:
        target = date.fromisoformat(raw_date)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid training date.") from None
    if not enforce_online_window:
        return target
    today = datetime.now(IST).date()
    if target < today:
        raise ValueError("Training cannot be booked in the past.")
    if target > today + timedelta(days=90):
        raise ValueError("Bookings open 90 days ahead.")
    return target


def _add_months(value, amount):
    """Move a date by whole months while keeping the closest valid day."""
    month_index = (value.month - 1) + amount
    year = value.year + month_index // 12
    month = (month_index % 12) + 1
    day = min(value.day, monthrange(year, month)[1])
    return date(year, month, day)


def _repeat_dates(start, raw_rule, raw_count):
    """Return bounded dates for staff-created repeating entries."""
    aliases = {
        "": "none",
        "none": "none",
        "daily": "daily",
        "weekdays": "weekdays",
        "daily_weekdays": "weekdays",
        "mwf": "mwf",
        "mon_wed_fri": "mwf",
        "tuth": "tuth",
        "tue_thu": "tuth",
        "weekly": "weekly",
        "fortnightly": "every_2_weeks",
        "every_2_weeks": "every_2_weeks",
        "every_3_weeks": "every_3_weeks",
        "every_4_weeks": "every_4_weeks",
        "every_5_weeks": "every_5_weeks",
        "every_6_weeks": "every_6_weeks",
        "every_8_weeks": "every_8_weeks",
        "monthly": "monthly",
        "every_2_months": "every_2_months",
        "yearly": "yearly",
    }
    rule = aliases.get(str(raw_rule or "none").strip().lower())
    if not rule:
        raise ValueError("Choose a valid repeat pattern.")
    try:
        count = int(raw_count or 1)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid number of occurrences.") from None
    if rule == "none":
        return [start], rule
    if count < 2 or count > 52:
        raise ValueError("Repeating entries can contain between 2 and 52 occurrences.")

    dates = [start]
    current = start
    weekday_sets = {
        "weekdays": {0, 1, 2, 3, 4},
        "mwf": {0, 2, 4},
        "tuth": {1, 3},
    }
    while len(dates) < count:
        if rule == "daily":
            current += timedelta(days=1)
        elif rule in weekday_sets:
            current += timedelta(days=1)
            while current.weekday() not in weekday_sets[rule]:
                current += timedelta(days=1)
        elif rule == "weekly":
            current += timedelta(days=7)
        elif rule.startswith("every_") and rule.endswith("_weeks"):
            current += timedelta(days=7 * int(rule.split("_")[1]))
        elif rule == "monthly":
            current = _add_months(start, len(dates))
        elif rule == "every_2_months":
            current = _add_months(start, 2 * len(dates))
        elif rule == "yearly":
            current = _add_months(start, 12 * len(dates))
        dates.append(current)
    return dates, rule


def _normalise_phone(value):
    value = (value or "").strip()
    if value.startswith("+"):
        prefix, digits = "+", re.sub(r"\D", "", value)
        normalised = prefix + digits
    else:
        normalised = re.sub(r"\D", "", value)
    digit_count = len(re.sub(r"\D", "", normalised))
    if digit_count < 10 or digit_count > 15:
        raise ValueError("Enter a valid phone or WhatsApp number.")
    return normalised


def _time_to_minutes(value):
    try:
        parsed = datetime.strptime(str(value), "%H:%M")
    except (TypeError, ValueError):
        raise ValueError("Choose valid start and end times.") from None
    return parsed.hour * 60 + parsed.minute


def _validate_availability_range(start_time, end_time, *, within_hours=True):
    start_time = str(start_time or "")
    end_time = str(end_time or "")
    start_minutes = _time_to_minutes(start_time)
    end_minutes = _time_to_minutes(end_time)
    if start_minutes % 15 or end_minutes % 15:
        raise ValueError("Availability must use 15-minute increments.")
    if start_minutes >= end_minutes:
        raise ValueError("The end time must be later than the start time.")
    if within_hours and not any(
        start_minutes >= _time_to_minutes(window_start)
        and end_minutes <= _time_to_minutes(window_end)
        for window_start, window_end in WORK_WINDOWS
    ):
        raise ValueError("Keep availability inside institute hours.")
    return start_time, end_time


def _instructor_work_windows(conn, instructor_id, target):
    instructor = conn.execute(
        "SELECT uses_custom_availability FROM instructors WHERE id = ?",
        (instructor_id,),
    ).fetchone()
    if not instructor:
        return []
    if not instructor["uses_custom_availability"]:
        return list(WORK_WINDOWS)
    return [
        (row["start_time"], row["end_time"])
        for row in conn.execute(
            """
            SELECT start_time, end_time FROM instructor_weekly_availability
            WHERE instructor_id = ? AND weekday = ? ORDER BY start_time
            """,
            (instructor_id, target.weekday()),
        ).fetchall()
    ]


def _student_is_assigned(conn, student_id, instructor_id):
    return bool(
        conn.execute(
            """
            SELECT 1 FROM student_instructor_assignments
            WHERE student_user_id = ? AND instructor_id = ? AND is_active = 1
            """,
            (student_id, instructor_id),
        ).fetchone()
    )


def _validate_email(value):
    email = (value or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("Enter a valid email address.")
    return email


def _validate_username(value):
    username = (value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,50}", username):
        raise ValueError("Username must be 3–50 letters, numbers, dots, dashes or underscores.")
    return username


def _validate_full_name(value):
    full_name = " ".join((value or "").split())
    if len(full_name) < 2 or len(full_name) > 100:
        raise ValueError("Enter the person's full name.")
    return full_name


def _optional_email(value):
    value = (value or "").strip()
    return _validate_email(value) if value else None


def _optional_phone(value):
    value = (value or "").strip()
    return _normalise_phone(value) if value else None


def _optional_birthday(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        birthday = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Enter the birthday as a valid date.") from None
    if birthday > datetime.now(IST).date():
        raise ValueError("The birthday cannot be in the future.")
    return birthday.isoformat()


def _bounded_client_text(value, label, limit):
    text = " ".join((value or "").split())
    if len(text) > limit:
        raise ValueError(f"Keep {label} under {limit} characters.")
    return text or None


class DuplicateClientError(ValueError):
    def __init__(self, record):
        self.client_id = record["id"] if record["role"] == "student" else None
        super().__init__(
            "A client or staff record already uses those contact details: "
            f"{record['full_name'] or record['username']}."
        )


class AppointmentConflictError(ValueError):
    pass


def _lock_instructor_day(conn, instructor_id, target):
    """Serialize appointment checks for one instructor/day on PostgreSQL."""
    if postgres_url():
        conn.execute(
            "SELECT pg_advisory_xact_lock(?, ?)",
            (int(instructor_id), int(target.toordinal())),
        )


def _exact_active_appointment(
    conn, student_id, instructor_id, target, start_time, end_time, *,
    machine_id, class_number, service_ids,
):
    """Return a saved appointment matching the request, if one exists."""
    placeholders = ", ".join("?" for _ in ACTIVE_BOOKING_STATUSES)
    candidates = conn.execute(
        f"""
        SELECT id FROM bookings
        WHERE student_user_id = ?
          AND instructor_id = ?
          AND machine_id = ?
          AND target_date = ?
          AND start_time = ?
          AND end_time = ?
          AND class_number = ?
          AND validation_status IN ({placeholders})
        ORDER BY id DESC
        """,
        (
            int(student_id),
            int(instructor_id),
            int(machine_id),
            target.isoformat(),
            start_time,
            end_time,
            class_number,
            *ACTIVE_BOOKING_STATUSES,
        ),
    ).fetchall()
    for booking in candidates:
        saved_services = [
            row["service_id"]
            for row in conn.execute(
                """
                SELECT service_id FROM booking_services
                WHERE booking_id = ? AND service_id IS NOT NULL
                ORDER BY sort_order, id
                """,
                (booking["id"],),
            ).fetchall()
        ]
        if saved_services == service_ids:
            return booking
    return None


class InstructorTransferBlocked(ValueError):
    """Raised when a branch transfer would strand upcoming appointments."""


class InstructorTransferMergeRequired(InstructorTransferBlocked):
    """Raised when a same-name active destination login needs confirmation."""

    def __init__(self, message, duplicate_user_ids):
        super().__init__(message)
        self.duplicate_user_ids = duplicate_user_ids


def _appointment_conflict_message(buffer_before=0, buffer_after=0):
    """Return an actionable staff-calendar conflict explanation."""
    padding = []
    if int(buffer_before or 0):
        padding.append(f"{int(buffer_before)} minutes before")
    if int(buffer_after or 0):
        padding.append(f"{int(buffer_after)} minutes after")
    if padding:
        return (
            "The visible appointment time is free, but its private padding "
            f"({ ' and '.join(padding) }) overlaps another appointment."
        )
    return "This time conflicts with the client, instructor, or equipment schedule."


def _has_covering_booking_slot(
    conn, *, instructor_id, machine_id, target, start_time, end_time
):
    """A blue slot reserves this equipment band for this instructor."""
    target_text = target.isoformat() if hasattr(target, "isoformat") else str(target)
    return bool(
        conn.execute(
            """
            SELECT 1
            FROM booking_slots
            WHERE instructor_id = ? AND machine_id = ? AND target_date = ?
              AND start_time <= ? AND end_time >= ?
            LIMIT 1
            """,
            (instructor_id, machine_id, target_text, start_time, end_time),
        ).fetchone()
    )


def _appointment_conflict_for_range(
    conn,
    *,
    target,
    start_time,
    end_time,
    student_id,
    instructor_id,
    machine_id,
    exclude_booking_id=None,
):
    """Explain the first visible resource conflict for a staff calendar move."""
    active_placeholders = ",".join("?" for _ in ACTIVE_BOOKING_STATUSES)
    exclude_clause = ""
    base_params = [target.isoformat(), end_time, start_time, *ACTIVE_BOOKING_STATUSES]
    if exclude_booking_id is not None:
        exclude_clause = " AND b.id != ?"
        base_params.append(exclude_booking_id)

    checks = [
        ("b.instructor_id = ?", instructor_id, "The destination instructor already has an appointment during this time."),
    ]
    if not _has_covering_booking_slot(
        conn,
        instructor_id=instructor_id,
        machine_id=machine_id,
        target=target,
        start_time=start_time,
        end_time=end_time,
    ):
        checks.append(
            ("b.machine_id = ?", machine_id, "The selected equipment is already booked during this time.")
        )
    checks.append(
        ("b.student_user_id = ?", student_id, "This client already has another appointment during this time.")
    )
    for resource_clause, resource_id, message in checks:
        row = conn.execute(
            f"""
            SELECT b.id
            FROM bookings b
            WHERE b.target_date = ?
              AND b.start_time < ? AND b.end_time > ?
              AND b.validation_status IN ({active_placeholders})
              AND {resource_clause}
              {exclude_clause}
            LIMIT 1
            """,
            (*base_params[:-1], resource_id, base_params[-1])
            if exclude_booking_id is not None
            else (*base_params, resource_id),
        ).fetchone()
        if row:
            return message
    return _appointment_conflict_message()


def _matching_contact_record(
    conn, *, emails=(), phones=(), exclude_user_id=None, branch_id=None
):
    email_values = sorted(
        {str(value).strip().lower() for value in emails if value}
    )
    # Imported client lists frequently contain spaces, brackets or dashes in
    # phone numbers.  A literal comparison lets the same person be created a
    # second time when a booking agent types the number without formatting.
    phone_values = sorted({_phone_digits(value) for value in phones if value})
    contact_clauses = []
    params = [exclude_user_id or -1]
    for email in email_values:
        contact_clauses.append(
            """
            (lower(COALESCE(u.email, '')) = ?
             OR lower(u.username) = ?
             OR lower(COALESCE(cp.secondary_email, '')) = ?)
            """
        )
        params.extend((email, email, email))
    for phone in phone_values:
        contact_clauses.append(
            """
            (REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(u.phone, ''), ' ', ''), '-', ''), '(', ''), ')', ''), '+', '') = ?
             OR REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(cp.secondary_phone, ''), ' ', ''), '-', ''), '(', ''), ')', ''), '+', '') = ?)
            """
        )
        params.extend((phone, phone))
    if not contact_clauses:
        return None
    branch_clause = ""
    if branch_id is not None:
        branch_clause = " AND u.branch_id = ?"
        params.append(branch_id)
    return conn.execute(
        f"""
        SELECT u.id, u.full_name, u.username, u.role
        FROM users u
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        WHERE u.id != ? AND ({" OR ".join(contact_clauses)})
          {branch_clause}
        ORDER BY u.is_active DESC, u.id
        LIMIT 1
        """,
        params,
    ).fetchone()


def _phone_digits(value):
    """Return a display-format independent phone value for client matching."""
    return re.sub(r"\D", "", str(value or ""))


def _indian_phone_key(value):
    """Return one stable key for common Indian phone-number formats."""
    digits = _phone_digits(value)
    if len(digits) == 13 and digits.startswith("091"):
        digits = digits[-10:]
    elif len(digits) == 12 and digits.startswith("91"):
        digits = digits[-10:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[-10:]
    return digits if len(digits) >= 8 else ""


def _client_record_identity(record):
    """Build conservative keys used to present duplicate client rows as one."""
    clean_name, embedded_admission = _booking_client_identity_fields(
        record.get("full_name"), record.get("admission_number")
    )
    phone_keys = {
        key
        for key in (
            _indian_phone_key(record.get("phone")),
            _indian_phone_key(record.get("secondary_phone")),
        )
        if key
    }
    return {
        "name": _driving_test_name_key(clean_name),
        "phones": phone_keys,
        # Older booking imports kept the admission number at the end of the
        # client name instead of in client_profiles.  Treat that extracted
        # value exactly like a stored admission number so every booking and
        # instructor history row is presented under one client.
        "admission": _driving_test_admission_key(
            record.get("admission_number") or embedded_admission
        ),
    }


_VERIFIED_CLIENT_NAME_PHONES = {
    # Staff-confirmed legacy duplicate: one ATHUL PS record contains the
    # mobile number while the older appointment record has no number.
    ("athul ps", "8139832567"),
}


def _client_records_same_person(first, second):
    """Match client identities without merging conflicting admission records.

    Staff use the phone/admission fields as the authoritative client identity.
    Phone formatting differences (+91, 91, a leading zero, spaces and symbols)
    are already removed by ``_indian_phone_key``.
    """
    first_identity = _client_record_identity(first)
    second_identity = _client_record_identity(second)
    shared_phones = first_identity["phones"] & second_identity["phones"]
    if (
        first_identity["admission"]
        and first_identity["admission"] == second_identity["admission"]
    ):
        # Admission numbers can be entered against different people. A shared
        # admission alone cannot override different names without a matching
        # phone. Keep their histories and canonical booking ids separate.
        if (
            first_identity["name"]
            and second_identity["name"]
            and first_identity["name"] != second_identity["name"]
            and not shared_phones
        ):
            return False
        return True
    if shared_phones:
        return True
    if first_identity["name"] != second_identity["name"]:
        return False
    combined_phones = first_identity["phones"] | second_identity["phones"]
    return any(
        name == first_identity["name"] and phone in combined_phones
        for name, phone in _VERIFIED_CLIENT_NAME_PHONES
    )


def _client_identity_key(full_name, phone):
    """The conservative identity rule used for harmless client consolidation."""
    name = " ".join(str(full_name or "").casefold().split())
    phone_digits = _phone_digits(phone)
    return (name, phone_digits) if name and phone_digits else None


def _booking_client_identity_fields(full_name, admission_number):
    """Return clean booking-form fields for both new and imported clients.

    Some historical imports stored an admission number at the end of the
    client's name (for example ``ALWIN TR/1233/24/TC2``). Keep the original
    record intact, but present name and admission number separately when a
    booking agent selects the client.
    """
    name = " ".join(str(full_name or "").split()).strip(" -*")
    admission = " ".join(str(admission_number or "").split())
    if admission:
        suffix = re.compile(rf"\s+{re.escape(admission)}$", re.IGNORECASE)
        return suffix.sub("", name).strip(" -*"), admission

    legacy = re.search(
        # Historic imports may separate the admission number with spaces,
        # underscores or import markers such as ``_x0009_``.
        r"(?:[\s_,;:-]+|^)([A-Za-z]{1,8}\s*/\s*\d{1,8}\s*/\s*(?:\d{2,4}\s*/\s*)?[A-Za-z0-9-]{1,12})$",
        name,
    )
    if not legacy:
        return name, ""
    clean_name = name[:legacy.start()].strip(" -*")
    clean_admission = re.sub(r"\s*/\s*", "/", legacy.group(1)).upper()
    return clean_name or name, clean_admission


def _overwrite_client_from_booking_form(conn, client_id, payload):
    """Persist the authoritative client details entered in the booking form.

    Imported records may contain a placeholder name, a missing phone, or an
    admission number appended to the full name.  Staff correct those values in
    the appointment editor, so saving the appointment must also repair the
    canonical client record instead of restoring stale imported values.
    """
    if not any(
        key in payload
        for key in ("client_full_name", "client_admission_number", "client_phone")
    ):
        return

    row = conn.execute(
        """
        SELECT u.full_name, u.phone, cp.admission_number
        FROM users u
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        WHERE u.id = ? AND u.role = 'student'
        """,
        (client_id,),
    ).fetchone()
    if not row:
        raise ValueError("Choose a valid client.")

    entered_name = str(payload.get("client_full_name") or "").strip()
    entered_admission = str(payload.get("client_admission_number") or "").strip()
    clean_name, embedded_admission = _booking_client_identity_fields(
        entered_name or row["full_name"], entered_admission
    )
    full_name = _validate_full_name(clean_name)
    admission_number = _bounded_client_text(
        entered_admission or embedded_admission or row["admission_number"],
        "admission number",
        100,
    )
    phone = (
        _optional_phone(payload.get("client_phone"))
        if str(payload.get("client_phone") or "").strip()
        else row["phone"]
    )

    conn.execute(
        """
        UPDATE users
        SET full_name = ?, phone = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ? AND role = 'student'
        """,
        (full_name, phone, client_id),
    )
    conn.execute(
        """
        INSERT INTO client_profiles
            (user_id, admission_number, updated_by, updated_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id) DO UPDATE SET
            admission_number = excluded.admission_number,
            updated_by = excluded.updated_by,
            updated_at = CURRENT_TIMESTAMP
        """,
        (client_id, admission_number, current_user.id),
    )


def _related_client_ids(conn, client_id):
    """Return client ids that are unquestionably the same person.

    Exact normalized admission numbers match across branches. Phone numbers
    also ignore +91/91/0 prefixes, spaces and formatting. Branch logins remain
    scoped to their own records; Super Admin can see combined history.
    """
    current = conn.execute(
        """
        SELECT u.id, u.full_name, u.phone, u.branch_id,
               cp.secondary_phone, cp.admission_number
        FROM users u
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        WHERE u.id = ? AND u.role = 'student'
        """,
        (client_id,),
    ).fetchone()
    if not current:
        return []
    current = dict(current)
    identity = _client_record_identity(current)
    verified_name_phone = next(
        (
            phone
            for name, phone in _VERIFIED_CLIENT_NAME_PHONES
            if name == identity["name"]
            and (not identity["phones"] or phone in identity["phones"])
        ),
        "",
    )
    if not identity["phones"] and not identity["admission"] and not verified_name_phone:
        return [client_id]

    phone_sql = (
        "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE({column}, ''), "
        "' ', ''), '-', ''), '(', ''), ')', ''), '+', '')"
    )
    match_clauses = []
    params = []
    for phone in sorted(identity["phones"]):
        variants = {phone, f"0{phone}", f"91{phone}", f"091{phone}"}
        for variant in sorted(variants):
            match_clauses.append(
                f"({phone_sql.format(column='u.phone')} = ? OR "
                f"{phone_sql.format(column='cp.secondary_phone')} = ?)"
            )
            params.extend((variant, variant))
    if identity["admission"]:
        admission_sql = (
            "lower(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(cp.admission_number, ''), "
            "' ', ''), '/', ''), '-', ''), '.', ''))"
        )
        legacy_name_sql = (
            "lower(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(u.full_name, ''), "
            "' ', ''), '/', ''), '-', ''), '.', ''), '_', ''))"
        )
        match_clauses.append(
            f"({admission_sql} = ? OR {legacy_name_sql} LIKE ?)"
        )
        params.extend((identity["admission"], f"%{identity['admission']}%"))
    if verified_name_phone:
        match_clauses.append("lower(trim(COALESCE(u.full_name, ''))) LIKE ?")
        params.append(f"{identity['name']}%")
    if not match_clauses:
        return [client_id]

    branch_clause = ""
    portal_branch_id = _portal_branch_id()
    if portal_branch_id is not None:
        branch_clause = " AND u.branch_id = ?"
        params.append(portal_branch_id)
    rows = conn.execute(
        f"""
        SELECT u.id, u.full_name, u.phone, u.branch_id,
               cp.secondary_phone, cp.admission_number
        FROM users u
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        WHERE u.role = 'student'
          AND ({' OR '.join(match_clauses)})
          {branch_clause}
        ORDER BY id
        """,
        params,
    ).fetchall()
    related = [
        row["id"] for row in rows if _client_records_same_person(current, dict(row))
    ]
    return related or [client_id]


def _canonical_client_id(conn, client_id):
    """Use one stable branch-local client id for future bookings."""
    current = conn.execute(
        "SELECT branch_id FROM users WHERE id = ? AND role = 'student'", (client_id,)
    ).fetchone()
    if not current:
        return client_id
    related = _related_client_ids(conn, client_id)
    if not related:
        return client_id
    placeholders = ",".join("?" for _ in related)
    same_branch = conn.execute(
        f"""
        SELECT id FROM users
        WHERE id IN ({placeholders}) AND branch_id = ?
        ORDER BY id
        """,
        (*related, current["branch_id"]),
    ).fetchone()
    return same_branch["id"] if same_branch else client_id


def _client_absence_summary(conn, client_id):
    """Return retained absence history for one logical client.

    Duplicate records matched by the existing phone/admission-number rules are
    counted together. Historical bookings remain untouched; the booking UI
    presents the stored ``No-show`` status as ``Absent``.
    """
    related_ids = _related_client_ids(conn, client_id) or [client_id]
    placeholders = ",".join("?" for _ in related_ids)
    rows = conn.execute(
        f"""
        SELECT target_date
        FROM bookings
        WHERE student_user_id IN ({placeholders})
          AND validation_status = 'No-show'
        ORDER BY target_date DESC, start_time DESC, id DESC
        """,
        tuple(related_ids),
    ).fetchall()
    count = len(rows)
    return {
        "absence_count": count,
        "absence_limit": 3,
        "absence_action_required": count >= 3,
        "latest_absence_dates": [str(row["target_date"]) for row in rows[:3]],
    }


def _client_admission_number(full_name, admission_number):
    """Return a stored or legacy name-embedded admission number."""
    _clean_name, inferred_admission = _booking_client_identity_fields(
        full_name, admission_number
    )
    return " ".join(str(admission_number or inferred_admission or "").split())


def _client_ids_for_admission(conn, admission_number):
    """Return every client record carrying the same normalized admission number."""
    admission_key = _driving_test_admission_key(admission_number)
    if not admission_key:
        return []
    return [
        int(row["user_id"])
        for row in conn.execute(
            """
            SELECT u.id AS user_id, u.full_name, cp.admission_number
            FROM users u
            LEFT JOIN client_profiles cp ON cp.user_id = u.id
            WHERE u.role = 'student'
            ORDER BY u.id
            """
        ).fetchall()
        if _driving_test_admission_key(
            _client_admission_number(row["full_name"], row["admission_number"])
        ) == admission_key
    ]


def _client_booking_block_status(conn, client_id):
    """Return the admission-number booking block shared by duplicate records."""
    client = conn.execute(
        """
        SELECT u.full_name, cp.admission_number,
               COALESCE(cp.booking_blocked, 0) AS booking_blocked,
               cp.booking_blocked_at,
               COALESCE(actor.full_name, actor.username, '') AS booking_blocked_by_name
        FROM users u
        LEFT JOIN client_profiles cp ON cp.user_id = u.id
        LEFT JOIN users actor ON actor.id = cp.booking_blocked_by
        WHERE u.id = ? AND u.role = 'student'
        """,
        (client_id,),
    ).fetchone()
    if not client:
        return {
            "booking_blocked": False,
            "booking_blocked_admission_number": "",
            "booking_blocked_at": "",
            "booking_blocked_by_name": "",
        }
    client = dict(client)
    client_admission = _client_admission_number(
        client["full_name"], client["admission_number"]
    )
    admission_key = _driving_test_admission_key(client_admission)
    blocked = None
    if admission_key:
        candidates = conn.execute(
            """
            SELECT u.full_name, cp.admission_number, cp.booking_blocked_at,
                   COALESCE(actor.full_name, actor.username, '') AS booking_blocked_by_name
            FROM client_profiles cp
            JOIN users u ON u.id = cp.user_id
            LEFT JOIN users actor ON actor.id = cp.booking_blocked_by
            WHERE cp.booking_blocked = 1
            ORDER BY cp.booking_blocked_at DESC, cp.user_id
            """
        ).fetchall()
        for row in candidates:
            candidate = dict(row)
            candidate_admission = _client_admission_number(
                candidate["full_name"], candidate["admission_number"]
            )
            if _driving_test_admission_key(candidate_admission) == admission_key:
                candidate["admission_number"] = candidate_admission
                blocked = candidate
                break
    elif client["booking_blocked"]:
        client["admission_number"] = client_admission
        blocked = client
    return {
        "booking_blocked": bool(blocked),
        "booking_blocked_admission_number": str(blocked["admission_number"] or "") if blocked else "",
        "booking_blocked_at": str(blocked["booking_blocked_at"] or "") if blocked else "",
        "booking_blocked_by_name": str(blocked["booking_blocked_by_name"] or "") if blocked else "",
    }


def _assert_client_booking_allowed(conn, client_id):
    booking_block = _client_booking_block_status(conn, client_id)
    if booking_block["booking_blocked"]:
        admission_number = booking_block["booking_blocked_admission_number"] or "not recorded"
        raise ValueError(
            "Booking blocked by admin for admission number "
            f"{admission_number}. Ask an admin to unblock this student."
        )


def _client_contact_values(payload):
    email = _optional_email(payload.get("email"))
    secondary_email = _optional_email(payload.get("secondary_email"))
    phone = _optional_phone(payload.get("phone"))
    secondary_phone = _optional_phone(payload.get("secondary_phone"))
    if email and secondary_email and email == secondary_email:
        raise ValueError("Use a different secondary email address.")
    if phone and secondary_phone and phone == secondary_phone:
        raise ValueError("Use a different secondary phone number.")
    return {
        "email": email,
        "secondary_email": secondary_email,
        "phone": phone,
        "secondary_phone": secondary_phone,
    }


def _client_profile_values(payload):
    preferred_channel = (payload.get("preferred_channel") or "email").lower()
    if preferred_channel not in {"email", "sms"}:
        raise ValueError("Choose email or SMS reminders.")
    reminder_value = payload.get("reminders_enabled", True)
    if isinstance(reminder_value, str):
        reminders_enabled = reminder_value.lower() in {"1", "true", "yes", "on"}
    else:
        reminders_enabled = bool(reminder_value)
    internal_notes = (payload.get("internal_notes") or "").strip()
    tags = ", ".join(
        item.strip()
        for item in str(payload.get("tags") or "").split(",")
        if item.strip()
    )
    if len(internal_notes) > 2000 or len(tags) > 250:
        raise ValueError(
            "Keep client notes under 2,000 characters and tags under 250."
        )
    return {
        "admission_number": _bounded_client_text(
            payload.get("admission_number"), "admission number", 100
        ),
        "birthday": _optional_birthday(payload.get("birthday")),
        "gender": _bounded_client_text(payload.get("gender"), "gender", 50),
        "zip_code": _bounded_client_text(payload.get("zip_code"), "postcode", 20),
        "city": _bounded_client_text(payload.get("city"), "city", 100),
        "street": _bounded_client_text(payload.get("street"), "street address", 300),
        "internal_notes": internal_notes or None,
        "tags": tags or None,
        "reminders_enabled": 1 if reminders_enabled else 0,
        "preferred_channel": preferred_channel,
    }


def _ensure_identity_available(conn, username, email, *, exclude_user_id=None):
    existing = conn.execute(
        """
        SELECT id FROM users
        WHERE id != ? AND (
            lower(username) IN (lower(?), lower(?))
            OR (email IS NOT NULL AND email != ''
                AND lower(email) IN (lower(?), lower(?)))
        ) LIMIT 1
        """,
        (exclude_user_id or -1, username, email, username, email),
    ).fetchone()
    if existing:
        raise ValueError("That username or email conflicts with another account.")


def _validate_branch(conn, value):
    try:
        branch_id = int(value)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid branch.") from None
    if not conn.execute(
        "SELECT 1 FROM branches WHERE id = ? AND is_active = 1", (branch_id,)
    ).fetchone():
        raise ValueError("Choose a valid branch.")
    portal_branch_id = _portal_branch_id()
    if portal_branch_id is not None and branch_id != portal_branch_id:
        abort(403)
    return branch_id


def _temporary_password():
    # Easy to transcribe while still carrying more entropy than a typical
    # administrator-chosen starter password. It is shown once and only its
    # hash is stored.
    return f"A2Z-{secrets.token_hex(5)}!"


def _available_slots(
    conn,
    branch_id,
    machine_id,
    instructor_id,
    target,
    student_id=None,
    duration_minutes=30,
    buffer_before_minutes=0,
    buffer_after_minutes=0,
    exclude_booking_id=None,
    require_student_assignment=True,
    enforce_advance_notice=True,
    respect_working_hours=True,
):
    resource = conn.execute(
        """
        SELECT m.id
        FROM machines m
        JOIN instructors i ON i.id = ?
        WHERE m.id = ? AND m.branch_id = ? AND i.branch_id = ?
          AND m.is_active = 1 AND i.is_active = 1
          AND i.verification_status = 'verified'
        """,
        (instructor_id, machine_id, branch_id, branch_id),
    ).fetchone()
    if not resource:
        raise ValueError("That machine or instructor is not available at your branch.")
    if (
        student_id
        and require_student_assignment
        and not _student_is_assigned(conn, student_id, instructor_id)
    ):
        raise ValueError("That instructor is not assigned to your account.")

    status_placeholders = ",".join("?" for _ in ACTIVE_BOOKING_STATUSES)
    base_params = (branch_id, target.isoformat(), *ACTIVE_BOOKING_STATUSES)
    exclude_clause = ""
    exclude_params = ()
    if exclude_booking_id is not None:
        exclude_clause = " AND id != ?"
        exclude_params = (exclude_booking_id,)
    machine_bookings = conn.execute(
        f"""
        SELECT start_time, end_time, 0 AS buffer_before_minutes,
               0 AS buffer_after_minutes
        FROM bookings
        WHERE branch_id = ? AND target_date = ?
          AND validation_status IN ({status_placeholders}) AND machine_id = ?
          {exclude_clause}
        """,
        (*base_params, machine_id, *exclude_params),
    ).fetchall()
    instructor_bookings = conn.execute(
        f"""
        SELECT start_time, end_time, 0 AS buffer_before_minutes,
               0 AS buffer_after_minutes
        FROM bookings
        WHERE branch_id = ? AND target_date = ?
          AND validation_status IN ({status_placeholders}) AND instructor_id = ?
          {exclude_clause}
        """,
        (*base_params, instructor_id, *exclude_params),
    ).fetchall()

    time_off = conn.execute(
        """
        SELECT start_time, end_time, 0 AS buffer_before_minutes,
               0 AS buffer_after_minutes
        FROM instructor_time_off
        WHERE instructor_id = ? AND target_date = ?
        """,
        (instructor_id, target.isoformat()),
    ).fetchall()

    staff_managed_windows = WORK_WINDOWS if respect_working_hours else [("06:00", "18:30")]
    machine_free = _free_with_padding(
        [dict(row) for row in machine_bookings],
        staff_managed_windows,
        buffer_before_minutes,
        buffer_after_minutes,
    )
    # A blue booking slot is an administrator-created reservation of this
    # equipment band for this instructor. Add it back to machine availability
    # even when the same equipment category is used by another instructor.
    reserved_windows = [
        {"start": row["start_time"], "end": row["end_time"]}
        for row in conn.execute(
            """
            SELECT start_time, end_time
            FROM booking_slots
            WHERE instructor_id = ? AND machine_id = ? AND target_date = ?
            ORDER BY start_time
            """,
            (instructor_id, machine_id, target.isoformat()),
        ).fetchall()
    ]
    machine_free = _merge_free_windows(machine_free + reserved_windows)
    instructor_windows = (
        _instructor_work_windows(conn, instructor_id, target)
        if respect_working_hours
        else staff_managed_windows
    )
    instructor_busy = [dict(row) for row in instructor_bookings] + [
        dict(row) for row in time_off
    ]
    instructor_free = _free_with_padding(
        instructor_busy,
        instructor_windows,
        buffer_before_minutes,
        buffer_after_minutes,
    )
    available = intersect_free_slots(machine_free, instructor_free, duration_minutes)

    if student_id:
        student_exclude_clause = ""
        student_exclude_params = ()
        if exclude_booking_id is not None:
            student_exclude_clause = " AND id != ?"
            student_exclude_params = (exclude_booking_id,)
        student_bookings = conn.execute(
            f"""
            SELECT start_time, end_time FROM bookings
            WHERE target_date = ? AND student_user_id = ?
              AND validation_status IN ({status_placeholders})
              {student_exclude_clause}
            """,
            (
                target.isoformat(),
                student_id,
                *ACTIVE_BOOKING_STATUSES,
                *student_exclude_params,
            ),
        ).fetchall()
        student_free = compute_free_slots(
            [dict(row) for row in student_bookings],
            staff_managed_windows,
        )
        # ``available`` is already expressed as concrete sessions. Retain only
        # sessions fully contained inside one of the student's free windows.
        available = [
            slot
            for slot in available
            if any(
                slot["start"] >= window["start"] and slot["end"] <= window["end"]
                for window in student_free
            )
        ]

    if enforce_advance_notice and target == datetime.now(IST).date():
        earliest = datetime.now(IST) + timedelta(minutes=30)
        available = [
            slot
            for slot in available
            if datetime.combine(target, datetime.strptime(slot["start"], "%H:%M").time(), IST)
            >= earliest
        ]
    return available


@app.route("/")
def index():
    if not current_user.is_authenticated:
        return redirect(url_for("login"))
    return redirect(_role_home())


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(_role_home())
    error = None
    if request.method == "POST":
        identity = (request.form.get("identity") or request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT * FROM users
                WHERE lower(username) = lower(?) OR lower(email) = lower(?)
                LIMIT 1
                """,
                (identity, identity),
            ).fetchone()
            instructor_ready = True
            if row and row["role"] == "instructor":
                profile = conn.execute(
                    """
                    SELECT is_active, verification_status FROM instructors
                    WHERE id = ?
                    """,
                    (row["instructor_id"],),
                ).fetchone()
                instructor_ready = bool(
                    profile
                    and profile["is_active"]
                    and profile["verification_status"] == "verified"
                )
        if (
            row
            and row["is_active"]
            and row["login_enabled"]
            and instructor_ready
            and check_password_hash(row["password_hash"], password)
        ):
            login_user(User(row), remember=False)
            session.permanent = True
            session.pop("csrf_token", None)
            csrf_token()
            next_url = _safe_next_url(request.args.get("next"))
            if row["must_change_password"]:
                flash("Create a private password before using your account.", "warning")
                return redirect(url_for("account_password"))
            return redirect(next_url or _role_home())
        error = "We could not match those sign-in details. Please try again."
    return render_template("login.html", error=error)


@app.route("/signup", methods=["GET", "POST"])
def signup():
    # Access is institution-controlled. Keeping the old URL as a clean 404
    # prevents bookmarked public-registration forms from being used.
    abort(404)


@app.route("/account/password", methods=["GET", "POST"])
@login_required
def account_password():
    error = None
    if request.method == "POST":
        current_password = request.form.get("current_password") or ""
        new_password = request.form.get("new_password") or ""
        confirmation = request.form.get("confirm_password") or ""
        with get_db() as conn:
            row = conn.execute(
                "SELECT password_hash FROM users WHERE id = ?", (current_user.id,)
            ).fetchone()
            if not row or not check_password_hash(row["password_hash"], current_password):
                error = "Your current password is not correct."
            elif len(new_password) < MIN_PASSWORD_LENGTH:
                error = f"Use at least {MIN_PASSWORD_LENGTH} characters for your new password."
            elif new_password != confirmation:
                error = "The two new passwords do not match."
            elif check_password_hash(row["password_hash"], new_password):
                error = "Choose a password you have not just been using."
            else:
                conn.execute(
                    """
                    UPDATE users SET password_hash = ?, must_change_password = 0,
                        updated_at = CURRENT_TIMESTAMP WHERE id = ?
                    """,
                    (generate_password_hash(new_password), current_user.id),
                )
                _audit(conn, "account_password_changed", details={"user_id": current_user.id})
        if not error:
            current_user.must_change_password = False
            flash("Your password has been updated.", "success")
            return redirect(_role_home())
    return render_template("account_password.html", error=error)


@app.post("/logout")
@login_required
def logout():
    logout_user()
    session.clear()
    flash("You have been signed out safely.", "success")
    # A 303 guarantees the browser follows a POST logout with a fresh GET to
    # the login page. No-store prevents Chrome restoring the old POST request
    # and showing its misleading "Confirm Form Resubmission" page.
    response = redirect(url_for("login"), code=303)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


def _admin_users_context(conn, *, editing_user_id=None):
    all_users = [
        dict(row)
        for row in conn.execute(
            """
            SELECT u.*, br.name AS branch_name, i.name AS instructor_name,
                   i.specialty, i.verification_status,
                   (
                       SELECT group_concat(ai.name, ', ')
                       FROM student_instructor_assignments a
                       JOIN instructors ai ON ai.id = a.instructor_id
                       WHERE a.student_user_id = u.id AND a.is_active = 1
                   ) AS assigned_instructor_names,
                   (
                       SELECT count(*) FROM student_instructor_assignments a
                       WHERE a.student_user_id = u.id AND a.is_active = 1
                   ) AS assignment_count
            FROM users u
            LEFT JOIN branches br ON br.id = u.branch_id
            LEFT JOIN instructors i ON i.id = u.instructor_id
            WHERE u.deleted_at IS NULL
            ORDER BY u.is_active DESC,
                     CASE u.role WHEN 'admin' THEN 0 WHEN 'booking_agent' THEN 1 WHEN 'instructor' THEN 2 ELSE 3 END,
                     CASE WHEN u.role = 'instructor' THEN COALESCE(i.display_order, 100000) ELSE 0 END,
                     lower(COALESCE(u.full_name, u.username))
            """
        ).fetchall()
    ]
    portal_branch_id = _portal_branch_id()
    if portal_branch_id is not None:
        all_users = [
            user for user in all_users
            if int(user.get("branch_id") or 0) == int(portal_branch_id)
            and not bool(user.get("is_super_admin"))
        ]
    for managed_user in all_users:
        managed_user["effective_permission_mask"] = (
            DEFAULT_ROLE_PERMISSIONS.get(managed_user["role"], 0)
            if managed_user.get("permission_mask") is None
            else int(managed_user["permission_mask"])
        )
        managed_user["effective_permissions"] = [
            permission
            for permission, bit in PERMISSION_BITS.items()
            if managed_user["effective_permission_mask"] & bit
        ]
    query = " ".join((request.args.get("q") or "").split()).lower()[:100]
    role_filter = (request.args.get("role") or "").lower()
    status_filter = (request.args.get("status") or "").lower()
    branch_filter = request.args.get("branch", "")
    account_users = (
        [user for user in all_users if user["role"] != "student"]
        if not app.config["A2Z_STUDENT_SELF_BOOKING"]
        else all_users
    )
    managed_users = account_users
    if query:
        managed_users = [
            user
            for user in managed_users
            if query
            in " ".join(
                str(user.get(field) or "").lower()
                for field in ("full_name", "username", "email", "phone")
            )
        ]
    if role_filter in MANAGED_ROLES:
        managed_users = [user for user in managed_users if user["role"] == role_filter]
    if status_filter in {"active", "inactive"}:
        expected = status_filter == "active"
        managed_users = [user for user in managed_users if bool(user["is_active"]) == expected]
    if branch_filter:
        try:
            selected_branch_id = int(branch_filter)
            managed_users = [
                user for user in managed_users if user["branch_id"] == selected_branch_id
            ]
        except ValueError:
            pass
    branches = [
        dict(row)
        for row in conn.execute(
            "SELECT id, name FROM branches WHERE is_active = 1 ORDER BY name"
        ).fetchall()
    ]
    if portal_branch_id is not None:
        branches = [
            branch for branch in branches
            if int(branch["id"]) == int(portal_branch_id)
        ]
    available_instructors = [
        dict(row)
        for row in conn.execute(
            """
            SELECT i.id, i.name, i.branch_id, i.specialty,
                   i.verification_status, br.name AS branch_name
            FROM instructors i
            JOIN branches br ON br.id = i.branch_id
            WHERE i.is_active = 1 AND i.verification_status = 'verified'
            ORDER BY br.name, i.name
            """
        ).fetchall()
    ]
    if portal_branch_id is not None:
        available_instructors = [
            instructor for instructor in available_instructors
            if int(instructor["branch_id"]) == int(portal_branch_id)
        ]
    assignments = [
        dict(row)
        for row in conn.execute(
            """
            SELECT a.id, a.student_user_id, a.instructor_id, a.assigned_at,
                   s.full_name AS student_name, i.name AS instructor_name,
                   s.branch_id
            FROM student_instructor_assignments a
            JOIN users s ON s.id = a.student_user_id
            JOIN instructors i ON i.id = a.instructor_id
            WHERE a.is_active = 1 AND s.is_active = 1 AND i.is_active = 1
              AND i.verification_status = 'verified'
            ORDER BY s.full_name, i.name
            """
        ).fetchall()
    ]
    if portal_branch_id is not None:
        assignments = [
            assignment for assignment in assignments
            if int(assignment["branch_id"]) == int(portal_branch_id)
        ]
    unlinked_instructors = [
        dict(row)
        for row in conn.execute(
            """
            SELECT i.id, i.name, i.branch_id, i.specialty, i.verification_status,
                   br.name AS branch_name
            FROM instructors i
            JOIN branches br ON br.id = i.branch_id
            LEFT JOIN users u ON u.instructor_id = i.id
            WHERE u.id IS NULL AND i.is_active = 1
            ORDER BY i.verification_status, br.name, i.name
            """
        ).fetchall()
    ]
    if portal_branch_id is not None:
        unlinked_instructors = [
            instructor for instructor in unlinked_instructors
            if int(instructor["branch_id"]) == int(portal_branch_id)
        ]
    linking_instructor = None
    try:
        linking_instructor_id = int(request.args.get("link_instructor", ""))
    except (TypeError, ValueError):
        linking_instructor_id = None
    if linking_instructor_id:
        linking_instructor = next(
            (item for item in unlinked_instructors if item["id"] == linking_instructor_id),
            None,
        )
        if linking_instructor:
            base_username = re.sub(
                r"[^a-z0-9._-]+",
                ".",
                linking_instructor["name"].strip().lower(),
            ).strip("._-") or f"instructor{linking_instructor['id']}"
            if len(base_username) < 3:
                base_username = f"staff.{base_username}"
            username = base_username[:50]
            suffix = 2
            while conn.execute(
                "SELECT 1 FROM users WHERE lower(username) = lower(?)", (username,)
            ).fetchone():
                tail = str(suffix)
                username = f"{base_username[:50-len(tail)]}{tail}"
                suffix += 1
            linking_instructor["suggested_username"] = username
    editing_user = None
    if editing_user_id is not None:
        editing_user = next(
            (user for user in managed_users if user["id"] == editing_user_id), None
        )
    return {
        "managed_users": managed_users,
        "branches": branches,
        "available_instructors": available_instructors,
        "assignments": (
            assignments if app.config["A2Z_STUDENT_SELF_BOOKING"] else []
        ),
        "unlinked_instructors": unlinked_instructors,
        "linking_instructor": linking_instructor,
        "editing_user": editing_user,
        "roles": (
            (
                MANAGED_ROLES
                if app.config["A2Z_STUDENT_SELF_BOOKING"]
                else ("booking_agent", "instructor", "admin")
            )
            if current_user.is_super_admin
            else (
                ("student", "booking_agent", "instructor")
                if app.config["A2Z_STUDENT_SELF_BOOKING"]
                else ("booking_agent", "instructor")
            )
        ),
        "permission_options": PERMISSION_OPTIONS,
        "permission_bits": PERMISSION_BITS,
        "default_permission_masks": DEFAULT_ROLE_PERMISSIONS,
        "stats": {
            "total": len(account_users),
            "students": sum(
                user["role"] == "student" and user["is_active"]
                for user in account_users
            ),
            "instructors": sum(
                user["role"] == "instructor" and user["is_active"]
                for user in account_users
            ),
            "booking_agents": sum(
                user["role"] == "booking_agent" and user["is_active"]
                for user in account_users
            ),
            "admins": sum(
                user["role"] == "admin" and user["is_active"]
                for user in account_users
            ),
            "inactive": sum(not user["is_active"] for user in account_users),
            "unverified": sum(
                user["role"] == "instructor"
                and user.get("verification_status") != "verified"
                for user in account_users
            ),
        },
    }


def _render_admin_users(*, editing_user_id=None, error=None, temporary_password=None,
                        temporary_username=None, status_code=200):
    with get_db() as conn:
        context = _admin_users_context(conn, editing_user_id=editing_user_id)
    context.update(
        error=error,
        temporary_password=temporary_password,
        temporary_username=temporary_username,
    )
    return render_template("admin_users.html", **context), status_code


@app.route("/admin/users", methods=["GET", "POST"])
@role_required("admin")
def admin_users():
    if request.method == "GET":
        return _render_admin_users()

    role = (request.form.get("role") or "").strip().lower()
    generated_password = None
    try:
        if role not in MANAGED_ROLES:
            raise ValueError(
                "Choose student, Booking, instructor or administrator access."
            )
        if role == "admin" and not current_user.is_super_admin:
            abort(403)
        if role == "student" and not app.config["A2Z_STUDENT_SELF_BOOKING"]:
            raise ValueError(
                "Add clients from the client database. Client records do not need sign-in details."
            )
        full_name = _validate_full_name(request.form.get("full_name"))
        username = _validate_username(request.form.get("username"))
        email = _optional_email(request.form.get("email"))
        phone = (request.form.get("phone") or "").strip()
        if phone:
            phone = _normalise_phone(phone)
        password = request.form.get("password") or ""
        if not password:
            password = generated_password = _temporary_password()
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(
                f"Temporary passwords must be at least {MIN_PASSWORD_LENGTH} characters."
            )

        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            branch_id = _validate_branch(conn, request.form.get("branch_id"))
            _ensure_identity_available(conn, username, email)
            instructor_id = None
            permission_mask = _permission_mask_from_form(role)
            if role == "instructor":
                if request.form.get("verify_instructor") != "1":
                    raise ValueError(
                        "Confirm that the instructor's identity and employment details were verified."
                    )
                specialty = " ".join((request.form.get("specialty") or "").split())[:120]
                existing = conn.execute(
                    """
                    SELECT i.id,
                           (SELECT count(*) FROM users u WHERE u.instructor_id = i.id) AS linked
                    FROM instructors i
                    WHERE lower(i.name) = lower(?) AND i.branch_id = ?
                    """,
                    (full_name, branch_id),
                ).fetchone()
                if existing and existing["linked"]:
                    raise ValueError("An instructor account already exists for that person.")
                if existing:
                    instructor_id = existing["id"]
                    conn.execute(
                        """
                        UPDATE instructors SET specialty = ?, is_active = 1,
                            verification_status = 'verified', verified_at = CURRENT_TIMESTAMP,
                            verified_by = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?
                        """,
                        (specialty or None, current_user.id, instructor_id),
                    )
                else:
                    instructor_id = conn.execute(
                        """
                        INSERT INTO instructors
                            (name, branch_id, specialty, verification_status,
                             verified_at, verified_by)
                        VALUES (?, ?, ?, 'verified', CURRENT_TIMESTAMP, ?)
                        """,
                        (full_name, branch_id, specialty or None, current_user.id),
                    ).lastrowid

            cursor = conn.execute(
                """
                INSERT INTO users
                    (username, password_hash, role, instructor_id, full_name,
                     email, phone, branch_id, login_enabled,
                     must_change_password, permission_mask)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    username,
                    generate_password_hash(password),
                    role,
                    instructor_id,
                    full_name,
                    email,
                    phone or None,
                    branch_id,
                    (
                        1
                        if role != "student"
                        or app.config["A2Z_STUDENT_SELF_BOOKING"]
                        else 0
                    ),
                    permission_mask,
                ),
            )
            user_id = cursor.lastrowid

            if role == "student":
                for raw_instructor_id in request.form.getlist("instructor_ids"):
                    try:
                        assigned_instructor_id = int(raw_instructor_id)
                    except (TypeError, ValueError):
                        raise ValueError("Choose valid assigned instructors.") from None
                    instructor = conn.execute(
                        """
                        SELECT id FROM instructors
                        WHERE id = ? AND branch_id = ? AND is_active = 1
                          AND verification_status = 'verified'
                        """,
                        (assigned_instructor_id, branch_id),
                    ).fetchone()
                    if not instructor:
                        raise ValueError("Assigned instructors must be verified and in the same branch.")
                    conn.execute(
                        """
                        INSERT INTO student_instructor_assignments
                            (student_user_id, instructor_id, assigned_by)
                        VALUES (?, ?, ?)
                        """,
                        (user_id, assigned_instructor_id, current_user.id),
                    )
            _audit(
                conn,
                "user_created",
                details={"target_user_id": user_id, "role": role},
            )
        flash(f"{full_name}'s {role} account is ready.", "success")
        return _render_admin_users(
            temporary_password=generated_password,
            temporary_username=username if generated_password else None,
        )
    except DATABASE_INTEGRITY_ERRORS:
        return _render_admin_users(
            error="That username or email is already in use.", status_code=400
        )
    except (TypeError, ValueError) as exc:
        return _render_admin_users(error=str(exc), status_code=400)


@app.patch("/api/admin/instructors/order")
@role_required("admin")
def api_admin_reorder_instructors():
    """Save the staff order used by the calendar columns.

    The account-directory screen submits all instructor accounts in their
    displayed order.  Imported instructor records with no login are retained
    after that list, so a staff-order change never removes hidden records.
    """
    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("instructor_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"error": "Provide the instructor order."}), 400
    try:
        instructor_ids = [int(value) for value in raw_ids]
    except (TypeError, ValueError):
        return jsonify({"error": "The instructor order contains an invalid staff member."}), 400
    if any(value < 1 for value in instructor_ids) or len(set(instructor_ids)) != len(instructor_ids):
        return jsonify({"error": "The instructor order must not contain duplicates."}), 400

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        portal_branch_id = _portal_branch_id()
        linked_branch_clause = ""
        all_branch_clause = ""
        branch_params = []
        if portal_branch_id is not None:
            linked_branch_clause = " AND i.branch_id = ?"
            all_branch_clause = " AND branch_id = ?"
            branch_params.append(portal_branch_id)
        linked_rows = conn.execute(
            f"""
            SELECT DISTINCT i.id
            FROM instructors i
            JOIN users u ON u.instructor_id = i.id
            WHERE u.role = 'instructor'
            {linked_branch_clause}
            """,
            branch_params,
        ).fetchall()
        linked_ids = {row["id"] for row in linked_rows}
        supplied_ids = set(instructor_ids)
        if not supplied_ids.issubset(linked_ids):
            return jsonify({"error": "One or more instructors could not be found."}), 400

        all_rows = conn.execute(
            f"""
            SELECT id FROM instructors
            WHERE is_active = 1 AND verification_status = 'verified'
            {all_branch_clause}
            ORDER BY display_order, id
            """,
            branch_params,
        ).fetchall()
        remaining_ids = [row["id"] for row in all_rows if row["id"] not in supplied_ids]
        final_ids = instructor_ids + remaining_ids
        for position, instructor_id in enumerate(final_ids, start=1):
            conn.execute(
                """
                UPDATE instructors
                SET display_order = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (position, instructor_id),
            )
        _audit(
            conn,
            "calendar_instructor_order_updated",
            details={"instructor_ids": final_ids},
        )
    return jsonify({"success": True, "instructor_ids": final_ids})


def _transfer_instructor_profile(
    conn, user, target_branch_id, *, merge_duplicate_login=False
):
    """Move a login to a new branch while retaining its old calendar history."""
    if user["role"] != "instructor" or not user["instructor_id"]:
        raise ValueError("Choose an instructor account to transfer.")
    source_branch_id = int(user["branch_id"] or 0)
    if target_branch_id == source_branch_id:
        raise ValueError("Choose a different destination branch.")

    source = conn.execute(
        "SELECT * FROM instructors WHERE id = ? AND branch_id = ?",
        (user["instructor_id"], source_branch_id),
    ).fetchone()
    if not source:
        raise ValueError("The instructor profile does not match its current branch.")
    if conn.execute(
        """
        SELECT 1 FROM users
        WHERE instructor_id = ? AND id != ? AND is_active = 1
        LIMIT 1
        """,
        (source["id"], user["id"]),
    ).fetchone():
        raise ValueError(
            "This instructor profile is linked to another active login and cannot be moved."
        )

    now = datetime.now(IST)
    active_placeholders = ",".join("?" for _ in ACTIVE_BOOKING_STATUSES)
    upcoming_count = conn.execute(
        f"""
        SELECT count(*) AS total FROM bookings
        WHERE instructor_id = ?
          AND validation_status IN ({active_placeholders})
          AND (target_date > ? OR (target_date = ? AND end_time > ?))
        """,
        (
            source["id"],
            *ACTIVE_BOOKING_STATUSES,
            now.date().isoformat(),
            now.date().isoformat(),
            now.strftime("%H:%M"),
        ),
    ).fetchone()["total"]
    destination_candidates = conn.execute(
        """
        SELECT * FROM instructors
        WHERE lower(name) = lower(?) AND branch_id = ?
        ORDER BY is_active DESC, id
        """,
        (source["name"], target_branch_id),
    ).fetchall()
    destination = destination_candidates[0] if destination_candidates else None
    # A transferred employee keeps the account that the administrator dragged,
    # including its username and password.  Other active instructor logins with
    # the same normalized name are duplicate identities even when they belong
    # to another branch.  Archive only those logins; their instructor profiles
    # and every past/future booking remain untouched for calendar history.
    source_identity_key = re.sub(
        r"[^a-z0-9]+", "", str(source["name"] or "").casefold()
    )
    matching_profile_ids = [
        profile["id"]
        for profile in conn.execute(
            "SELECT id, name FROM instructors ORDER BY id"
        ).fetchall()
        if re.sub(r"[^a-z0-9]+", "", str(profile["name"] or "").casefold())
        == source_identity_key
    ]
    duplicate_identity_users = []
    if matching_profile_ids:
        placeholders = ",".join("?" for _ in matching_profile_ids)
        duplicate_identity_users = conn.execute(
            f"""
            SELECT u.id, u.username, u.full_name, br.name AS branch_name
            FROM users u
            LEFT JOIN branches br ON br.id = u.branch_id
            WHERE u.instructor_id IN ({placeholders})
              AND u.id != ? AND u.is_active = 1
              AND u.role = 'instructor'
            ORDER BY lower(COALESCE(br.name, '')), u.id
            """,
            (*matching_profile_ids, user["id"]),
        ).fetchall()
        if duplicate_identity_users and not merge_duplicate_login:
            duplicate_names = ", ".join(
                f"{duplicate['username']} ({duplicate['branch_name'] or 'No branch'})"
                for duplicate in duplicate_identity_users
            )
            raise InstructorTransferMergeRequired(
                f"{source['name']} has repeated active instructor logins: "
                f"{duplicate_names}. Confirm the safe merge to keep username "
                f"{user['username']} and archive only the repeated logins. "
                "No profile, booking, or history record will be deleted.",
                [duplicate["id"] for duplicate in duplicate_identity_users],
            )
        if duplicate_identity_users:
            duplicate_ids = [duplicate["id"] for duplicate in duplicate_identity_users]
            duplicate_placeholders = ",".join("?" for _ in duplicate_ids)
            conn.execute(
                f"""
                UPDATE users
                SET is_active = 0, login_enabled = 0,
                    deactivated_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id IN ({duplicate_placeholders})
                """,
                duplicate_ids,
            )

    if destination:
        destination_id = destination["id"]
        conn.execute(
            """
            UPDATE instructors
            SET is_active = 1, verification_status = 'verified',
                verified_at = CURRENT_TIMESTAMP, verified_by = ?,
                specialty = COALESCE(specialty, ?),
                uses_custom_availability = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                current_user.id,
                source["specialty"],
                source["uses_custom_availability"],
                destination_id,
            ),
        )
    else:
        next_order = conn.execute(
            "SELECT COALESCE(MAX(display_order), 0) + 1 AS next_order FROM instructors WHERE branch_id = ?",
            (target_branch_id,),
        ).fetchone()["next_order"]
        destination_id = conn.execute(
            """
            INSERT INTO instructors
                (name, branch_id, specialty, is_active, verification_status,
                 verified_at, verified_by, uses_custom_availability, display_order)
            VALUES (?, ?, ?, 1, 'verified', CURRENT_TIMESTAMP, ?, ?, ?)
            """,
            (
                source["name"],
                target_branch_id,
                source["specialty"],
                current_user.id,
                source["uses_custom_availability"],
                next_order,
            ),
        ).lastrowid

    for availability in conn.execute(
        """
        SELECT weekday, start_time, end_time
        FROM instructor_weekly_availability WHERE instructor_id = ?
        """,
        (source["id"],),
    ).fetchall():
        conn.execute(
            """
            INSERT INTO instructor_weekly_availability
                (instructor_id, weekday, start_time, end_time)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(instructor_id, weekday, start_time, end_time) DO NOTHING
            """,
            (destination_id, availability["weekday"], availability["start_time"], availability["end_time"]),
        )

    for service in conn.execute(
        """
        SELECT destination.id AS service_id
        FROM service_instructors si
        JOIN services source_service ON source_service.id = si.service_id
        JOIN services destination
          ON destination.branch_id = ?
         AND lower(destination.name) = lower(source_service.name)
         AND destination.is_active = 1
        WHERE si.instructor_id = ?
        """,
        (target_branch_id, source["id"]),
    ).fetchall():
        conn.execute(
            """
            INSERT INTO service_instructors (service_id, instructor_id)
            VALUES (?, ?)
            ON CONFLICT(service_id, instructor_id) DO NOTHING
            """,
            (service["service_id"], destination_id),
        )

    conn.execute(
        """
        UPDATE student_instructor_assignments
        SET is_active = 0, ended_at = CURRENT_TIMESTAMP
        WHERE instructor_id = ? AND is_active = 1
        """,
        (source["id"],),
    )
    # Keep the old calendar profile active while it still owns upcoming
    # appointments.  The login moves to the destination profile, while every
    # existing booking remains attached to its original branch and instructor
    # profile.  Once no upcoming appointments remain, the old profile can be
    # archived immediately without hiding unresolved work from the old branch.
    if not upcoming_count:
        conn.execute(
            "UPDATE instructors SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (source["id"],),
        )
    conn.execute(
        """
        UPDATE users SET branch_id = ?, instructor_id = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (target_branch_id, destination_id, user["id"]),
    )
    destination_branch = conn.execute(
        "SELECT name FROM branches WHERE id = ?", (target_branch_id,)
    ).fetchone()
    _audit(
        conn,
        "instructor_branch_transferred",
        details={
            "target_user_id": user["id"],
            "old_instructor_id": source["id"],
            "new_instructor_id": destination_id,
            "source_branch_id": source_branch_id,
            "target_branch_id": target_branch_id,
            "preserved_upcoming_appointments": upcoming_count,
            "archived_duplicate_user_ids": [
                duplicate["id"] for duplicate in duplicate_identity_users
            ],
        },
    )
    return (
        destination_id,
        destination_branch["name"],
        upcoming_count,
        len(duplicate_identity_users),
    )


@app.patch("/api/admin/instructors/<int:user_id>/transfer")
@super_admin_required
def api_admin_transfer_instructor(user_id):
    payload = request.get_json(silent=True) or {}
    try:
        target_branch_id = int(payload.get("target_branch_id"))
        source_branch_id = int(payload.get("source_branch_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Choose a valid destination branch."}), 400

    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target_branch_id = _validate_branch(conn, target_branch_id)
            user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not user or user["role"] != "instructor":
                return jsonify({"error": "The instructor account could not be found."}), 404
            if int(user["branch_id"] or 0) != source_branch_id:
                raise InstructorTransferBlocked(
                    "This instructor was already changed. Refresh the staff page and try again."
                )
            destination_id, destination_name, upcoming_count, merged_login_count = (
                _transfer_instructor_profile(
                    conn,
                    user,
                    target_branch_id,
                    merge_duplicate_login=payload.get("merge_duplicate_login") is True,
                )
            )
        return jsonify(
            {
                "success": True,
                "instructor_id": destination_id,
                "branch_id": target_branch_id,
                "branch_name": destination_name,
                "preserved_upcoming_appointments": upcoming_count,
                "source_profile_active": bool(upcoming_count),
                "archived_duplicate_logins": merged_login_count,
            }
        )
    except InstructorTransferMergeRequired as exc:
        return jsonify(
            {
                "error": str(exc),
                "requires_merge_confirmation": True,
                "duplicate_login_count": len(exc.duplicate_user_ids),
            }
        ), 409
    except InstructorTransferBlocked as exc:
        return jsonify({"error": str(exc)}), 409
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/admin/users/<int:user_id>/edit", methods=["GET", "POST"])
@role_required("admin")
def admin_user_edit(user_id):
    if request.method == "GET":
        with get_db() as conn:
            user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            _require_managed_user_access(user)
        return _render_admin_users(editing_user_id=user_id)
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            _require_managed_user_access(user)
            requested_role = (request.form.get("role") or user["role"]).strip().lower()
            if (
                not current_user.is_super_admin
                and requested_role == "admin"
                and user["role"] != "admin"
            ):
                abort(403)
            if (
                not current_user.is_super_admin
                and user["role"] == "admin"
                and requested_role != "admin"
            ):
                raise ValueError("A branch administrator cannot change their own administrator role.")
            permission_mask = _permission_mask_from_form(requested_role)
            scheduling_roles = {"admin", "booking_agent"}
            if user["role"] in scheduling_roles:
                if requested_role not in scheduling_roles:
                    raise ValueError(
                        "Scheduling accounts can be Administrator or Booking."
                    )
                if user["role"] == "admin" and requested_role == "booking_agent":
                    other_admin = conn.execute(
                        """
                        SELECT 1 FROM users
                        WHERE id != ? AND role = 'admin' AND is_active = 1
                          AND login_enabled = 1
                        LIMIT 1
                        """,
                        (user_id,),
                    ).fetchone()
                    if not other_admin:
                        raise ValueError(
                            "Create or activate another administrator before changing "
                            "the last administrator to Booking."
                        )
            elif requested_role != user["role"]:
                raise ValueError(
                    "Instructor and student roles cannot be changed after creation."
                )
            full_name = _validate_full_name(request.form.get("full_name"))
            username = _validate_username(request.form.get("username"))
            email = _optional_email(request.form.get("email"))
            phone = (request.form.get("phone") or "").strip()
            if phone:
                phone = _normalise_phone(phone)
            branch_id = _validate_branch(conn, request.form.get("branch_id"))
            _ensure_identity_available(
                conn, username, email, exclude_user_id=user_id
            )
            if user["role"] == "instructor" and branch_id != user["branch_id"]:
                raise ValueError(
                    "Use the Super Admin branch-transfer board to move an instructor. "
                    "This keeps the original branch's booking history intact."
                )
            if branch_id != user["branch_id"]:
                active_booking = conn.execute(
                    """
                    SELECT 1 FROM bookings
                    WHERE (student_user_id = ? OR instructor_id = ?)
                      AND validation_status IN ('Pending', 'Approved')
                      AND target_date >= ? LIMIT 1
                    """,
                    (user_id, user["instructor_id"] or -1, datetime.now(IST).date().isoformat()),
                ).fetchone()
                if active_booking:
                    raise ValueError("Cancel this person's future bookings before changing branch.")
            conn.execute(
                """
                UPDATE users SET username = ?, full_name = ?, email = ?, phone = ?,
                    branch_id = ?, role = ?, permission_mask = ?,
                    updated_at = CURRENT_TIMESTAMP WHERE id = ?
                """,
                (
                    username,
                    full_name,
                    email,
                    phone or None,
                    branch_id,
                    requested_role,
                    permission_mask,
                    user_id,
                ),
            )
            if user["role"] == "instructor":
                verification_status = (
                    "verified" if request.form.get("verify_instructor") == "1" else "unverified"
                )
                specialty = " ".join((request.form.get("specialty") or "").split())[:120]
                conn.execute(
                    """
                    UPDATE instructors SET name = ?, branch_id = ?, specialty = ?,
                        verification_status = ?,
                        verified_at = CASE WHEN ? = 'verified' THEN CURRENT_TIMESTAMP ELSE NULL END,
                        verified_by = CASE WHEN ? = 'verified' THEN ? ELSE NULL END,
                        updated_at = CURRENT_TIMESTAMP WHERE id = ?
                    """,
                    (
                        full_name,
                        branch_id,
                        specialty or None,
                        verification_status,
                        verification_status,
                        verification_status,
                        current_user.id,
                        user["instructor_id"],
                    ),
                )
                if verification_status == "unverified":
                    conn.execute(
                        """
                        UPDATE student_instructor_assignments
                        SET is_active = 0, ended_at = CURRENT_TIMESTAMP
                        WHERE instructor_id = ? AND is_active = 1
                        """,
                        (user["instructor_id"],),
                    )
                    affected_booking_ids = [
                        row["id"]
                        for row in conn.execute(
                            """
                            SELECT id FROM bookings
                            WHERE instructor_id = ? AND target_date >= ?
                              AND validation_status IN ('Pending', 'Approved')
                            """,
                            (
                                user["instructor_id"],
                                datetime.now(IST).date().isoformat(),
                            ),
                        ).fetchall()
                    ]
                    _cancel_active_bookings(conn, affected_booking_ids)
            if user["role"] == "instructor":
                conn.execute(
                    """
                    UPDATE student_instructor_assignments
                    SET is_active = 0, ended_at = CURRENT_TIMESTAMP
                    WHERE instructor_id = ? AND is_active = 1
                      AND student_user_id IN (
                          SELECT id FROM users WHERE branch_id != ?
                      )
                    """,
                    (user["instructor_id"], branch_id),
                )
            elif user["role"] == "student":
                conn.execute(
                    """
                    UPDATE student_instructor_assignments
                    SET is_active = 0, ended_at = CURRENT_TIMESTAMP
                    WHERE student_user_id = ? AND is_active = 1
                      AND instructor_id IN (
                          SELECT id FROM instructors WHERE branch_id != ?
                      )
                    """,
                    (user_id, branch_id),
                )
            _audit(
                conn,
                "user_updated",
                details={
                    "target_user_id": user_id,
                    "old_role": user["role"],
                    "new_role": requested_role,
                    "permission_mask": permission_mask,
                },
            )
        flash(f"{full_name}'s details have been updated.", "success")
        return redirect(url_for("admin_users"))
    except DATABASE_INTEGRITY_ERRORS:
        return _render_admin_users(
            editing_user_id=user_id,
            error="That username, email or instructor record is already in use.",
            status_code=400,
        )
    except (TypeError, ValueError) as exc:
        return _render_admin_users(
            editing_user_id=user_id, error=str(exc), status_code=400
        )


@app.post("/admin/users/<int:user_id>/toggle")
@role_required("admin")
def admin_user_toggle(user_id):
    today = datetime.now(IST).date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        _require_managed_user_access(user)
        deactivating = bool(user["is_active"])
        if deactivating and user_id == current_user.id:
            flash("You cannot archive the account you are currently using.", "warning")
            return redirect(url_for("admin_users"))
        if deactivating and user["role"] == "admin":
            active_admins = conn.execute(
                "SELECT count(*) FROM users WHERE role = 'admin' AND is_active = 1"
            ).fetchone()[0]
            if active_admins <= 1:
                flash("Keep at least one active administrator account.", "warning")
                return redirect(url_for("admin_users"))
        next_active = 0 if deactivating else 1
        next_login_enabled = (
            1
            if next_active
            and (
                user["role"] != "student"
                or app.config["A2Z_STUDENT_SELF_BOOKING"]
            )
            else 0
        )
        if not deactivating and user["role"] == "instructor" and user["instructor_id"]:
            profile_in_use = conn.execute(
                """
                SELECT 1 FROM users
                WHERE instructor_id = ? AND id != ? AND is_active = 1
                LIMIT 1
                """,
                (user["instructor_id"], user_id),
            ).fetchone()
            if profile_in_use:
                flash(
                    "This archived instructor profile is now used by another active login. "
                    "Create or select a separate instructor profile before restoring this account.",
                    "warning",
                )
                return redirect(url_for("admin_users"))
        conn.execute(
            """
            UPDATE users SET is_active = ?, login_enabled = ?,
                deactivated_at = CASE WHEN ? = 0 THEN CURRENT_TIMESTAMP ELSE NULL END,
                updated_at = CURRENT_TIMESTAMP WHERE id = ?
            """,
            (next_active, next_login_enabled, next_active, user_id),
        )
        if user["instructor_id"]:
            conn.execute(
                "UPDATE instructors SET is_active = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (next_active, user["instructor_id"]),
            )
        if deactivating:
            if user["role"] == "student":
                conn.execute(
                    """
                    UPDATE student_instructor_assignments
                    SET is_active = 0, ended_at = CURRENT_TIMESTAMP
                    WHERE student_user_id = ? AND is_active = 1
                    """,
                    (user_id,),
                )
            elif user["role"] == "instructor":
                conn.execute(
                    """
                    UPDATE student_instructor_assignments
                    SET is_active = 0, ended_at = CURRENT_TIMESTAMP
                    WHERE instructor_id = ? AND is_active = 1
                    """,
                    (user["instructor_id"],),
                )
            booking_clause = (
                "student_user_id = ?" if user["role"] == "student" else "instructor_id = ?"
            )
            booking_value = user_id if user["role"] == "student" else user["instructor_id"]
            if user["role"] in {"student", "instructor"}:
                affected_booking_ids = [
                    row["id"]
                    for row in conn.execute(
                        f"""
                        SELECT id FROM bookings
                        WHERE {booking_clause} AND target_date >= ?
                          AND validation_status IN ('Pending', 'Approved')
                        """,
                        (booking_value, today),
                    ).fetchall()
                ]
                _cancel_active_bookings(conn, affected_booking_ids)
        _audit(
            conn,
            "user_archived" if deactivating else "user_reactivated",
            details={"target_user_id": user_id},
        )
    flash(
        "Account archived; future bookings and assignments were closed."
        if deactivating
        else "Account reactivated.",
        "success",
    )
    return redirect(url_for("admin_users"))


@app.post("/admin/users/<int:user_id>/delete")
@role_required("admin")
def admin_user_delete(user_id):
    """Permanently remove an archived staff login while retaining history."""
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            user = conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            _require_managed_user_access(user)
            if user_id == current_user.id:
                raise ValueError("You cannot delete the account you are currently using.")
            if user["is_active"]:
                raise ValueError("Archive this account before permanently deleting it.")
            if user["is_super_admin"]:
                raise ValueError("The Super Admin account cannot be permanently deleted.")
            if user["role"] == "student":
                raise ValueError(
                    "Delete or archive student records from the Clients section."
                )
            account_snapshot = {
                "target_user_id": user_id,
                "username": user["username"],
                "full_name": user["full_name"],
                "role": user["role"],
                "branch_id": user["branch_id"],
                "instructor_id": user["instructor_id"],
            }
            # Keep this internal row as a historical identity anchor for old
            # bookings and audit entries. It is permanently removed from the
            # staff directory, stripped of contact/login credentials and can
            # never be reactivated.
            tombstone_username = f"deleted-staff-{user_id}-{secrets.token_hex(6)}"
            conn.execute(
                """
                UPDATE users
                SET username = ?, password_hash = ?, email = NULL, phone = NULL,
                    is_active = 0, login_enabled = 0, must_change_password = 1,
                    deactivated_at = COALESCE(deactivated_at, CAST(CURRENT_TIMESTAMP AS TEXT)),
                    deleted_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    tombstone_username,
                    generate_password_hash(secrets.token_urlsafe(48)),
                    user_id,
                ),
            )
            _audit(conn, "staff_account_permanently_deleted", details=account_snapshot)
        flash("Staff account permanently deleted. Historical bookings were retained.", "success")
    except DATABASE_INTEGRITY_ERRORS:
        flash(
            "The staff account could not be permanently deleted because the record changed. "
            "Refresh the page and try again.",
            "warning",
        )
    except ValueError as exc:
        flash(str(exc), "warning")
    return redirect(url_for("admin_users", status="archived"))


@app.post("/admin/users/<int:user_id>/reset-password")
@role_required("admin")
def admin_user_reset_password(user_id):
    password = _temporary_password()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        _require_managed_user_access(user)
        if not user["is_active"]:
            flash(
                "Reactivate this account before resetting its password.",
                "warning",
            )
            return redirect(url_for("admin_users", status="archived"))
        if (
            user["role"] == "student"
            and not app.config["A2Z_STUDENT_SELF_BOOKING"]
        ):
            flash("Student sign-in is disabled for this portal.", "warning")
            return redirect(url_for("admin_users"))
        if user["role"] == "instructor":
            profile = conn.execute(
                """
                SELECT is_active, verification_status
                FROM instructors WHERE id = ?
                """,
                (user["instructor_id"],),
            ).fetchone()
            if not profile or profile["verification_status"] != "verified":
                flash(
                    "Verify this instructor profile before resetting its password.",
                    "warning",
                )
                return redirect(url_for("admin_users"))
            if not profile["is_active"]:
                # An active login paired with an inactive instructor profile
                # cannot pass the login readiness check. Repair that legacy
                # mismatch as part of the administrator's explicit reset.
                conn.execute(
                    """
                    UPDATE instructors SET is_active = 1,
                        updated_at = CURRENT_TIMESTAMP WHERE id = ?
                    """,
                    (user["instructor_id"],),
                )
        password_hash = generate_password_hash(password)
        if not check_password_hash(password_hash, password):
            raise RuntimeError("Temporary password verification failed.")
        conn.execute(
            """
            UPDATE users SET password_hash = ?, login_enabled = 1,
                must_change_password = 1,
                updated_at = CURRENT_TIMESTAMP WHERE id = ?
            """,
            (password_hash, user_id),
        )
        _audit(
            conn,
            "temporary_password_issued",
            details={
                "target_user_id": user_id,
                "login_access_repaired": not bool(user["login_enabled"]),
            },
        )
    return _render_admin_users(
        temporary_password=password, temporary_username=user["username"]
    )


@app.post("/admin/assignments")
@role_required("admin")
def admin_assignment_add():
    try:
        student_id = int(request.form.get("student_user_id", ""))
        instructor_id = int(request.form.get("instructor_id", ""))
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            student = conn.execute(
                """
                SELECT id, branch_id FROM users
                WHERE id = ? AND role = 'student' AND is_active = 1
                """,
                (student_id,),
            ).fetchone()
            instructor = conn.execute(
                """
                SELECT id, branch_id FROM instructors
                WHERE id = ? AND is_active = 1 AND verification_status = 'verified'
                """,
                (instructor_id,),
            ).fetchone()
            if not student or not instructor or student["branch_id"] != instructor["branch_id"]:
                raise ValueError("Choose an active student and verified instructor in the same branch.")
            _require_branch_access(student["branch_id"])
            conn.execute(
                """
                INSERT INTO student_instructor_assignments
                    (student_user_id, instructor_id, assigned_by)
                VALUES (?, ?, ?)
                ON CONFLICT(student_user_id, instructor_id) DO UPDATE SET
                    is_active = 1, assigned_by = excluded.assigned_by,
                    assigned_at = CURRENT_TIMESTAMP, ended_at = NULL
                """,
                (student_id, instructor_id, current_user.id),
            )
            _audit(
                conn,
                "instructor_assigned",
                details={"student_user_id": student_id, "instructor_id": instructor_id},
            )
        flash("Instructor assigned to the student.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin_users"))


@app.post("/admin/assignments/<int:assignment_id>/remove")
@role_required("admin")
def admin_assignment_remove(assignment_id):
    today = datetime.now(IST).date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        assignment = conn.execute(
            "SELECT * FROM student_instructor_assignments WHERE id = ? AND is_active = 1",
            (assignment_id,),
        ).fetchone()
        if not assignment:
            abort(404)
        student = conn.execute(
            "SELECT branch_id FROM users WHERE id = ?",
            (assignment["student_user_id"],),
        ).fetchone()
        if not student:
            abort(404)
        _require_branch_access(student["branch_id"])
        upcoming = conn.execute(
            """
            SELECT 1 FROM bookings
            WHERE student_user_id = ? AND instructor_id = ? AND target_date >= ?
              AND validation_status IN ('Pending', 'Approved') LIMIT 1
            """,
            (assignment["student_user_id"], assignment["instructor_id"], today),
        ).fetchone()
        if upcoming:
            flash("Cancel or complete this pair's future bookings before removing the assignment.", "warning")
            return redirect(url_for("admin_users"))
        conn.execute(
            """
            UPDATE student_instructor_assignments
            SET is_active = 0, ended_at = CURRENT_TIMESTAMP WHERE id = ?
            """,
            (assignment_id,),
        )
        _audit(
            conn,
            "instructor_unassigned",
            details={
                "student_user_id": assignment["student_user_id"],
                "instructor_id": assignment["instructor_id"],
            },
        )
    flash("Instructor assignment removed.", "success")
    return redirect(url_for("admin_users"))


@app.get("/student/dashboard")
@role_required("student")
def student_dashboard():
    now = datetime.now(IST)
    today = now.date().isoformat()
    with get_db() as conn:
        bookings = _booking_rows(
            conn,
            "b.student_user_id = ?",
            (current_user.id,),
            "CASE WHEN b.target_date >= date('now') THEN 0 ELSE 1 END, "
            "b.target_date ASC, b.start_time ASC",
        )
        branch_row = conn.execute(
            "SELECT * FROM branches WHERE id = ?", (current_user.branch_id,)
        ).fetchone()
        stats = {
            "pending": conn.execute(
                "SELECT count(*) FROM bookings WHERE student_user_id = ? AND validation_status = 'Pending'",
                (current_user.id,),
            ).fetchone()[0],
            "upcoming": conn.execute(
                """
                SELECT count(*) FROM bookings
                WHERE student_user_id = ? AND validation_status = 'Approved' AND target_date >= ?
                """,
                (current_user.id, today),
            ).fetchone()[0],
            "completed": conn.execute(
                """
                SELECT count(*) FROM bookings
                WHERE student_user_id = ? AND validation_status = 'Completed'
                """,
                (current_user.id,),
            ).fetchone()[0],
            "attendance_due": conn.execute(
                """
                SELECT count(*) FROM bookings
                WHERE student_user_id = ? AND validation_status = 'Approved'
                  AND target_date < ?
                """,
                (current_user.id, today),
            ).fetchone()[0],
        }
    return render_template(
        "student_dashboard.html",
        bookings=bookings,
        stats=stats,
        branch=dict(branch_row) if branch_row else None,
        today=today,
        current_time=now.strftime("%H:%M"),
    )


@app.get("/student/book")
@role_required("student")
def new_booking():
    _require_student_self_booking()
    with get_db() as conn:
        machines = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT id, machine_code, category, location FROM machines
                WHERE branch_id = ? AND is_active = 1
                ORDER BY category, machine_code
                """,
                (current_user.branch_id,),
            ).fetchall()
        ]
        instructors = [
            dict(row)
            for row in conn.execute(
                """
                SELECT i.id, i.name, i.specialty FROM instructors i
                JOIN student_instructor_assignments a
                  ON a.instructor_id = i.id
                 AND a.student_user_id = ? AND a.is_active = 1
                WHERE i.branch_id = ? AND i.is_active = 1
                  AND i.verification_status = 'verified'
                ORDER BY i.name
                """,
                (current_user.id, current_user.branch_id),
            ).fetchall()
        ]
        services = _service_catalog(conn, current_user.branch_id)
        branch_row = conn.execute(
            "SELECT * FROM branches WHERE id = ?", (current_user.branch_id,)
        ).fetchone()
    return render_template(
        "booking.html",
        machines=machines,
        instructors=instructors,
        services=services,
        student_contact={
            "full_name": current_user.full_name,
            "email": current_user.email,
            "phone": current_user.phone,
        },
        branch=dict(branch_row) if branch_row else None,
        work_windows=WORK_WINDOWS,
        min_date=datetime.now(IST).date().isoformat(),
        max_date=(datetime.now(IST).date() + timedelta(days=90)).isoformat(),
    )


@app.get("/api/available-slots")
@role_required("student")
def api_available_slots():
    _require_student_self_booking()
    try:
        machine_id, instructor_id = _parse_resource_ids(
            request.args.get("machine_id"), request.args.get("instructor_id")
        )
        target = _validate_booking_date(request.args.get("date"))
        service_ids = _parse_service_ids(
            request.args.getlist("service_id") or request.args.get("service_ids")
        )
        with get_db() as conn:
            services = _selected_services(
                conn,
                current_user.branch_id,
                service_ids,
                instructor_id=instructor_id,
                machine_id=machine_id,
                target=target,
            )
            if services:
                try:
                    intake_payload = json.loads(request.args.get("intake") or "{}")
                except json.JSONDecodeError:
                    raise ValueError("Check the service questions and try again.") from None
                _, duration_adjustment, price_adjustment = _validate_intake(
                    conn, services, intake_payload
                )
                duration = sum(int(service["duration_minutes"]) for service in services)
                duration += duration_adjustment
                price_cents = sum(int(service["price_cents"]) for service in services)
                price_cents += price_adjustment
                buffer_before = int(services[0]["buffer_before_minutes"] or 0)
                buffer_after = int(services[-1]["buffer_after_minutes"] or 0)
            else:
                try:
                    duration = int(request.args.get("duration", "30"))
                except (TypeError, ValueError):
                    raise ValueError("Choose a valid session length.") from None
                price_cents = 0
                buffer_before = 0
                buffer_after = 0
            if duration < 30 or duration > 240 or duration % 30:
                raise ValueError("The selected services need a 30-minute to 4-hour slot.")
            slots = _available_slots(
                conn,
                current_user.branch_id,
                machine_id,
                instructor_id,
                target,
                current_user.id,
                duration,
                buffer_before,
                buffer_after,
            )
        message = None if slots else "No matching times remain for this selection."
        return jsonify(
            {
                "slots": slots,
                "available_slots": slots,
                "message": message,
                "duration_minutes": duration,
                "price_cents": price_cents,
                "currency": services[0]["currency"] if services else "INR",
            }
        )
    except ValueError as exc:
        return jsonify({"slots": [], "available_slots": [], "error": str(exc)}), 400


@app.post("/api/bookings")
@role_required("student")
def api_create_booking():
    _require_student_self_booking()
    payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
    payload = payload or {}
    try:
        machine_id, instructor_id = _parse_resource_ids(
            payload.get("machine_id"), payload.get("instructor_id")
        )
        target = _validate_booking_date(payload.get("target_date") or payload.get("date"))
        raw_service_ids = (
            payload.get("service_ids")
            if request.is_json
            else request.form.getlist("service_id") or payload.get("service_ids")
        )
        service_ids = _parse_service_ids(raw_service_ids)
        start_time = str(payload.get("start_time") or "")
        end_time = str(payload.get("end_time") or "")
        notes = " ".join(
            str(payload.get("notes") or payload.get("student_notes") or "").split()
        )
        if len(notes) > 500:
            raise ValueError("Keep your note under 500 characters.")

        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            services = _selected_services(
                conn,
                current_user.branch_id,
                service_ids,
                instructor_id=instructor_id,
                machine_id=machine_id,
                target=target,
            )
            raw_intake = payload.get("intake") or {}
            if isinstance(raw_intake, str):
                try:
                    raw_intake = json.loads(raw_intake)
                except json.JSONDecodeError:
                    raise ValueError("Check the service questions and try again.") from None
            if not request.is_json:
                raw_intake = {
                    key.removeprefix("intake_"): value
                    for key, value in request.form.items()
                    if key.startswith("intake_")
                }
                raw_intake.update(
                    {
                        key.removeprefix("intake_file_"): upload.filename
                        for key, upload in request.files.items()
                        if key.startswith("intake_file_") and upload.filename
                    }
                )
            intake_values, duration_adjustment, price_adjustment = _validate_intake(
                conn, services, raw_intake
            )
            if services:
                duration = sum(int(service["duration_minutes"]) for service in services)
                duration += duration_adjustment
                price_cents = sum(int(service["price_cents"]) for service in services)
                price_cents += price_adjustment
                currency = services[0]["currency"]
                buffer_before = int(services[0]["buffer_before_minutes"] or 0)
                buffer_after = int(services[-1]["buffer_after_minutes"] or 0)
                next_status = (
                    "Pending"
                    if any(service["requires_approval"] for service in services)
                    else "Approved"
                )
            else:
                try:
                    duration = int(payload.get("duration", 30))
                except (TypeError, ValueError):
                    raise ValueError("Choose a valid session length.") from None
                price_cents = 0
                currency = "INR"
                buffer_before = 0
                buffer_after = 0
                next_status = "Pending"
            if duration < 30 or duration > 240 or duration % 30:
                raise ValueError("The selected services need a 30-minute to 4-hour slot.")
            try:
                start_dt = datetime.strptime(start_time, "%H:%M")
                end_dt = datetime.strptime(end_time, "%H:%M")
            except ValueError:
                raise ValueError("Choose one of the available training times.") from None
            if int((end_dt - start_dt).total_seconds() // 60) != duration:
                raise ValueError("The selected time does not match the services.")
            slots = _available_slots(
                conn,
                current_user.branch_id,
                machine_id,
                instructor_id,
                target,
                current_user.id,
                duration,
                buffer_before,
                buffer_after,
            )
            if {"start": start_time, "end": end_time} not in slots:
                raise ValueError("That slot is no longer available. Choose another time.")
            service_name = (
                ", ".join(service["name"] for service in services) if services else None
            )
            cursor = conn.execute(
                """
                INSERT INTO bookings
                    (student_name, mobile_number, student_user_id, machine_id,
                     instructor_id, branch_id, target_date, start_time,
                     end_time, validation_status, notes, service_id,
                     service_name, service_price_cents, currency,
                     buffer_before_minutes, buffer_after_minutes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        CURRENT_TIMESTAMP)
                """,
                (
                    current_user.full_name,
                    current_user.phone,
                    current_user.id,
                    machine_id,
                    instructor_id,
                    current_user.branch_id,
                    target.isoformat(),
                    start_time,
                    end_time,
                    next_status,
                    notes or None,
                    services[0]["id"] if services else None,
                    service_name,
                    price_cents,
                    currency,
                    buffer_before,
                    buffer_after,
                ),
            )
            booking_id = cursor.lastrowid
            for position, service in enumerate(services):
                conn.execute(
                    """
                    INSERT INTO booking_services
                        (booking_id, service_id, service_name, duration_minutes,
                         price_cents, currency, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        booking_id,
                        service["id"],
                        service["name"],
                        service["duration_minutes"],
                        service["price_cents"],
                        service["currency"],
                        position,
                    ),
                )
            for value in intake_values:
                conn.execute(
                    """
                    INSERT INTO booking_intake_values
                        (booking_id, field_id, field_key, field_label, value_text)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        booking_id,
                        value["field_id"],
                        value["field_key"],
                        value["field_label"],
                        value["value_text"],
                    ),
                )
            _save_intake_files(conn, booking_id)
            _audit(
                conn,
                "booking_requested"
                if next_status == "Pending"
                else "booking_confirmed",
                booking_id,
                {
                    "target_date": target.isoformat(),
                    "start_time": start_time,
                    "service_ids": service_ids,
                },
            )
            _queue_booking_notifications(
                conn,
                booking_id,
                "booking_requested"
                if next_status == "Pending"
                else "appointment_approved",
            )
        confirmation_message = (
            "Appointment confirmed and added to your schedule."
            if next_status == "Approved"
            else "Request sent to your instructor for approval."
        )
        return jsonify(
            {
                "success": True,
                "booking_id": booking_id,
                "status": next_status,
                "message": confirmation_message,
                "redirect": url_for("student_dashboard"),
            }
        ), 201
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except DATABASE_INTEGRITY_ERRORS:
        return jsonify({"error": "That slot was just taken. Please choose another time."}), 409


@app.post("/bookings/<int:booking_id>/cancel")
@login_required
def cancel_booking(booking_id):
    now = datetime.now(IST)
    today = now.date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        booking = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        if not booking:
            abort(404)
        student_owner = (
            current_user.role == "student"
            and app.config["A2Z_STUDENT_SELF_BOOKING"]
            and booking["student_user_id"] == current_user.id
        )
        instructor_owner = (
            current_user.role == "instructor"
            and booking["instructor_id"] == current_user.instructor_id
        )
        if current_user.role not in {"admin", "instructor", "student"}:
            abort(403)
        if current_user.role == "instructor" and not instructor_owner:
            abort(404)
        if current_user.role == "student" and not student_owner:
            abort(403)
        if booking["validation_status"] not in ACTIVE_BOOKING_STATUSES:
            flash("This booking is already closed and cannot be cancelled.", "warning")
        elif current_user.role == "student" and (
            booking["target_date"] < today
            or (
                booking["target_date"] == today
                and booking["start_time"] <= now.strftime("%H:%M")
            )
        ):
            flash("A session cannot be cancelled after its scheduled start.", "warning")
        else:
            conn.execute(
                """
                UPDATE bookings SET validation_status = 'Cancelled',
                    cancelled_at = CURRENT_TIMESTAMP,
                    calendar_revision = calendar_revision + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (booking_id,),
            )
            _audit(conn, "booking_cancelled", booking_id)
            _queue_booking_notifications(conn, booking_id, "appointment_cancelled")
            flash("The booking has been cancelled.", "success")
    return redirect(_role_home())


def _calendar_instructors(conn):
    if current_user.role == "instructor" and not current_user.has_permission(
        "everyone_schedule"
    ):
        params = (current_user.instructor_id,)
        where = "i.id = ?"
    elif _portal_branch_id() is not None:
        params = (_portal_branch_id(),)
        where = "i.is_active = 1 AND i.verification_status = 'verified' AND i.branch_id = ?"
    else:
        params = ()
        where = "i.is_active = 1 AND i.verification_status = 'verified'"
    return [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT i.id, i.name, i.branch_id, i.specialty, br.name AS branch_name
            FROM instructors i
            JOIN branches br ON br.id = i.branch_id
            WHERE {where}
            -- Staff order is operational and matches the imported Smart
            -- Scheduling calendar instead of alphabetising the columns.
            ORDER BY br.name, i.display_order, i.id
            """,
            params,
        ).fetchall()
    ]


def _calendar_event(row):
    can_view_contacts = current_user.has_permission("contact_details")
    # Booking notes are operational instructions for the scheduled training,
    # so every authorised staff role viewing that appointment must receive
    # them. Keep private client-profile notes behind the separate client_notes
    # permission used by the client detail screen.
    can_view_notes = current_user.role in {"admin", "booking_agent", "instructor"}
    student_name, admission_number = _booking_client_identity_fields(
        row["student_name"], row["admission_number"]
    )
    phone = row["mobile_number"] or ""
    email = row["student_email"] or ""
    if not can_view_contacts:
        phone = ("•" * max(0, len(phone) - 3)) + phone[-3:] if phone else ""
        if email and "@" in email:
            local, domain = email.split("@", 1)
            email = (local[:1] + "•••@" + domain) if local else "•••@" + domain
    return {
        "type": "appointment",
        "id": row["id"],
        "title": row["service_name"] or row["machine_category"],
        "client_id": row["student_user_id"],
        "student_user_id": row["student_user_id"],
        "student_name": student_name,
        "admission_number": admission_number,
        "student_phone": phone,
        "student_email": email,
        "service_name": row["service_name"] or row["machine_category"],
        "service_price_cents": int(row["service_price_cents"] or 0),
        "currency": row["currency"] or "INR",
        "service_id": row["service_id"],
        "service_ids": row.get("service_ids") or (
            [row["service_id"]] if row["service_id"] else []
        ),
        "service_color": row["service_color"] or "#C8141B",
        "machine_id": row["machine_id"],
        "machine_name": row["machine_code"],
        "machine_category": row["machine_category"],
        "instructor_id": row["instructor_id"],
        "instructor_name": row["instructor_name"],
        "branch_id": row["branch_id"],
        "branch_name": row["branch_name"],
        "date": row["target_date"],
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "status": row["validation_status"],
        "notes": (row["notes"] or "") if can_view_notes else "",
        "class_number": row["class_number"],
        "instructor_mark": (
            row["instructor_mark"]
            if current_user.role == "admin" or (
                current_user.role == "instructor"
                and current_user.instructor_id == row["instructor_id"]
            )
            else None
        ),
        "revision": row["calendar_revision"],
        "buffer_before_minutes": row["buffer_before_minutes"],
        "buffer_after_minutes": row["buffer_after_minutes"],
        "allow_double_booking": bool(row["allow_double_booking"]),
        "series_id": row.get("series_id"),
        "repeat_rule": row.get("repeat_rule") or "none",
        "series_position": row.get("series_position") or 1,
        "series_count": row.get("series_count") or 1,
        # Instructors can update status, mark, and class number on their own
        # appointments through a separate endpoint.
        "can_update_status": (
            current_user.role == "instructor"
            and current_user.instructor_id == row["instructor_id"]
            and row["validation_status"] not in {"Cancelled", "Rejected"}
        ),
        # A transferred instructor's historical appointment can remain on the
        # original branch calendar after the login moves to a new profile.
        # Only an administrator may correct an accidentally cancelled
        # appointment, and the dedicated endpoint changes status/attendance
        # only so the original booking ownership is kept.
        "can_admin_complete_cancelled": (
            current_user.role == "admin"
            and current_user.has_permission("write_access")
            and row["validation_status"] == "Cancelled"
        ),
        "can_edit": (
            current_user.role in {"admin", "booking_agent"}
            and current_user.has_permission("write_access")
            and row["validation_status"] != "Cancelled"
            and (
                current_user.role == "admin"
                or date.fromisoformat(row["target_date"]) >= datetime.now(IST).date()
            )
        ),
    }


def _calendar_busy_event(row):
    reason = " ".join(str(row["reason"] or "Busy time").split())
    break_kind = {
        "breakfast": "breakfast",
        "lunch": "lunch",
        "tea break": "tea",
        "no booking": "no_booking",
        "leave": "leave",
    }.get(reason.lower(), "busy")
    return {
        "type": "busy",
        "id": row["id"],
        "title": reason,
        "busy_kind": break_kind,
        "notes": row["notes"] or "",
        "instructor_id": row["instructor_id"],
        "instructor_name": row["instructor_name"],
        "branch_id": row["branch_id"],
        "date": row["target_date"],
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "status": "Leave" if break_kind == "leave" else "No Booking" if break_kind == "no_booking" else (
            "Break" if break_kind != "busy" else "Busy"
        ),
        "revision": row["calendar_revision"],
        "buffer_before_minutes": 0,
        "buffer_after_minutes": 0,
        "service_color": "#667085",
        "series_id": row.get("series_id"),
        "repeat_rule": row.get("repeat_rule") or "none",
        "series_position": row.get("series_position") or 1,
        "series_count": row.get("series_count") or 1,
        "can_edit": current_user.role == "admin",
    }


def _standard_break_kind(source_reference, reason):
    """Return the standard break key when a busy record is a named break."""
    source = str(source_reference or "")
    if source.startswith(f"{DEFAULT_LUNCH_SOURCE_PREFIX}:"):
        return "lunch"
    if source.startswith(f"{DEFAULT_BREAK_SOURCE_PREFIX}:"):
        parts = source.split(":", 3)
        if len(parts) == 4 and parts[1] in {"breakfast", "lunch", "tea"}:
            return parts[1]
    return {
        "breakfast": "breakfast",
        "lunch": "lunch",
        "tea break": "tea",
    }.get(" ".join(str(reason or "").lower().split()))


def _default_lunch_source(instructor_id, target):
    return f"{DEFAULT_LUNCH_SOURCE_PREFIX}:{instructor_id}:{target.isoformat()}"


def _ensure_default_lunch_breaks(
    conn, start, end, *, instructor_id=None, branch_id=None
):
    """Create editable breakfast, lunch, and tea breaks when dates are viewed."""
    instructor_clauses = [
        "is_active = 1",
        "verification_status = 'verified'",
    ]
    instructor_params = []
    if instructor_id:
        instructor_clauses.append("id = ?")
        instructor_params.append(instructor_id)
    if branch_id:
        instructor_clauses.append("branch_id = ?")
        instructor_params.append(branch_id)
    instructor_ids = [
        row["id"]
        for row in conn.execute(
            f"SELECT id FROM instructors WHERE {' AND '.join(instructor_clauses)}",
            instructor_params,
        ).fetchall()
    ]
    if not instructor_ids:
        return

    active_placeholders = ",".join("?" for _ in ACTIVE_BOOKING_STATUSES)
    target = start
    while target <= end:
        target_text = target.isoformat()
        # Read each day's defaults once instead of issuing several queries
        # for every instructor and break on each calendar refresh.
        exceptions = {
            (row["instructor_id"], row["break_kind"])
            for row in conn.execute(
                "SELECT instructor_id, break_kind FROM default_break_exceptions WHERE target_date = ?",
                (target_text,),
            ).fetchall()
        }
        lunch_exceptions = {
            row["instructor_id"]
            for row in conn.execute(
                "SELECT instructor_id FROM default_lunch_exceptions WHERE target_date = ?",
                (target_text,),
            ).fetchall()
        }
        busy_by_instructor = {}
        for row in conn.execute(
            "SELECT instructor_id, start_time, end_time, reason FROM instructor_time_off WHERE target_date = ?",
            (target_text,),
        ).fetchall():
            busy_by_instructor.setdefault(row["instructor_id"], []).append(dict(row))
        bookings_by_instructor = {}
        for row in conn.execute(
            f"SELECT instructor_id, start_time, end_time FROM bookings WHERE target_date = ? AND validation_status IN ({active_placeholders})",
            (target_text, *ACTIVE_BOOKING_STATUSES),
        ).fetchall():
            bookings_by_instructor.setdefault(row["instructor_id"], []).append(dict(row))
        # A moved default retains its source reference. Include references
        # outside this date so moving a break never recreates its old slot.
        expected_sources = []
        for current_instructor_id in instructor_ids:
            expected_sources.extend(
                f"{DEFAULT_BREAK_SOURCE_PREFIX}:{kind}:{current_instructor_id}:{target_text}"
                for kind, *_ in DEFAULT_STAFF_BREAKS
            )
            expected_sources.append(_default_lunch_source(current_instructor_id, target))
        existing_sources = set()
        for offset in range(0, len(expected_sources), 500):
            source_batch = expected_sources[offset:offset + 500]
            source_placeholders = ",".join("?" for _ in source_batch)
            existing_sources.update(
                row["source_reference"]
                for row in conn.execute(
                    f"SELECT source_reference FROM instructor_time_off WHERE source_reference IN ({source_placeholders})",
                    source_batch,
                ).fetchall()
            )
        for current_instructor_id in instructor_ids:
            for break_kind, title, break_start, break_end in DEFAULT_STAFF_BREAKS:
                source_reference = (
                    f"{DEFAULT_BREAK_SOURCE_PREFIX}:{break_kind}:"
                    f"{current_instructor_id}:{target_text}"
                )
                legacy_source_reference = (
                    _default_lunch_source(current_instructor_id, target)
                    if break_kind == "lunch"
                    else source_reference
                )
                if (current_instructor_id, break_kind) in exceptions:
                    continue
                if break_kind == "lunch" and current_instructor_id in lunch_exceptions:
                    continue
                if source_reference in existing_sources or legacy_source_reference in existing_sources:
                    continue
                if any(
                    str(row["reason"] or "").strip().lower() == title.lower()
                    or (row["start_time"] < break_end and row["end_time"] > break_start)
                    for row in busy_by_instructor.get(current_instructor_id, [])
                ):
                    continue
                if any(
                    row["start_time"] < break_end and row["end_time"] > break_start
                    for row in bookings_by_instructor.get(current_instructor_id, [])
                ):
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO instructor_time_off
                        (instructor_id, target_date, start_time, end_time, reason,
                         notes, calendar_revision, source_reference, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, CURRENT_TIMESTAMP)
                    """,
                    (
                        current_instructor_id,
                        target_text,
                        break_start,
                        break_end,
                        title,
                        f"Default {title.lower()}; administrators can edit this slot.",
                        source_reference,
                    ),
                )
                existing_sources.add(source_reference)
                busy_by_instructor.setdefault(current_instructor_id, []).append({
                    "start_time": break_start, "end_time": break_end, "reason": title,
                })
        target += timedelta(days=1)


def _calendar_slot_event(row):
    machine_name = (row["machine_code"] or row["machine_category"] or "Slot").replace("-", " ")
    return {
        "type": "slot",
        "id": row["id"],
        "title": f"SLOT - {machine_name.upper()}",
        "notes": row["notes"] or "",
        "machine_id": row["machine_id"],
        "machine_name": machine_name,
        "machine_category": row.get("machine_category") or "",
        "instructor_id": row["instructor_id"],
        "instructor_name": row["instructor_name"],
        "branch_id": row["branch_id"],
        "date": row["target_date"],
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "status": "Booking slot",
        "revision": row["calendar_revision"],
        "buffer_before_minutes": 0,
        "buffer_after_minutes": 0,
        "service_color": "#79c5df",
        "series_id": row.get("series_id"),
        "repeat_rule": row.get("repeat_rule") or "none",
        "series_position": row.get("series_position") or 1,
        "series_count": row.get("series_count") or 1,
        "can_edit": (
            current_user.role == "admin"
            or (
                current_user.role == "instructor"
                and current_user.has_permission("manage_own_booking_slots")
                and int(row["instructor_id"]) == int(current_user.instructor_id or 0)
            )
        ),
    }


@app.get("/calendar")
@role_required("booking_agent", "instructor", "admin")
def calendar_view():
    requested_date = request.args.get("date", "")
    try:
        calendar_date = date.fromisoformat(requested_date) if requested_date else datetime.now(IST).date()
    except ValueError:
        calendar_date = datetime.now(IST).date()
    try:
        requested_client_id = int(request.args.get("client", ""))
    except (TypeError, ValueError):
        requested_client_id = None
    with get_db() as conn:
        instructors = _calendar_instructors(conn)
        if current_user.role == "instructor" and not current_user.has_permission(
            "everyone_schedule"
        ):
            branch_ids = [current_user.branch_id]
        elif _portal_branch_id() is not None:
            branch_ids = [_portal_branch_id()]
        else:
            branch_ids = sorted({item["branch_id"] for item in instructors})
        # Client lookup is type-ahead. Loading tens of thousands of clients as
        # <option> elements made restored Smart Scheduling databases slow and
        # memory-heavy; only a deep-linked client needs to be preloaded.
        students = []
        if requested_client_id:
            params = [requested_client_id]
            branch_clause = ""
            if _portal_branch_id() is not None:
                branch_clause = " AND branch_id = ?"
                params.append(_portal_branch_id())
            students = [
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT id, full_name, branch_id FROM users
                    WHERE id = ? AND role = 'student' AND is_active = 1
                    {branch_clause}
                    """,
                    params,
                ).fetchall()
            ]
        if branch_ids:
            placeholders = ",".join("?" for _ in branch_ids)
            machines = [
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT id, machine_code, category, branch_id FROM machines
                    WHERE is_active = 1 AND branch_id IN ({placeholders})
                    ORDER BY category, machine_code
                    """,
                    branch_ids,
                ).fetchall()
            ]
            services = []
            for branch_id in branch_ids:
                services.extend(_service_catalog(conn, branch_id))
        else:
            machines = []
            services = []
    selected_client_id = (
        requested_client_id
        if requested_client_id
        and any(client["id"] == requested_client_id for client in students)
        else None
    )
    selected_instructor = (
        current_user.instructor_id
        if current_user.role == "instructor"
        and not current_user.has_permission("everyone_schedule")
        else (instructors[0]["id"] if len(instructors) == 1 else None)
    )
    return render_template(
        "calendar.html",
        calendar_date=calendar_date.isoformat(),
        instructors=instructors,
        students=students,
        machines=machines,
        services=services,
        selected_instructor=selected_instructor,
        selected_client_id=selected_client_id,
    )


@app.get("/api/calendar/events")
@role_required("booking_agent", "instructor", "admin")
def api_calendar_events():
    try:
        start = date.fromisoformat(request.args.get("start", ""))
        end = date.fromisoformat(request.args.get("end", ""))
    except ValueError:
        return jsonify({"error": "Choose a valid calendar range."}), 400
    if end < start or (end - start).days > 35:
        return jsonify({"error": "Calendar ranges can cover up to 36 days."}), 400
    clauses = ["b.target_date BETWEEN ? AND ?"]
    params = [start.isoformat(), end.isoformat()]
    selected_instructor_id = None
    selected_branch_id = None
    if current_user.role == "instructor" and not current_user.has_permission(
        "everyone_schedule"
    ):
        selected_instructor_id = current_user.instructor_id
        clauses.append("b.instructor_id = ?")
        params.append(selected_instructor_id)
    else:
        if _portal_branch_id() is not None:
            selected_branch_id = _portal_branch_id()
            clauses.append("b.branch_id = ?")
            params.append(selected_branch_id)
        else:
            instructor_value = request.args.get("instructor_id", "")
            branch_value = request.args.get("branch_id", "")
            if instructor_value:
                try:
                    selected_instructor_id = int(instructor_value)
                    clauses.append("b.instructor_id = ?")
                    params.append(selected_instructor_id)
                except ValueError:
                    return jsonify({"error": "Choose a valid instructor."}), 400
            if branch_value:
                try:
                    selected_branch_id = int(branch_value)
                    clauses.append("b.branch_id = ?")
                    params.append(selected_branch_id)
                except ValueError:
                    return jsonify({"error": "Choose a valid branch."}), 400
    status_lookup = {
        "pending": "Pending",
        "approved": "Approved",
        "confirmed": "Approved",
        "rejected": "Rejected",
        "cancelled": "Cancelled",
        "completed": "Completed",
        "no-show": "No-show",
        "running-late": "Running Late",
        "absent": "No-show",
        "no-action": "No Action",
    }
    requested_status = (
        (request.args.get("status") or "").strip().lower()
        if current_user.role == "admin"
        else ""
    )
    selected_status = status_lookup.get(requested_status, "")
    valid_statuses = {*ACTIVE_BOOKING_STATUSES, *FINAL_BOOKING_STATUSES}
    if requested_status and selected_status not in valid_statuses:
        return jsonify({"error": "Choose a valid appointment status."}), 400
    if selected_status:
        clauses.append("b.validation_status = ?")
        params.append(selected_status)
    with get_db() as conn:
        _ensure_default_lunch_breaks(
            conn,
            start,
            end,
            instructor_id=selected_instructor_id,
            branch_id=selected_branch_id,
        )
        rows = _booking_rows(
            conn,
            " AND ".join(clauses),
            params,
            "b.target_date, b.start_time, i.name",
        )
        booking_ids = [row["id"] for row in rows]
        service_map = {booking_id: [] for booking_id in booking_ids}
        if booking_ids:
            placeholders = ",".join("?" for _ in booking_ids)
            for service_row in conn.execute(
                f"""
                SELECT booking_id, service_id
                FROM booking_services
                WHERE booking_id IN ({placeholders}) AND service_id IS NOT NULL
                ORDER BY booking_id, sort_order, id
                """,
                booking_ids,
            ).fetchall():
                service_map[service_row["booking_id"]].append(service_row["service_id"])
        for row in rows:
            row["service_ids"] = service_map.get(row["id"], [])

        busy_clauses = ["t.target_date BETWEEN ? AND ?"]
        busy_params = [start.isoformat(), end.isoformat()]
        if selected_instructor_id:
            busy_clauses.append("t.instructor_id = ?")
            busy_params.append(selected_instructor_id)
        if selected_branch_id:
            busy_clauses.append("i.branch_id = ?")
            busy_params.append(selected_branch_id)
        busy_rows = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT t.*, i.name AS instructor_name, i.branch_id
                FROM instructor_time_off t
                JOIN instructors i ON i.id = t.instructor_id
                WHERE {" AND ".join(busy_clauses)}
                ORDER BY t.target_date, t.start_time, i.name
                """,
                busy_params,
            ).fetchall()
        ]
        slot_clauses = ["s.target_date BETWEEN ? AND ?"]
        slot_params = [start.isoformat(), end.isoformat()]
        if selected_instructor_id:
            slot_clauses.append("s.instructor_id = ?")
            slot_params.append(selected_instructor_id)
        if selected_branch_id:
            slot_clauses.append("s.branch_id = ?")
            slot_params.append(selected_branch_id)
        slot_rows = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT s.*, i.name AS instructor_name,
                       m.machine_code, m.category AS machine_category
                FROM booking_slots s
                JOIN instructors i ON i.id = s.instructor_id
                JOIN machines m ON m.id = s.machine_id
                WHERE {" AND ".join(slot_clauses)}
                ORDER BY s.target_date, s.start_time, i.name
                """,
                slot_params,
            ).fetchall()
        ]
    events = [_calendar_event(row) for row in rows]
    events.extend(_calendar_busy_event(row) for row in busy_rows)
    events.extend(_calendar_slot_event(row) for row in slot_rows)
    events.sort(key=lambda item: (item["date"], item["start_time"], str(item["id"])))
    return jsonify({"events": events})


def _staff_booking_resources(conn, student_id, instructor_id, machine_id):
    student = conn.execute(
        """
        SELECT id, full_name, phone, branch_id
        FROM users
        WHERE id = ? AND role = 'student' AND is_active = 1
        """,
        (student_id,),
    ).fetchone()
    if not student:
        raise ValueError("Choose an active client.")

    instructor = conn.execute(
        """
        SELECT id, name, branch_id
        FROM instructors
        WHERE id = ? AND is_active = 1 AND verification_status = 'verified'
        """,
        (instructor_id,),
    ).fetchone()
    if not instructor:
        raise ValueError("The instructor selected from this calendar is not active.")

    machine = conn.execute(
        "SELECT id, branch_id FROM machines WHERE id = ? AND is_active = 1",
        (machine_id,),
    ).fetchone()
    if not machine:
        raise ValueError("Choose active equipment for this appointment.")

    if not (
        student["branch_id"] == instructor["branch_id"] == machine["branch_id"]
    ):
        raise ValueError(
            "The client, clicked instructor, and equipment must belong to the same branch."
        )

    _require_branch_access(student["branch_id"])
    if current_user.role == "instructor" and instructor_id != current_user.instructor_id:
        abort(403)
    return {
        "student_id": student["id"],
        "full_name": student["full_name"],
        "phone": student["phone"],
        "branch_id": student["branch_id"],
        "instructor_id": instructor["id"],
        "instructor_name": instructor["name"],
        "machine_id": machine["id"],
    }


def _busy_time_range(start_value, end_value):
    start_time = str(start_value or "")
    end_time = str(end_value or "")
    start_minutes = _time_to_minutes(start_time)
    end_minutes = _time_to_minutes(end_time)
    if start_minutes % 5 or end_minutes % 5:
        raise ValueError("Busy time must use 5-minute increments.")
    if start_minutes >= end_minutes:
        raise ValueError("The finish time must be later than the start time.")
    if end_minutes - start_minutes > 12 * 60:
        raise ValueError("A busy period cannot be longer than 12 hours.")
    return start_time, end_time, start_minutes, end_minutes


def _validate_staff_day_range(start_minutes, end_minutes, item_name="Booking"):
    if start_minutes < STAFF_DAY_START_MINUTES or end_minutes > STAFF_DAY_END_MINUTES:
        raise ValueError(f"{item_name} must be between 6:00 am and 6:30 pm.")
    if start_minutes >= STAFF_DAY_END_MINUTES:
        raise ValueError(f"{item_name} must start before 6:30 pm.")


def _assert_active_appointment_not_past(
    target, start_minutes, status, *, action, allow_admin_past=False
):
    """Prevent elapsed work, unless an administrator explicitly confirms it."""
    if status not in ACTIVE_BOOKING_STATUSES:
        return
    now = datetime.now(IST)
    if target < now.date() or (
        target == now.date()
        and start_minutes < (now.hour * 60 + now.minute)
    ):
        if current_user.role == "admin" and allow_admin_past:
            return
        past_action = "created in" if action == "created" else "moved into"
        raise ValueError(
            f"Active appointments cannot be {past_action} the past without administrator confirmation."
        )


def _assert_past_appointment_edit_allowed(booking):
    """Keep historical appointments read-only for non-administrator roles."""
    if current_user.role == "admin":
        return
    try:
        booking_date = date.fromisoformat(str(booking["target_date"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("This appointment has an invalid date.") from exc
    if booking_date < datetime.now(IST).date():
        raise ValueError("Past appointments can be edited only by an administrator.")


def _assert_appointment_outside_breaks(
    conn, instructor_id, target, start_minutes, end_minutes
):
    """Breaks and recorded busy time are absolute, even for double bookings."""
    busy = conn.execute(
        """
        SELECT reason, start_time, end_time
        FROM instructor_time_off
        WHERE instructor_id = ? AND target_date = ?
          AND start_time < ? AND end_time > ?
        ORDER BY start_time
        LIMIT 1
        """,
        (
            instructor_id,
            target.isoformat(),
            _minutes_to_time(end_minutes),
            _minutes_to_time(start_minutes),
        ),
    ).fetchone()
    if busy:
        label = " ".join(str(busy["reason"] or "Staff break").split())
        raise AppointmentConflictError(
            f"Appointments cannot overlap {label} "
            f"({busy['start_time']}–{busy['end_time']})."
        )


def _assert_busy_time_available(
    conn,
    instructor_id,
    target,
    start_minutes,
    end_minutes,
    *,
    exclude_id=None,
    allow_standard_break_overlap=False,
):
    active_placeholders = ",".join("?" for _ in ACTIVE_BOOKING_STATUSES)
    bookings = conn.execute(
        f"""
        SELECT start_time, end_time, 0 AS buffer_before_minutes,
               0 AS buffer_after_minutes
        FROM bookings
        WHERE instructor_id = ? AND target_date = ?
          AND validation_status IN ({active_placeholders})
        """,
        (instructor_id, target.isoformat(), *ACTIVE_BOOKING_STATUSES),
    ).fetchall()
    for booking in bookings:
        occupied_start = _time_to_minutes(booking["start_time"]) - int(
            booking["buffer_before_minutes"] or 0
        )
        occupied_end = _time_to_minutes(booking["end_time"]) + int(
            booking["buffer_after_minutes"] or 0
        )
        if start_minutes < occupied_end and end_minutes > occupied_start:
            raise AppointmentConflictError(
                "That busy time overlaps the visible time of an existing appointment."
            )
    params = [instructor_id, target.isoformat()]
    exclude_clause = ""
    if exclude_id is not None:
        exclude_clause = " AND id != ?"
        params.append(exclude_id)
    existing_rows = conn.execute(
        f"""
        SELECT id, reason, source_reference FROM instructor_time_off
        WHERE instructor_id = ? AND target_date = ?
          AND start_time < ? AND end_time > ? {exclude_clause}
        """,
        (*params[:2], _minutes_to_time(end_minutes), _minutes_to_time(start_minutes), *params[2:]),
    ).fetchall()
    for existing in existing_rows:
        if allow_standard_break_overlap and _standard_break_kind(
            existing["source_reference"], existing["reason"]
        ):
            continue
        raise AppointmentConflictError("That busy time overlaps another busy period.")


class LeaveBookingConfirmationRequired(AppointmentConflictError):
    def __init__(self, bookings):
        super().__init__(
            f"Leave overlaps {len(bookings)} active appointment(s). "
            "Confirm cancellation of these appointments to save the leave."
        )
        self.bookings = bookings


def _cancel_confirmed_leave_bookings(
    conn, instructor_id, dates, start_minutes, end_minutes, confirmations
):
    """Cancel only the exact active bookings reviewed in the Leave prompt."""
    target_dates = sorted(set(dates))
    for target in target_dates:
        _lock_instructor_day(conn, instructor_id, target)
    placeholders = ",".join("?" for _ in target_dates)
    status_placeholders = ",".join("?" for _ in ACTIVE_BOOKING_STATUSES)
    lock_clause = " FOR UPDATE OF b" if postgres_url() else ""
    rows = conn.execute(
        f"""
        SELECT b.id, b.calendar_revision, b.target_date, b.start_time,
               b.end_time, b.validation_status, b.instructor_id, b.branch_id,
               COALESCE(u.full_name, 'Client') AS student_name
        FROM bookings b
        LEFT JOIN users u ON u.id = b.student_user_id
        WHERE b.instructor_id = ? AND b.target_date IN ({placeholders})
          AND b.validation_status IN ({status_placeholders})
          AND b.start_time < ? AND b.end_time > ?
        ORDER BY b.target_date, b.start_time, b.id{lock_clause}
        """,
        (
            instructor_id, *(target.isoformat() for target in target_dates),
            *ACTIVE_BOOKING_STATUSES,
            _minutes_to_time(end_minutes), _minutes_to_time(start_minutes),
        ),
    ).fetchall()
    if not rows:
        return []
    snapshot = [
        {
            "id": row["id"], "revision": row["calendar_revision"],
            "client": row["student_name"], "date": row["target_date"],
            "start_time": row["start_time"], "end_time": row["end_time"],
        }
        for row in rows
    ]
    if confirmations is None:
        raise LeaveBookingConfirmationRequired(snapshot)
    if not isinstance(confirmations, list):
        raise ValueError("Review overlapping appointments before saving leave.")
    try:
        confirmed = {(int(item["id"]), int(item["revision"])) for item in confirmations}
    except (KeyError, TypeError, ValueError):
        raise ValueError("Review overlapping appointments before saving leave.") from None
    expected = {(row["id"], row["calendar_revision"]) for row in rows}
    if confirmed != expected:
        raise LeaveBookingConfirmationRequired(snapshot)
    for row in rows:
        _assert_past_appointment_edit_allowed(row)
        cursor = conn.execute(
            f"""
            UPDATE bookings
            SET validation_status = 'Cancelled', cancelled_at = CURRENT_TIMESTAMP,
                calendar_revision = calendar_revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND calendar_revision = ?
              AND validation_status IN ({status_placeholders})
            """,
            (row["id"], row["calendar_revision"], *ACTIVE_BOOKING_STATUSES),
        )
        if cursor.rowcount != 1:
            raise AppointmentConflictError(
                "An appointment changed. Review the leave and try again."
            )
        _audit(
            conn, "booking_cancelled", row["id"],
            details={"reason": "instructor_leave", "instructor_id": instructor_id},
        )
        _queue_booking_notifications(conn, row["id"], "appointment_cancelled")
    return [
        _calendar_event(_booking_rows(conn, "b.id = ?", (row["id"],))[0])
        for row in rows
    ]


@app.post("/api/calendar/busy-times")
@role_required("admin")
def api_calendar_create_busy_time():
    payload = request.get_json(silent=True) or {}
    try:
        instructor_id = int(payload.get("instructor_id"))
        if current_user.role == "instructor":
            if instructor_id != current_user.instructor_id:
                abort(403)
        target = _validate_booking_date(
            payload.get("target_date"), enforce_online_window=False
        )
        if (
            target < datetime.now(IST).date()
            and not (
                current_user.role == "admin"
                and payload.get("allow_past_busy_time") is True
            )
        ):
            raise ValueError(
                "Busy time cannot be added in the past without administrator confirmation."
            )
        start_time, end_time, start_minutes, end_minutes = _busy_time_range(
            payload.get("start_time"), payload.get("end_time")
        )
        break_type = str(payload.get("break_type") or "busy").strip().lower()
        break_titles = {
            "breakfast": "Breakfast",
            "lunch": "Lunch",
            "tea": "Tea Break",
            "no_booking": "No Booking",
            "leave": "Leave",
        }
        if break_type not in {"busy", *break_titles}:
            raise ValueError("Choose Breakfast, Lunch, Tea Break, Leave, No Booking, or Busy time.")
        title = (
            break_titles.get(break_type)
            or " ".join(str(payload.get("title") or "").split())[:120]
            or "Busy time"
        )
        notes = str(payload.get("notes") or "").strip()[:500]
        dates, repeat_rule = _repeat_dates(
            target, payload.get("repeat"), payload.get("repeat_count")
        )
        series_id = secrets.token_urlsafe(12) if len(dates) > 1 else None
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            instructor = conn.execute(
                """
                SELECT id, name, branch_id FROM instructors
                WHERE id = ? AND is_active = 1
                  AND verification_status = 'verified'
                """,
                (instructor_id,),
            ).fetchone()
            if not instructor:
                raise ValueError("Choose an active, verified instructor.")
            _require_branch_access(instructor["branch_id"])
            if (
                current_user.role == "instructor"
                and instructor["branch_id"] != current_user.branch_id
            ):
                abort(403)
            cancelled_events = (
                _cancel_confirmed_leave_bookings(
                    conn, instructor_id, dates, start_minutes, end_minutes,
                    payload.get("leave_booking_confirmations"),
                ) if break_type == "leave" else []
            )
            created = []
            for position, occurrence_date in enumerate(dates, start=1):
                _assert_busy_time_available(
                    conn,
                    instructor_id,
                    occurrence_date,
                    start_minutes,
                    end_minutes,
                    allow_standard_break_overlap=(break_type in {"no_booking", "leave"}),
                )
                time_off_id = conn.execute(
                    """
                    INSERT INTO instructor_time_off
                        (instructor_id, target_date, start_time, end_time,
                         reason, notes, series_id, repeat_rule, series_position,
                         series_count, calendar_revision, created_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?,
                            CURRENT_TIMESTAMP)
                    """,
                    (
                        instructor_id,
                        occurrence_date.isoformat(),
                        start_time,
                        end_time,
                        title,
                        notes or None,
                        series_id,
                        repeat_rule,
                        position,
                        len(dates),
                        current_user.id,
                    ),
                ).lastrowid
                row = conn.execute(
                    """
                    SELECT t.*, i.name AS instructor_name, i.branch_id
                    FROM instructor_time_off t
                    JOIN instructors i ON i.id = t.instructor_id
                    WHERE t.id = ?
                    """,
                    (time_off_id,),
                ).fetchone()
                created.append(_calendar_busy_event(dict(row)))
            _audit(
                conn,
                "busy_time_created",
                details={
                    "instructor_id": instructor_id,
                    "start_date": target.isoformat(),
                    "repeat_rule": repeat_rule,
                    "created_count": len(created),
                },
            )
        return jsonify(
            {
                "success": True,
                "event": created[0],
                "events": created,
                "created_count": len(created),
                "cancelled_events": cancelled_events,
                "cancelled_count": len(cancelled_events),
            }
        ), 201
    except LeaveBookingConfirmationRequired as exc:
        return jsonify({"error": str(exc), "leave_bookings": exc.bookings}), 409
    except AppointmentConflictError as exc:
        return jsonify({"error": str(exc)}), 409
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/calendar/busy-times/<int:time_off_id>")
@role_required("admin")
def api_calendar_update_busy_time(time_off_id):
    payload = request.get_json(silent=True) or {}
    try:
        revision = int(payload.get("revision"))
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM instructor_time_off WHERE id = ?",
                (time_off_id,),
            ).fetchone()
            if not existing:
                abort(404)
            existing_instructor = conn.execute(
                "SELECT branch_id FROM instructors WHERE id = ?",
                (existing["instructor_id"],),
            ).fetchone()
            if not existing_instructor:
                abort(404)
            _require_branch_access(existing_instructor["branch_id"])
            if (
                current_user.role == "instructor"
                and existing["instructor_id"] != current_user.instructor_id
            ):
                abort(404)
            if revision != existing["calendar_revision"]:
                return jsonify(
                    {
                        "error": "This busy time changed in another window. The calendar has been refreshed."
                    }
                ), 409

            instructor_id = int(
                payload.get("instructor_id") or existing["instructor_id"]
            )
            if (
                current_user.role == "instructor"
                and instructor_id != current_user.instructor_id
            ):
                abort(403)
            target = _validate_booking_date(
                payload.get("target_date") or existing["target_date"],
                enforce_online_window=False,
            )
            if (
                target < datetime.now(IST).date()
                and target.isoformat() != existing["target_date"]
                and not (
                    current_user.role == "admin"
                    and payload.get("allow_past_busy_time") is True
                )
            ):
                raise ValueError(
                    "Busy time cannot be moved into the past without administrator confirmation."
                )
            start_time, end_time, start_minutes, end_minutes = _busy_time_range(
                payload.get("start_time") or existing["start_time"],
                payload.get("end_time") or existing["end_time"],
            )
            break_type = str(payload.get("break_type") or "busy").strip().lower()
            break_titles = {
                "breakfast": "Breakfast",
                "lunch": "Lunch",
                "tea": "Tea Break",
                "no_booking": "No Booking",
                "leave": "Leave",
            }
            if break_type not in {"busy", *break_titles}:
                raise ValueError("Choose Breakfast, Lunch, Tea Break, Leave, No Booking, or Busy time.")
            title_source = payload.get("title") if "title" in payload else existing["reason"]
            title = (
                break_titles.get(break_type)
                or " ".join(str(title_source or "").split())[:120]
                or "Busy time"
            )
            notes = (
                str(payload.get("notes") or "").strip()[:500]
                if "notes" in payload
                else existing["notes"]
            )
            existing_break_kind = _standard_break_kind(
                existing["source_reference"], existing["reason"]
            )
            instructor = conn.execute(
                """
                SELECT id, name, branch_id FROM instructors
                WHERE id = ? AND is_active = 1
                  AND verification_status = 'verified'
                """,
                (instructor_id,),
            ).fetchone()
            if not instructor:
                raise ValueError("Choose an active, verified instructor.")
            _require_branch_access(instructor["branch_id"])
            if (
                current_user.role == "instructor"
                and instructor["branch_id"] != current_user.branch_id
            ):
                abort(403)
            cancelled_events = (
                _cancel_confirmed_leave_bookings(
                    conn, instructor_id, [target], start_minutes, end_minutes,
                    payload.get("leave_booking_confirmations"),
                ) if break_type == "leave" else []
            )
            _assert_busy_time_available(
                conn,
                instructor_id,
                target,
                start_minutes,
                end_minutes,
                exclude_id=time_off_id,
                allow_standard_break_overlap=(break_type in {"no_booking", "leave"}),
            )
            source_reference = existing["source_reference"]
            # A default break moved to another staff column/date must not be
            # regenerated at its old place. Preserve it as the default break
            # at its new location instead.
            if existing_break_kind and (
                instructor_id != existing["instructor_id"]
                or target.isoformat() != existing["target_date"]
            ):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO default_break_exceptions
                        (instructor_id, target_date, break_kind)
                    VALUES (?, ?, ?)
                    """,
                    (
                        existing["instructor_id"],
                        existing["target_date"],
                        existing_break_kind,
                    ),
                )
                source_reference = (
                    f"{DEFAULT_BREAK_SOURCE_PREFIX}:{existing_break_kind}:"
                    f"{instructor_id}:{target.isoformat()}"
                )
            cursor = conn.execute(
                """
                UPDATE instructor_time_off
                SET instructor_id = ?, target_date = ?, start_time = ?,
                    end_time = ?, reason = ?, notes = ?, source_reference = ?,
                    calendar_revision = calendar_revision + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND calendar_revision = ?
                """,
                (
                    instructor_id,
                    target.isoformat(),
                    start_time,
                    end_time,
                    title,
                    notes or None,
                    source_reference,
                    time_off_id,
                    revision,
                ),
            )
            if not cursor.rowcount:
                raise AppointmentConflictError(
                    "This busy time changed in another window. The calendar has been refreshed."
                )
            _audit(
                conn,
                "busy_time_updated",
                details={
                    "time_off_id": time_off_id,
                    "instructor_id": instructor_id,
                    "target_date": target.isoformat(),
                },
            )
            row = conn.execute(
                """
                SELECT t.*, i.name AS instructor_name, i.branch_id
                FROM instructor_time_off t
                JOIN instructors i ON i.id = t.instructor_id
                WHERE t.id = ?
                """,
                (time_off_id,),
            ).fetchone()
        return jsonify(
            {"success": True, "event": _calendar_busy_event(dict(row)),
             "cancelled_events": cancelled_events, "cancelled_count": len(cancelled_events)}
        )
    except LeaveBookingConfirmationRequired as exc:
        return jsonify({"error": str(exc), "leave_bookings": exc.bookings}), 409
    except AppointmentConflictError as exc:
        return jsonify({"error": str(exc)}), 409
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/calendar/busy-times/<int:time_off_id>")
@role_required("admin")
def api_calendar_delete_busy_time(time_off_id):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM instructor_time_off WHERE id = ?", (time_off_id,)
        ).fetchone()
        if not row:
            abort(404)
        instructor = conn.execute(
            "SELECT branch_id FROM instructors WHERE id = ?", (row["instructor_id"],)
        ).fetchone()
        if not instructor:
            abort(404)
        _require_branch_access(instructor["branch_id"])
        if (
            current_user.role == "instructor"
            and row["instructor_id"] != current_user.instructor_id
        ):
            abort(404)
        source_reference = str(row["source_reference"] or "")
        break_kind = _standard_break_kind(source_reference, row["reason"])
        if break_kind:
            conn.execute(
                """
                INSERT OR IGNORE INTO default_break_exceptions
                    (instructor_id, target_date, break_kind)
                VALUES (?, ?, ?)
                """,
                (row["instructor_id"], row["target_date"], break_kind),
            )
        if source_reference.startswith(f"{DEFAULT_LUNCH_SOURCE_PREFIX}:"):
            conn.execute(
                """
                INSERT OR IGNORE INTO default_lunch_exceptions
                    (instructor_id, target_date)
                VALUES (?, ?)
                """,
                (row["instructor_id"], row["target_date"]),
            )
        conn.execute("DELETE FROM instructor_time_off WHERE id = ?", (time_off_id,))
        _audit(
            conn,
            "busy_time_deleted",
            details={
                "time_off_id": time_off_id,
                "instructor_id": row["instructor_id"],
                "target_date": row["target_date"],
            },
        )
    return jsonify({"success": True})


@app.route(
    "/api/calendar/busy-times/<int:time_off_id>/upcoming",
    methods=["GET", "DELETE"],
)
@role_required("admin")
def api_calendar_delete_upcoming_busy_times(time_off_id):
    """Preview or delete only this recurring busy slot from this date onward."""
    with get_db() as conn:
        if request.method == "DELETE":
            conn.execute("BEGIN IMMEDIATE")
        selected = conn.execute(
            """
            SELECT t.*, i.name AS instructor_name, i.branch_id
            FROM instructor_time_off t
            JOIN instructors i ON i.id = t.instructor_id
            WHERE t.id = ?
            """,
            (time_off_id,),
        ).fetchone()
        if not selected:
            abort(404)
        _require_branch_access(selected["branch_id"])
        # Prefer the explicit repeat-series id. Imported or individually
        # created rows may not have one, so match only the same title and
        # visible time in that case. Never select other busy slots or bookings.
        if selected["series_id"]:
            scope_clause = "series_id = ?"
            scope_params = (selected["series_id"],)
        else:
            scope_clause = (
                "lower(trim(COALESCE(reason, ''))) = lower(trim(?)) "
                "AND start_time = ? AND end_time = ?"
            )
            scope_params = (
                selected["reason"] or "",
                selected["start_time"],
                selected["end_time"],
            )
        rows = conn.execute(
            f"""
            SELECT id, target_date, reason, source_reference
            FROM instructor_time_off
            WHERE instructor_id = ? AND target_date >= ?
              AND {scope_clause}
            ORDER BY target_date, start_time, id
            """,
            (
                selected["instructor_id"],
                selected["target_date"],
                *scope_params,
            ),
        ).fetchall()
        preview = {
            "count": len(rows),
            "instructor_id": selected["instructor_id"],
            "instructor_name": selected["instructor_name"],
            "from_date": selected["target_date"],
            "busy_title": selected["reason"] or "Busy time",
            "start_time": selected["start_time"],
            "end_time": selected["end_time"],
        }
        if request.method == "GET":
            return jsonify(preview)

        # Record exceptions for generated standard breaks so deleted dates do
        # not immediately reappear when the calendar refreshes.
        for row in rows:
            break_kind = _standard_break_kind(
                row["source_reference"], row["reason"]
            )
            if break_kind:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO default_break_exceptions
                        (instructor_id, target_date, break_kind)
                    VALUES (?, ?, ?)
                    """,
                    (selected["instructor_id"], row["target_date"], break_kind),
                )
        deleted = conn.execute(
            f"""
            DELETE FROM instructor_time_off
            WHERE instructor_id = ? AND target_date >= ?
              AND {scope_clause}
            """,
            (
                selected["instructor_id"],
                selected["target_date"],
                *scope_params,
            ),
        ).rowcount
        _audit(
            conn,
            "upcoming_busy_times_deleted",
            details={
                "instructor_id": selected["instructor_id"],
                "from_date": selected["target_date"],
                "busy_title": selected["reason"] or "Busy time",
                "start_time": selected["start_time"],
                "end_time": selected["end_time"],
                "deleted_count": deleted,
            },
        )
    return jsonify({"success": True, "deleted_count": deleted, **preview})


@app.delete("/api/calendar/default-breaks/<break_kind>")
@role_required("admin")
def api_calendar_delete_default_break_for_all(break_kind):
    """Remove one named break across all staff columns for a selected day."""
    labels = {"breakfast": "Breakfast", "lunch": "Lunch", "tea": "Tea Break"}
    if break_kind not in labels:
        return jsonify({"error": "Choose Breakfast, Lunch, or Tea Break."}), 400
    payload = request.get_json(silent=True) or {}
    try:
        target = _validate_booking_date(payload.get("target_date"), enforce_online_window=False)
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        portal_branch_id = _portal_branch_id()
        instructor_branch_clause = ""
        instructor_branch_params = ()
        if portal_branch_id is not None:
            instructor_branch_clause = " AND branch_id = ?"
            instructor_branch_params = (portal_branch_id,)
        instructor_ids = [
            row["id"]
            for row in conn.execute(
                f"""
                SELECT id FROM instructors
                WHERE is_active = 1 AND verification_status = 'verified'
                {instructor_branch_clause}
                """,
                instructor_branch_params,
            ).fetchall()
        ]
        for instructor_id in instructor_ids:
            conn.execute(
                """
                INSERT OR IGNORE INTO default_break_exceptions
                    (instructor_id, target_date, break_kind)
                VALUES (?, ?, ?)
                """,
                (instructor_id, target.isoformat(), break_kind),
            )
        delete_instructor_clause = ""
        delete_instructor_params = ()
        if instructor_ids:
            placeholders = ",".join("?" for _ in instructor_ids)
            delete_instructor_clause = f" AND instructor_id IN ({placeholders})"
            delete_instructor_params = tuple(instructor_ids)
        elif portal_branch_id is not None:
            delete_instructor_clause = " AND 1 = 0"
        deleted = conn.execute(
            f"""
            DELETE FROM instructor_time_off
            WHERE target_date = ?
              {delete_instructor_clause}
              AND (
                source_reference LIKE ?
                OR lower(trim(reason)) = ?
                OR (? = 'lunch' AND source_reference LIKE ?)
              )
            """,
            (
                target.isoformat(),
                *delete_instructor_params,
                f"{DEFAULT_BREAK_SOURCE_PREFIX}:{break_kind}:%",
                labels[break_kind].lower(),
                break_kind,
                f"{DEFAULT_LUNCH_SOURCE_PREFIX}:%",
            ),
        ).rowcount
        _audit(
            conn,
            "default_break_deleted_for_all_instructors",
            details={
                "break_kind": break_kind,
                "target_date": target.isoformat(),
                "deleted_count": deleted,
                "instructor_count": len(instructor_ids),
            },
        )
    return jsonify({"success": True, "deleted_count": deleted})


def _slot_resource(conn, instructor_id, machine_id):
    row = conn.execute(
        """
        SELECT i.id AS instructor_id, i.name AS instructor_name, i.branch_id,
               m.id AS machine_id, m.machine_code, m.category AS machine_category
        FROM instructors i JOIN machines m ON m.id = ?
        WHERE i.id = ? AND i.is_active = 1 AND m.is_active = 1
          AND i.verification_status = 'verified' AND i.branch_id = m.branch_id
        """,
        (machine_id, instructor_id),
    ).fetchone()
    if not row:
        raise ValueError("Choose active staff and equipment from the same branch.")
    _require_branch_access(row["branch_id"])
    if current_user.role == "instructor" and instructor_id != current_user.instructor_id:
        abort(403)
    return row


def _require_booking_slot_management(instructor_id=None):
    """Allow administrators, or a permitted instructor acting only for self."""
    if current_user.role == "admin":
        return
    if (
        current_user.role != "instructor"
        or not current_user.has_permission("manage_own_booking_slots")
    ):
        abort(403)
    if (
        instructor_id is not None
        and int(instructor_id) != int(current_user.instructor_id or 0)
    ):
        abort(404)


@app.post("/api/calendar/booking-slots")
@role_required("admin", "instructor")
def api_calendar_create_booking_slot():
    payload = request.get_json(silent=True) or {}
    try:
        instructor_id = int(payload.get("instructor_id"))
        _require_booking_slot_management(instructor_id)
        machine_id = int(payload.get("machine_id"))
        target = _validate_booking_date(payload.get("target_date"), enforce_online_window=False)
        start_time, end_time, start_minutes, end_minutes = _busy_time_range(payload.get("start_time"), payload.get("end_time"))
        _validate_staff_day_range(start_minutes, end_minutes, "Booking slots")
        dates, repeat_rule = _repeat_dates(target, payload.get("repeat"), payload.get("repeat_count"))
        notes = str(payload.get("notes") or "").strip()[:500]
        series_id = secrets.token_urlsafe(12) if len(dates) > 1 else None
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            resource = _slot_resource(conn, instructor_id, machine_id)
            created = []
            for position, occurrence_date in enumerate(dates, start=1):
                slot_id = conn.execute(
                    """
                    INSERT INTO booking_slots
                        (instructor_id, machine_id, branch_id, target_date,
                         start_time, end_time, notes, series_id, repeat_rule,
                         series_position, series_count, created_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (instructor_id, machine_id, resource["branch_id"], occurrence_date.isoformat(),
                     start_time, end_time, notes or None, series_id, repeat_rule,
                     position, len(dates), current_user.id),
                ).lastrowid
                row = dict(conn.execute(
                    """SELECT s.*, i.name AS instructor_name, m.machine_code,
                              m.category AS machine_category
                       FROM booking_slots s JOIN instructors i ON i.id=s.instructor_id
                       JOIN machines m ON m.id=s.machine_id WHERE s.id=?""",
                    (slot_id,),
                ).fetchone())
                created.append(_calendar_slot_event(row))
            _audit(conn, "booking_slot_created", details={"created_count": len(created)})
        return jsonify({"success": True, "event": created[0], "events": created, "created_count": len(created)}), 201
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.patch("/api/calendar/booking-slots/<int:slot_id>")
@role_required("admin", "instructor")
def api_calendar_update_booking_slot(slot_id):
    payload = request.get_json(silent=True) or {}
    try:
        revision = int(payload.get("revision"))
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM booking_slots WHERE id=?", (slot_id,)).fetchone()
            if not existing:
                abort(404)
            _require_branch_access(existing["branch_id"])
            _require_booking_slot_management(existing["instructor_id"])
            if revision != existing["calendar_revision"]:
                return jsonify({"error": "This slot changed in another window. Refresh and try again."}), 409
            instructor_id = int(payload.get("instructor_id") or existing["instructor_id"])
            machine_id = int(payload.get("machine_id") or existing["machine_id"])
            target = _validate_booking_date(payload.get("target_date") or existing["target_date"], enforce_online_window=False)
            start_time, end_time, start_minutes, end_minutes = _busy_time_range(payload.get("start_time") or existing["start_time"], payload.get("end_time") or existing["end_time"])
            _validate_staff_day_range(start_minutes, end_minutes, "Booking slots")
            notes = str(payload.get("notes") if "notes" in payload else existing["notes"] or "").strip()[:500]
            resource = _slot_resource(conn, instructor_id, machine_id)
            cursor = conn.execute(
                """UPDATE booking_slots SET instructor_id=?, machine_id=?, branch_id=?,
                   target_date=?, start_time=?, end_time=?, notes=?,
                   calendar_revision=calendar_revision+1, updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND calendar_revision=?""",
                (instructor_id, machine_id, resource["branch_id"], target.isoformat(),
                 start_time, end_time, notes or None, slot_id, revision),
            )
            if not cursor.rowcount:
                return jsonify({"error": "This slot changed in another window. Refresh and try again."}), 409
            row = dict(conn.execute(
                """SELECT s.*, i.name AS instructor_name, m.machine_code,
                          m.category AS machine_category
                   FROM booking_slots s JOIN instructors i ON i.id=s.instructor_id
                   JOIN machines m ON m.id=s.machine_id WHERE s.id=?""", (slot_id,)
            ).fetchone())
            _audit(conn, "booking_slot_updated", details={"slot_id": slot_id})
        return jsonify({"success": True, "event": _calendar_slot_event(row)})
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/calendar/booking-slots/<int:slot_id>")
@role_required("admin", "instructor")
def api_calendar_delete_booking_slot(slot_id):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM booking_slots WHERE id=?", (slot_id,)).fetchone()
        if not row:
            abort(404)
        _require_branch_access(row["branch_id"])
        _require_booking_slot_management(row["instructor_id"])
        conn.execute("DELETE FROM booking_slots WHERE id=?", (slot_id,))
        _audit(conn, "booking_slot_deleted", details={"slot_id": slot_id})
    return jsonify({"success": True})


@app.route(
    "/api/calendar/booking-slots/<int:slot_id>/upcoming",
    methods=["GET", "DELETE"],
)
@role_required("admin", "instructor")
def api_calendar_delete_upcoming_booking_slots(slot_id):
    """Preview or delete only this booking slot from its date onward."""
    with get_db() as conn:
        if request.method == "DELETE":
            conn.execute("BEGIN IMMEDIATE")
        selected = conn.execute(
            """
            SELECT s.*, i.name AS instructor_name,
                   m.machine_code, m.category AS machine_category
            FROM booking_slots s
            JOIN instructors i ON i.id = s.instructor_id
            JOIN machines m ON m.id = s.machine_id
            WHERE s.id = ?
            """,
            (slot_id,),
        ).fetchone()
        if not selected:
            abort(404)
        _require_branch_access(selected["branch_id"])
        _require_booking_slot_management(selected["instructor_id"])

        # Slots created with Repeat have an explicit series id. Older imported
        # slots may not, so the fallback deliberately requires an exact match
        # on branch, instructor, equipment, visible time, and note. It cannot
        # select appointments, busy time, another instructor, or another
        # equipment slot.
        if selected["series_id"]:
            scope_clause = "series_id = ?"
            scope_params = (selected["series_id"],)
        else:
            scope_clause = (
                "machine_id = ? AND start_time = ? AND end_time = ? "
                "AND COALESCE(notes, '') = COALESCE(?, '')"
            )
            scope_params = (
                selected["machine_id"],
                selected["start_time"],
                selected["end_time"],
                selected["notes"],
            )

        rows = conn.execute(
            f"""
            SELECT id, target_date
            FROM booking_slots
            WHERE branch_id = ? AND instructor_id = ? AND target_date >= ?
              AND {scope_clause}
            ORDER BY target_date, start_time, id
            """,
            (
                selected["branch_id"],
                selected["instructor_id"],
                selected["target_date"],
                *scope_params,
            ),
        ).fetchall()
        machine_name = (
            selected["machine_code"]
            or selected["machine_category"]
            or "Booking slot"
        ).replace("-", " ")
        preview = {
            "count": len(rows),
            "instructor_id": selected["instructor_id"],
            "instructor_name": selected["instructor_name"],
            "machine_id": selected["machine_id"],
            "machine_name": machine_name,
            "from_date": selected["target_date"],
            "start_time": selected["start_time"],
            "end_time": selected["end_time"],
        }
        if request.method == "GET":
            return jsonify(preview)

        deleted = conn.execute(
            f"""
            DELETE FROM booking_slots
            WHERE branch_id = ? AND instructor_id = ? AND target_date >= ?
              AND {scope_clause}
            """,
            (
                selected["branch_id"],
                selected["instructor_id"],
                selected["target_date"],
                *scope_params,
            ),
        ).rowcount
        _audit(
            conn,
            "upcoming_booking_slots_deleted",
            details={
                "selected_slot_id": slot_id,
                "branch_id": selected["branch_id"],
                "instructor_id": selected["instructor_id"],
                "machine_id": selected["machine_id"],
                "series_id": selected["series_id"],
                "from_date": selected["target_date"],
                "start_time": selected["start_time"],
                "end_time": selected["end_time"],
                "deleted_count": deleted,
            },
        )
    return jsonify({"success": True, "deleted_count": deleted, **preview})


def _class_entries(value, count=1):
    text = str(value).strip() if type(value) in (str, int) else ""
    if not text:
        raise ValueError("Enter a class number or label.")
    if len(text) > 200 or not text.isprintable():
        raise ValueError("Enter a class number or label of up to 200 characters.")
    if text[0].isalpha():
        return [text] * count
    numbers = []
    for part in text.split(","):
        part = part.strip()
        if not re.fullmatch(r"[0-9]{1,4}", part) or not 1 <= int(part) <= 50:
            raise ValueError("Enter class numbers from 1 to 50 or a label like Extra Class.")
        numbers.append(int(part))
    if len(numbers) != len(set(numbers)):
        raise ValueError("Enter each class number only once.")
    numbers.sort()
    span = numbers[-1] - numbers[0] + 1
    if numbers[-1] + (count - 1) * span > 50:
        raise ValueError("The last class number in a repeat must be 50 or lower.")
    return [
        ",".join(str(number + offset * span) for number in numbers)
        for offset in range(count)
    ]


def _assert_unused_class_numbers(conn, student_id, machine_id, instructor_id, entries, exclude_booking_id=None):
    """Reject reused numeric classes for a client, equipment, and instructor."""
    if not student_id:
        return
    client_ids = sorted(set(_related_client_ids(conn, student_id)) | {student_id})
    placeholders = ",".join("?" for _ in client_ids)
    # SQLite callers hold BEGIN IMMEDIATE. Lock the client rows on PostgreSQL
    # so concurrent saves cannot both claim the same class number.
    if postgres_url():
        conn.execute(
            f"SELECT id FROM users WHERE id IN ({placeholders}) ORDER BY id FOR UPDATE",
            client_ids,
        ).fetchall()
    rows = conn.execute(
        f"""
        SELECT id, class_number, target_date FROM bookings
        WHERE student_user_id IN ({placeholders}) AND machine_id = ?
          AND instructor_id = ?
          AND validation_status NOT IN ('Cancelled', 'Rejected', 'No-show', 'Absent')
          AND id <> ?
        ORDER BY target_date, id
        """,
        (*client_ids, machine_id, instructor_id, exclude_booking_id or 0),
    ).fetchall()
    used = {}
    for row in rows:
        for part in str(row["class_number"] or "").split(","):
            if part.strip().isdigit():
                used.setdefault(int(part.strip()), row)
    for entry in entries:
        for part in str(entry or "").split(","):
            if not part.strip().isdigit():
                continue
            number = int(part.strip())
            if number in used:
                booking = used[number]
                raise ValueError(
                    f"Class No. {number} is already used for this client's equipment and instructor "
                    f"in booking #{booking['id']} on {booking['target_date']}. "
                    "Choose a different class number."
                )
            used[number] = {"id": "this repeat", "target_date": "this booking"}


@app.post("/api/calendar/appointments")
@permission_required("write_access")
def api_calendar_create_appointment():
    payload = request.get_json(silent=True) or {}
    try:
        note = str(payload.get("notes") or "").strip()[:500]
        if not note:
            raise ValueError("Appointment notes are required.")
        student_id = int(payload.get("student_id"))
        machine_id, instructor_id = _parse_resource_ids(
            payload.get("machine_id"), payload.get("instructor_id")
        )
        target = _validate_booking_date(
            payload.get("target_date"), enforce_online_window=False
        )
        start_time = str(payload.get("start_time") or "")
        start_minutes = _time_to_minutes(start_time)
        service_ids = _parse_service_ids(payload.get("service_ids"))
        requested_status = str(payload.get("status") or "Approved").strip()
        allowed_statuses = VISIBLE_BOOKING_STATUSES
        if requested_status not in allowed_statuses:
            raise ValueError("Choose a valid appointment status.")
        if current_user.role == "instructor" and requested_status not in VISIBLE_BOOKING_STATUSES:
            raise ValueError(
                "Choose Confirmed, Completed, Absent, or Running Late."
            )
        dates, repeat_rule = _repeat_dates(
            target, payload.get("repeat"), payload.get("repeat_count")
        )
        class_entries = _class_entries(payload.get("class_number"), len(dates))
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Book every service for an already-known person against the same
            # canonical record.  This also repairs the case where an older
            # formatted-phone import left duplicate client rows behind.
            student_id = _canonical_client_id(conn, student_id)
            _assert_client_booking_allowed(conn, student_id)
            _overwrite_client_from_booking_form(conn, student_id, payload)
            _assert_client_booking_allowed(conn, student_id)
            resource = _staff_booking_resources(
                conn, student_id, instructor_id, machine_id
            )
            if not str(resource["full_name"] or "").strip():
                raise ValueError("Client name is required.")
            services = _selected_services(
                conn,
                resource["branch_id"],
                service_ids,
                instructor_id=instructor_id,
                machine_id=machine_id,
                enforce_instructor_assignment=False,
            )
            if not services:
                raise ValueError("Choose at least one service.")
            service_duration = sum(
                int(service["duration_minutes"]) for service in services
            )
            requested_end = str(payload.get("end_time") or "")
            if requested_end:
                end_minutes = _time_to_minutes(requested_end)
                duration = end_minutes - start_minutes
            else:
                duration = service_duration
                end_minutes = start_minutes + duration
            if duration < 15 or duration > 480 or duration % 15:
                raise ValueError(
                    "Appointments must last 15 minutes to 8 hours in 15-minute steps."
                )
            _validate_staff_day_range(start_minutes, end_minutes, "Appointments")
            end_time = _minutes_to_time(end_minutes)
            # SQLite's BEGIN IMMEDIATE already serializes writers. PostgreSQL
            # needs a narrow instructor/day transaction lock so two agents
            # cannot both pass availability checks before either insert lands.
            for occurrence_date in dates:
                _lock_instructor_day(conn, instructor_id, occurrence_date)
            exact_matches = [
                _exact_active_appointment(
                    conn,
                    student_id,
                    instructor_id,
                    occurrence_date,
                    start_time,
                    end_time,
                    machine_id=machine_id,
                    class_number=class_number,
                    service_ids=service_ids,
                )
                for occurrence_date, class_number in zip(dates, class_entries)
            ]
            if any(exact_matches):
                if len(dates) == 1:
                    existing_row = _booking_rows(
                        conn, "b.id = ?", (exact_matches[0]["id"],)
                    )[0]
                    existing_event = _calendar_event(existing_row)
                    existing_event["service_ids"] = [
                        row["service_id"]
                        for row in conn.execute(
                            """
                            SELECT service_id FROM booking_services
                            WHERE booking_id = ? AND service_id IS NOT NULL
                            ORDER BY sort_order, id
                            """,
                            (exact_matches[0]["id"],),
                        ).fetchall()
                    ]
                    return jsonify(
                        {
                            "success": True,
                            "event": existing_event,
                            "events": [existing_event],
                            "created_count": 0,
                            "duplicate_prevented": True,
                        }
                    )
                raise ValueError(
                    "This repeated schedule includes an appointment that is already saved. "
                    "No duplicate appointments were created."
                )
            if requested_status != "No-show":
                _assert_unused_class_numbers(conn, student_id, machine_id, instructor_id, class_entries)
            allow_admin_past = (
                current_user.role == "admin"
                and payload.get("allow_past_appointment") is True
            )
            for occurrence_date in dates:
                _assert_active_appointment_not_past(
                    occurrence_date,
                    start_minutes,
                    requested_status,
                    action="created",
                    allow_admin_past=allow_admin_past,
                )
                if requested_status in ACTIVE_BOOKING_STATUSES:
                    _assert_appointment_outside_breaks(
                        conn,
                        instructor_id,
                        occurrence_date,
                        start_minutes,
                        end_minutes,
                    )
            # A2Z operates on the visible appointment range only. Private
            # padding was removed because it made visibly free slots fail.
            buffer_before = 0
            buffer_after = 0
            # An overlap is accepted only after the server first reports the
            # conflict and the authorised user explicitly confirms the retry.
            # Strict identity checks prevent strings such as "false" from
            # becoming truthy and silently bypassing availability validation.
            allow_double_booking = (
                payload.get("allow_double_booking") is True
                and payload.get("double_booking_confirmed") is True
                if current_user.role in {"admin", "booking_agent"}
                else False
            )
            if (
                buffer_before < 0
                or buffer_after < 0
                or buffer_before > 120
                or buffer_after > 120
                or buffer_before % 5
                or buffer_after % 5
            ):
                raise ValueError("Private padding must use 5-minute steps up to 2 hours.")
            if requested_status in ACTIVE_BOOKING_STATUSES and not allow_double_booking:
                for occurrence_date in dates:
                    slots = _available_slots(
                        conn,
                        resource["branch_id"],
                        machine_id,
                        instructor_id,
                        occurrence_date,
                        student_id,
                        duration,
                        buffer_before,
                        buffer_after,
                        require_student_assignment=False,
                        enforce_advance_notice=False,
                        respect_working_hours=False,
                    )
                    if {"start": start_time, "end": end_time} not in slots:
                        raise AppointmentConflictError(
                            f"{occurrence_date.isoformat()} at {start_time}: "
                            + _appointment_conflict_for_range(
                                conn,
                                target=occurrence_date,
                                start_time=start_time,
                                end_time=end_time,
                                student_id=student_id,
                                instructor_id=instructor_id,
                                machine_id=machine_id,
                            )
                        )
            service_name = ", ".join(service["name"] for service in services)
            price_cents = sum(int(service["price_cents"]) for service in services)
            series_id = secrets.token_urlsafe(12) if len(dates) > 1 else None
            created_rows = []
            for series_position, (occurrence_date, class_entry) in enumerate(
                zip(dates, class_entries), start=1
            ):
                cursor = conn.execute(
                    """
                    INSERT INTO bookings
                        (student_name, mobile_number, student_user_id, machine_id,
                         instructor_id, branch_id, target_date, start_time, end_time,
                         validation_status, notes, class_number, service_id, service_name,
                         service_price_cents, currency, buffer_before_minutes,
                         buffer_after_minutes, reviewed_by, reviewed_at,
                         cancelled_at, series_id, repeat_rule, series_position,
                         series_count, allow_double_booking, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, CURRENT_TIMESTAMP, ?, ?, ?, ?, ?,
                            ?, CURRENT_TIMESTAMP)
                    """,
                    (
                        resource["full_name"],
                        resource["phone"] or "",
                        student_id,
                        machine_id,
                        instructor_id,
                        resource["branch_id"],
                        occurrence_date.isoformat(),
                        start_time,
                        end_time,
                        requested_status,
                        note,
                        class_entry,
                        services[0]["id"],
                        service_name,
                        price_cents,
                        services[0]["currency"],
                        buffer_before,
                        buffer_after,
                        current_user.id,
                        (
                            datetime.now(timezone.utc).isoformat()
                            if requested_status == "Cancelled"
                            else None
                        ),
                        series_id,
                        repeat_rule,
                        series_position,
                        len(dates),
                        int(allow_double_booking),
                    ),
                )
                booking_id = cursor.lastrowid
                for position, service in enumerate(services):
                    conn.execute(
                        """
                        INSERT INTO booking_services
                            (booking_id, service_id, service_name, duration_minutes,
                             price_cents, currency, sort_order)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            booking_id,
                            service["id"],
                            service["name"],
                            service["duration_minutes"],
                            service["price_cents"],
                            service["currency"],
                            position,
                        ),
                    )
                _audit(
                    conn,
                    "booking_created_by_staff",
                    booking_id,
                    {
                        "target_date": occurrence_date.isoformat(),
                        "start_time": start_time,
                        "repeat_rule": repeat_rule,
                        "double_booking_override": allow_double_booking,
                    },
                )
                if requested_status == "Approved":
                    _queue_booking_notifications(
                        conn, booking_id, "appointment_approved"
                    )
                elif requested_status == "Rejected":
                    _queue_booking_notifications(
                        conn, booking_id, "appointment_rejected"
                    )
                elif requested_status == "Cancelled":
                    _queue_booking_notifications(
                        conn, booking_id, "appointment_cancelled"
                    )
                created_rows.append(_booking_rows(conn, "b.id = ?", (booking_id,))[0])
        created_events = [_calendar_event(row) for row in created_rows]
        for event in created_events:
            event["service_ids"] = service_ids
        return jsonify(
            {
                "success": True,
                "event": created_events[0],
                "events": created_events,
                "created_count": len(created_events),
            }
        ), 201
    except AppointmentConflictError as exc:
        return jsonify(
            {
                "error": str(exc),
                "conflict_type": "schedule",
                "can_override": current_user.role in {"admin", "booking_agent"},
            }
        ), 409
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except DATABASE_INTEGRITY_ERRORS:
        return jsonify({"error": "That time now conflicts with another appointment."}), 409


@app.patch("/api/calendar/appointments/<int:booking_id>")
@permission_required("write_access")
def api_calendar_reschedule_appointment(booking_id):
    payload = request.get_json(silent=True) or {}
    try:
        revision = int(payload.get("revision"))
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            booking = conn.execute(
                "SELECT * FROM bookings WHERE id = ?", (booking_id,)
            ).fetchone()
            if not booking:
                abort(404)
            _require_branch_access(booking["branch_id"])
            if (
                current_user.role == "instructor"
                and booking["instructor_id"] != current_user.instructor_id
            ):
                abort(404)
            _assert_past_appointment_edit_allowed(booking)
            if booking["calendar_revision"] != revision:
                return jsonify(
                    {
                        "error": "This appointment changed in another window. The calendar has been refreshed."
                    }
                ), 409
            target = _validate_booking_date(
                payload.get("target_date") or booking["target_date"],
                enforce_online_window=False,
            )
            start_time = str(payload.get("start_time") or booking["start_time"])
            start_minutes = _time_to_minutes(start_time)
            instructor_id = (
                current_user.instructor_id
                if current_user.role == "instructor"
                else int(payload.get("instructor_id") or booking["instructor_id"])
            )
            machine_id = int(payload.get("machine_id") or booking["machine_id"])
            student_id = int(payload.get("student_id") or booking["student_user_id"])
            student_id = _canonical_client_id(conn, student_id)
            _overwrite_client_from_booking_form(conn, student_id, payload)
            resource = _staff_booking_resources(
                conn,
                student_id,
                instructor_id,
                machine_id,
            )
            if "notes" in payload:
                if not str(resource["full_name"] or "").strip():
                    raise ValueError("Client name is required.")
                if not str(payload.get("notes") or "").strip():
                    raise ValueError("Appointment notes are required.")
            existing_service_ids = [
                row["service_id"]
                for row in conn.execute(
                    """
                    SELECT service_id FROM booking_services
                    WHERE booking_id = ? AND service_id IS NOT NULL
                    ORDER BY sort_order, id
                    """,
                    (booking_id,),
                ).fetchall()
            ]
            if not existing_service_ids and booking["service_id"]:
                existing_service_ids = [booking["service_id"]]
            service_ids = (
                _parse_service_ids(payload.get("service_ids"))
                if "service_ids" in payload
                else list(existing_service_ids)
            )
            services = _selected_services(
                conn,
                resource["branch_id"],
                service_ids,
                instructor_id=instructor_id,
                machine_id=machine_id,
                enforce_instructor_assignment=False,
            )
            if not services and "service_ids" in payload:
                raise ValueError("Choose at least one service.")
            requested_end = str(payload.get("end_time") or "")
            if requested_end:
                end_minutes = _time_to_minutes(requested_end)
                duration = end_minutes - start_minutes
            else:
                duration = _time_to_minutes(booking["end_time"]) - _time_to_minutes(
                    booking["start_time"]
                )
                end_minutes = start_minutes + duration
            if duration < 15 or duration > 480 or duration % 15:
                raise ValueError(
                    "Appointments must last 15 minutes to 8 hours in 15-minute steps."
                )
            _validate_staff_day_range(start_minutes, end_minutes, "Appointments")
            end_time = _minutes_to_time(end_minutes)
            next_status = str(
                payload.get("status") or booking["validation_status"]
            ).strip()
            allowed_statuses = VISIBLE_BOOKING_STATUSES
            if next_status not in allowed_statuses:
                raise ValueError("Choose a valid appointment status.")
            if current_user.role == "instructor" and next_status not in VISIBLE_BOOKING_STATUSES:
                raise ValueError(
                    "Choose Confirmed, Completed, Absent, or Running Late."
                )
            _assert_active_appointment_not_past(
                target,
                start_minutes,
                next_status,
                action="moved",
                allow_admin_past=(
                    current_user.role == "admin"
                    and payload.get("allow_past_appointment") is True
                ),
            )
            if next_status in ACTIVE_BOOKING_STATUSES:
                _assert_appointment_outside_breaks(
                    conn,
                    instructor_id,
                    target,
                    start_minutes,
                    end_minutes,
                )
            # Availability is based only on the visible appointment range.
            next_buffer_before = 0
            next_buffer_after = 0
            allow_double_booking = (
                payload.get("allow_double_booking") is True
                and payload.get("double_booking_confirmed") is True
                if current_user.role in {"admin", "booking_agent"}
                else bool(booking["allow_double_booking"])
            )
            if (
                next_buffer_before < 0
                or next_buffer_after < 0
                or next_buffer_before > 120
                or next_buffer_after > 120
                or next_buffer_before % 5
                or next_buffer_after % 5
            ):
                raise ValueError("Private padding must use 5-minute steps up to 2 hours.")
            if next_status in ACTIVE_BOOKING_STATUSES and not allow_double_booking:
                slots = _available_slots(
                    conn,
                    resource["branch_id"],
                    machine_id,
                    instructor_id,
                    target,
                    student_id,
                    duration,
                    next_buffer_before,
                    next_buffer_after,
                    booking_id,
                    require_student_assignment=False,
                    enforce_advance_notice=False,
                    respect_working_hours=False,
                )
                if {"start": start_time, "end": end_time} not in slots:
                    raise AppointmentConflictError(
                        _appointment_conflict_for_range(
                            conn,
                            target=target,
                            start_time=start_time,
                            end_time=end_time,
                            student_id=student_id,
                            instructor_id=instructor_id,
                            machine_id=machine_id,
                            exclude_booking_id=booking_id,
                        )
                    )
            if services:
                primary_service_id = services[0]["id"]
                service_name = ", ".join(service["name"] for service in services)
                price_cents = sum(int(service["price_cents"]) for service in services)
                currency = services[0]["currency"]
            else:
                primary_service_id = booking["service_id"]
                service_name = booking["service_name"]
                price_cents = int(booking["service_price_cents"] or 0)
                currency = booking["currency"] or "INR"
            notes = (
                str(payload.get("notes") or "").strip()[:500]
                if "notes" in payload
                else booking["notes"]
            )
            class_number = (
                _class_entries(payload["class_number"])[0]
                if "class_number" in payload
                else booking["class_number"]
            )
            if next_status not in {"Cancelled", "Rejected", "No-show", "Absent"} and (
                class_number != booking["class_number"]
                or student_id != booking["student_user_id"]
                or machine_id != booking["machine_id"]
                or instructor_id != booking["instructor_id"]
                or booking["validation_status"] in {"Cancelled", "Rejected", "No-show", "Absent"}
            ):
                _assert_unused_class_numbers(
                    conn, student_id, machine_id, instructor_id, [class_number], booking_id
                )
            old_values = {
                "date": booking["target_date"],
                "start": booking["start_time"],
                "end": booking["end_time"],
                "instructor_id": booking["instructor_id"],
                "machine_id": booking["machine_id"],
                "student_user_id": booking["student_user_id"],
                "status": booking["validation_status"],
                "service_ids": existing_service_ids,
            }
            cursor = conn.execute(
                """
                UPDATE bookings
                SET target_date = ?, start_time = ?, end_time = ?,
                    instructor_id = ?, machine_id = ?, branch_id = ?,
                    student_user_id = ?, student_name = ?, mobile_number = ?,
                    validation_status = ?, notes = ?, class_number = ?, service_id = ?,
                    service_name = ?, service_price_cents = ?, currency = ?,
                    buffer_before_minutes = ?, buffer_after_minutes = ?,
                    allow_double_booking = ?,
                    cancelled_at = ?,
                    calendar_revision = calendar_revision + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND calendar_revision = ?
                """,
                (
                    target.isoformat(),
                    start_time,
                    end_time,
                    instructor_id,
                    machine_id,
                    resource["branch_id"],
                    student_id,
                    resource["full_name"],
                    resource["phone"] or "",
                    next_status,
                    notes or None,
                    class_number,
                    primary_service_id,
                    service_name,
                    price_cents,
                    currency,
                    next_buffer_before,
                    next_buffer_after,
                    int(allow_double_booking),
                    (
                        datetime.now(timezone.utc).isoformat()
                        if next_status == "Cancelled"
                        else None
                    ),
                    booking_id,
                    revision,
                ),
            )
            if not cursor.rowcount:
                return jsonify({"error": "This appointment changed in another window."}), 409
            conn.execute("DELETE FROM booking_services WHERE booking_id = ?", (booking_id,))
            for position, service in enumerate(services):
                conn.execute(
                    """
                    INSERT INTO booking_services
                        (booking_id, service_id, service_name, duration_minutes,
                         price_cents, currency, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        booking_id,
                        service["id"],
                        service["name"],
                        service["duration_minutes"],
                        service["price_cents"],
                        service["currency"],
                        position,
                    ),
                )
            _audit(
                conn,
                "booking_updated_by_staff",
                booking_id,
                {
                    "old": old_values,
                    "new": {
                        "date": target.isoformat(),
                        "start": start_time,
                        "end": end_time,
                        "instructor_id": instructor_id,
                        "machine_id": machine_id,
                        "student_user_id": student_id,
                        "status": next_status,
                        "service_ids": service_ids,
                        "double_booking_override": allow_double_booking,
                    },
                },
            )
            client_visible_changed = any(
                (
                    old_values["date"] != target.isoformat(),
                    old_values["start"] != start_time,
                    old_values["end"] != end_time,
                    old_values["instructor_id"] != instructor_id,
                    old_values["machine_id"] != machine_id,
                    old_values["student_user_id"] != student_id,
                    old_values["service_ids"] != service_ids,
                )
            )
            if next_status == "Cancelled":
                _queue_booking_notifications(
                    conn, booking_id, "appointment_cancelled"
                )
            elif next_status == "Approved":
                if old_values["status"] != "Approved":
                    _queue_booking_notifications(
                        conn, booking_id, "appointment_approved"
                    )
                elif client_visible_changed:
                    _queue_booking_notifications(
                        conn, booking_id, "appointment_rescheduled"
                    )
            elif next_status == "Rejected":
                if old_values["status"] != "Rejected":
                    _queue_booking_notifications(
                        conn, booking_id, "appointment_rejected"
                    )
            elif (
                next_status in {"Completed", "No-show"}
                or old_values["status"] == "Approved"
            ):
                _cancel_queued_booking_notifications(conn, booking_id)
            row = _booking_rows(conn, "b.id = ?", (booking_id,))[0]
        event = _calendar_event(row)
        event["service_ids"] = service_ids
        return jsonify({"success": True, "event": event})
    except AppointmentConflictError as exc:
        return jsonify(
            {
                "error": str(exc),
                "conflict_type": "schedule",
                "can_override": current_user.role in {"admin", "booking_agent"},
            }
        ), 409
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except DATABASE_INTEGRITY_ERRORS:
        return jsonify({"error": "That time now conflicts with another appointment."}), 409


@app.delete("/api/calendar/appointments/<int:booking_id>")
@permission_required("write_access")
def api_calendar_cancel_appointment(booking_id):
    payload = request.get_json(silent=True) or {}
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        booking = conn.execute(
            "SELECT * FROM bookings WHERE id = ?", (booking_id,)
        ).fetchone()
        if not booking:
            abort(404)
        _require_branch_access(booking["branch_id"])
        if (
            current_user.role == "instructor"
            and booking["instructor_id"] != current_user.instructor_id
        ):
            abort(404)
        _assert_past_appointment_edit_allowed(booking)
        if payload.get("revision") is not None:
            try:
                supplied_revision = int(payload["revision"])
            except (TypeError, ValueError):
                return jsonify({"error": "Refresh the calendar and try again."}), 400
            if supplied_revision != booking["calendar_revision"]:
                return jsonify(
                    {
                        "error": "This appointment changed in another window. The calendar has been refreshed."
                    }
                ), 409
        if booking["validation_status"] not in ACTIVE_BOOKING_STATUSES:
            return jsonify({"error": "This appointment is already closed."}), 409
        conn.execute(
            """
            UPDATE bookings
            SET validation_status = 'Cancelled',
                cancelled_at = CURRENT_TIMESTAMP,
                calendar_revision = calendar_revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (booking_id,),
        )
        _audit(conn, "booking_cancelled", booking_id)
        _queue_booking_notifications(conn, booking_id, "appointment_cancelled")
        row = _booking_rows(conn, "b.id = ?", (booking_id,))[0]
    return jsonify({"success": True, "event": _calendar_event(row)})


@app.delete("/api/calendar/appointments/<int:booking_id>/permanent")
@role_required("admin", "booking_agent")
def api_calendar_delete_appointment(booking_id):
    payload = request.get_json(silent=True) or {}
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        booking = conn.execute(
            """SELECT id, branch_id, target_date, start_time, end_time,
                      student_user_id, student_name, instructor_id, machine_id,
                      validation_status, calendar_revision
               FROM bookings WHERE id = ?""",
            (booking_id,),
        ).fetchone()
        if not booking:
            abort(404)
        _require_branch_access(booking["branch_id"])
        _assert_past_appointment_edit_allowed(booking)
        if payload.get("revision") is not None:
            try:
                supplied_revision = int(payload["revision"])
            except (TypeError, ValueError):
                return jsonify({"error": "Refresh the calendar and try again."}), 400
            if supplied_revision != booking["calendar_revision"]:
                return jsonify(
                    {"error": "This appointment changed in another window. Refresh and try again."}
                ), 409
        snapshot = dict(booking)
        _audit(
            conn,
            "appointment_permanent_delete_requested",
            booking_id,
            {"booking": snapshot, "deleted_by_role": current_user.role},
        )
        # Keep the original activity records even after the appointment row is
        # removed. Their JSON details remain available in the audit export.
        conn.execute(
            "UPDATE audit_events SET booking_id = NULL WHERE booking_id = ?",
            (booking_id,),
        )
        conn.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
        _audit(
            conn,
            "appointment_permanently_deleted",
            details={
                "booking_id": booking_id,
                "booking": snapshot,
                "deleted_by_role": current_user.role,
            },
        )
    return jsonify({"success": True})


@app.route(
    "/api/calendar/appointments/<int:booking_id>/client-upcoming",
    methods=["GET", "DELETE"],
)
@role_required("admin", "booking_agent")
def api_calendar_delete_client_upcoming_appointments(booking_id):
    """Preview or delete active client bookings from the selected booking onward."""
    with get_db() as conn:
        if request.method == "DELETE":
            conn.execute("BEGIN IMMEDIATE")
        selected = conn.execute(
            """
            SELECT id, branch_id, student_user_id, student_name, target_date
            FROM bookings WHERE id = ?
            """,
            (booking_id,),
        ).fetchone()
        if not selected:
            abort(404)
        _require_branch_access(selected["branch_id"])
        if not selected["student_user_id"]:
            return jsonify(
                {"error": "This appointment is not linked to a client record."}
            ), 409

        status_placeholders = ",".join("?" for _ in ACTIVE_BOOKING_STATUSES)
        rows = conn.execute(
            f"""
            SELECT id FROM bookings
            WHERE branch_id = ? AND student_user_id = ? AND target_date >= ?
              AND validation_status IN ({status_placeholders})
            ORDER BY target_date, start_time, id
            """,
            (
                selected["branch_id"],
                selected["student_user_id"],
                selected["target_date"],
                *ACTIVE_BOOKING_STATUSES,
            ),
        ).fetchall()
        booking_ids = [int(row["id"]) for row in rows]
        result = {
            "success": True,
            "client_id": selected["student_user_id"],
            "client_name": selected["student_name"],
            "from_date": selected["target_date"],
            "count": len(booking_ids),
        }
        if request.method == "GET" or not booking_ids:
            return jsonify(result)

        placeholders = ",".join("?" for _ in booking_ids)
        conn.execute(
            f"UPDATE audit_events SET booking_id = NULL WHERE booking_id IN ({placeholders})",
            booking_ids,
        )
        conn.execute(
            f"DELETE FROM bookings WHERE id IN ({placeholders})",
            booking_ids,
        )
        _audit(
            conn,
            "client_upcoming_appointments_deleted",
            details={
                "client_id": selected["student_user_id"],
                "client_name": selected["student_name"],
                "branch_id": selected["branch_id"],
                "from_date": selected["target_date"],
                "deleted_count": len(booking_ids),
                "selected_booking_id": booking_id,
                "deleted_booking_ids": booking_ids,
                "deleted_by_role": current_user.role,
            },
        )
        result["deleted_count"] = len(booking_ids)
        return jsonify(result)


@app.patch("/api/calendar/appointments/<int:booking_id>/instructor-status")
@role_required("instructor")
def api_calendar_instructor_status(booking_id):
    """Allow instructors to update status, mark, and class number on their appointments."""
    payload = request.get_json(silent=True) or {}
    next_status = str(payload.get("status") or "").strip()
    if next_status not in VISIBLE_BOOKING_STATUSES:
        return jsonify(
            {"error": "Choose Confirmed, Completed, Absent, or Running Late."}
        ), 400
    try:
        revision = int(payload.get("revision"))
    except (TypeError, ValueError):
        return jsonify({"error": "Refresh the calendar and try again."}), 400
    mark = payload.get("mark")
    if next_status == "Completed" and (type(mark) is not int or not 1 <= mark <= 10):
        return jsonify({"error": "Choose a whole-number mark from 1 to 10."}), 400
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        booking = conn.execute(
            """
            SELECT b.*
            FROM bookings b
            WHERE b.id = ? AND b.instructor_id = ?
            """,
            (booking_id, current_user.instructor_id),
        ).fetchone()
        if not booking:
            abort(404)
        # Instructor updates are part of the appointment's historical record.
        # It must remain available after the appointment date and when an old
        # client has since been deactivated. Other past-booking edits remain
        # administrator-only through the normal appointment update endpoint.
        if booking["validation_status"] in {"Cancelled", "Rejected"}:
            return jsonify({"error": "This appointment is already closed."}), 409
        if revision != booking["calendar_revision"]:
            return jsonify(
                {"error": "This appointment changed in another window. Refresh and try again."}
            ), 409
        class_number = booking["class_number"]
        if "class_number" in payload:
            try:
                class_number = _class_entries(payload["class_number"])[0]
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
        if next_status != "No-show" and (
            class_number != booking["class_number"]
            or booking["validation_status"] in {"No-show", "Absent"}
        ):
            try:
                _assert_unused_class_numbers(
                    conn, booking["student_user_id"], booking["machine_id"], booking["instructor_id"],
                    [class_number], booking_id,
                )
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
        if next_status != "Completed":
            mark = None if next_status == "No-show" else booking["instructor_mark"]
        updated = conn.execute(
            """
            UPDATE bookings
            SET validation_status = ?, reviewed_by = ?, instructor_mark = ?,
                class_number = ?, reviewed_at = CURRENT_TIMESTAMP,
                calendar_revision = calendar_revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND calendar_revision = ?
            """,
            (next_status, current_user.id, mark, class_number, booking_id, revision),
        )
        if not updated.rowcount:
            return jsonify({"error": "This appointment changed in another window. Refresh and try again."}), 409
        details = {"status": next_status, "mark": mark}
        if class_number != booking["class_number"]:
            details["class_number"] = class_number
        _audit(conn, "instructor_status_updated", booking_id, details)
        row = _booking_rows(conn, "b.id = ?", (booking_id,))[0]
    return jsonify({"success": True, "event": _calendar_event(row)})


@app.patch("/api/calendar/appointments/<int:booking_id>/admin-complete-cancelled")
@role_required("admin")
def api_calendar_admin_complete_cancelled(booking_id):
    """Correct one cancelled booking without changing its ownership."""
    payload = request.get_json(silent=True) or {}
    try:
        revision = int(payload.get("revision"))
    except (TypeError, ValueError):
        return jsonify({"error": "Refresh the calendar and try again."}), 400

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        booking = conn.execute(
            "SELECT * FROM bookings WHERE id = ?", (booking_id,)
        ).fetchone()
        if not booking:
            abort(404)
        _require_branch_access(booking["branch_id"])
        if booking["validation_status"] != "Cancelled":
            return jsonify(
                {"error": "Only a cancelled appointment can be changed to completed."}
            ), 409
        if revision != booking["calendar_revision"]:
            return jsonify(
                {"error": "This appointment changed in another window. Refresh and try again."}
            ), 409

        try:
            _assert_unused_class_numbers(
                conn, booking["student_user_id"], booking["machine_id"], booking["instructor_id"],
                [booking["class_number"]], booking_id,
            )
        except ValueError as error:
            return jsonify({"error": str(error)}), 400

        cursor = conn.execute(
            """
            UPDATE bookings
            SET validation_status = 'Completed', cancelled_at = NULL,
                reviewed_by = ?, reviewed_at = CURRENT_TIMESTAMP,
                attendance_recorded_by = ?,
                attendance_recorded_at = CURRENT_TIMESTAMP,
                calendar_revision = calendar_revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND calendar_revision = ?
              AND validation_status = 'Cancelled'
            """,
            (current_user.id, current_user.id, booking_id, revision),
        )
        if not cursor.rowcount:
            return jsonify(
                {"error": "This appointment changed in another window. Refresh and try again."}
            ), 409
        _cancel_queued_booking_notifications(conn, booking_id)
        _audit(
            conn,
            "cancelled_booking_completed_by_admin",
            booking_id,
            {
                "old_status": "Cancelled",
                "new_status": "Completed",
                "instructor_id": booking["instructor_id"],
                "branch_id": booking["branch_id"],
                "target_date": booking["target_date"],
                "start_time": booking["start_time"],
                "end_time": booking["end_time"],
            },
        )
        row = _booking_rows(conn, "b.id = ?", (booking_id,))[0]
    return jsonify({"success": True, "event": _calendar_event(row)})


@app.get("/instructor/dashboard")
@role_required("instructor")
def instructor_dashboard():
    if not current_user.instructor_id:
        abort(403)
    today = datetime.now(IST).date()
    current_time = datetime.now(IST).strftime("%H:%M")
    history_start = today - timedelta(days=30)
    week_end = today + timedelta(days=7)
    with get_db() as conn:
        pending_bookings = _booking_rows(
            conn,
            "b.instructor_id = ? AND b.validation_status = 'Pending' AND b.target_date >= ?",
            (current_user.instructor_id, today.isoformat()),
        )
        schedule_bookings = _booking_rows(
            conn,
            "b.instructor_id = ? AND b.validation_status = 'Approved' "
            "AND b.target_date BETWEEN ? AND ?",
            (current_user.instructor_id, history_start.isoformat(), week_end.isoformat()),
        )
        stats = {
            "pending": len(pending_bookings),
            "today": sum(1 for booking in schedule_bookings if booking["target_date"] == today.isoformat()),
            "this_week": sum(
                1 for booking in schedule_bookings if booking["target_date"] >= today.isoformat()
            ),
            "attendance_due": sum(
                1
                for booking in schedule_bookings
                if booking["target_date"] < today.isoformat()
                or (
                    booking["target_date"] == today.isoformat()
                    and booking["end_time"] <= current_time
                )
            ),
        }
        assigned_students = _assigned_students(conn, current_user.instructor_id)
        instructor_profile = conn.execute(
            "SELECT * FROM instructors WHERE id = ?", (current_user.instructor_id,)
        ).fetchone()
    return render_template(
        "instructor_dashboard.html",
        pending_bookings=pending_bookings,
        schedule_bookings=schedule_bookings,
        assigned_students=assigned_students[:5],
        assigned_student_count=len(assigned_students),
        instructor_profile=dict(instructor_profile) if instructor_profile else None,
        stats=stats,
        today=today.isoformat(),
        current_time=current_time,
    )


def _assigned_students(conn, instructor_id):
    today = datetime.now(IST).date().isoformat()
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT u.id, u.full_name, u.email, u.phone, u.branch_id,
                   br.name AS branch_name, a.id AS assignment_id, a.assigned_at,
                   sum(CASE WHEN b.validation_status = 'Pending' THEN 1 ELSE 0 END)
                       AS pending_count,
                   sum(CASE WHEN b.validation_status = 'Approved' AND b.target_date >= ?
                            THEN 1 ELSE 0 END) AS approved_count,
                   min(CASE WHEN b.validation_status = 'Approved' AND b.target_date >= ?
                            THEN b.target_date || ' ' || b.start_time END) AS next_session
            FROM student_instructor_assignments a
            JOIN users u ON u.id = a.student_user_id
            LEFT JOIN branches br ON br.id = u.branch_id
            LEFT JOIN bookings b ON b.student_user_id = u.id
                                AND b.instructor_id = a.instructor_id
            WHERE a.instructor_id = ? AND a.is_active = 1 AND u.is_active = 1
            GROUP BY u.id, a.id
            ORDER BY next_session IS NULL, next_session, lower(u.full_name)
            """,
            (today, today, instructor_id),
        ).fetchall()
    ]


@app.get("/instructor/students")
@role_required("instructor")
def instructor_students():
    if not current_user.instructor_id:
        abort(403)
    query = " ".join((request.args.get("q") or "").split()).lower()[:100]
    with get_db() as conn:
        assigned_students = _assigned_students(conn, current_user.instructor_id)
    if query:
        assigned_students = [
            student
            for student in assigned_students
            if query in (student["full_name"] or "").lower()
            or query in (student["email"] or "").lower()
        ]
    return render_template(
        "instructor_students.html", assigned_students=assigned_students, search_query=query
    )


def _create_client_record(conn, payload):
    full_name = _validate_full_name(payload.get("full_name"))
    contacts = _client_contact_values(payload)
    if not contacts["email"] and not contacts["phone"]:
        raise ValueError("Enter at least one email address or phone number.")

    raw_branch_id = payload.get("branch_id") or current_user.branch_id
    branch_id = _validate_branch(conn, raw_branch_id)
    if current_user.role == "instructor" and branch_id != current_user.branch_id:
        abort(403)

    duplicate = _matching_contact_record(
        conn,
        emails=(contacts["email"], contacts["secondary_email"]),
        phones=(contacts["phone"], contacts["secondary_phone"]),
        branch_id=branch_id,
    )
    if duplicate:
        raise DuplicateClientError(duplicate)

    profile_payload = dict(payload)
    if not profile_payload.get("preferred_channel"):
        profile_payload["preferred_channel"] = (
            "email" if contacts["email"] else "sms"
        )
    profile = _client_profile_values(profile_payload)

    for _attempt in range(10):
        username = f"client-{secrets.token_hex(8)}"
        if not conn.execute(
            "SELECT 1 FROM users WHERE lower(username) = lower(?)", (username,)
        ).fetchone():
            break
    else:
        raise RuntimeError("A unique internal client reference could not be created.")

    user_id = conn.execute(
        """
        INSERT INTO users
            (username, password_hash, role, full_name, email, phone, branch_id,
             is_active, login_enabled, must_change_password)
        VALUES (?, ?, 'student', ?, ?, ?, ?, 1, 0, 0)
        """,
        (
            username,
            generate_password_hash(secrets.token_urlsafe(32)),
            full_name,
            contacts["email"],
            contacts["phone"],
            branch_id,
        ),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO client_profiles
            (user_id, admission_number, secondary_phone, secondary_email, birthday, gender,
             zip_code, city, street, internal_notes, tags, reminders_enabled,
             preferred_channel, updated_by, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (
            user_id,
            profile["admission_number"],
            contacts["secondary_phone"],
            contacts["secondary_email"],
            profile["birthday"],
            profile["gender"],
            profile["zip_code"],
            profile["city"],
            profile["street"],
            profile["internal_notes"],
            profile["tags"],
            profile["reminders_enabled"],
            profile["preferred_channel"],
            current_user.id,
        ),
    )
    if current_user.role == "instructor":
        conn.execute(
            """
            INSERT INTO student_instructor_assignments
                (student_user_id, instructor_id, assigned_by)
            VALUES (?, ?, ?)
            ON CONFLICT(student_user_id, instructor_id) DO UPDATE SET
                is_active = 1, ended_at = NULL, assigned_by = excluded.assigned_by
            """,
            (user_id, current_user.instructor_id, current_user.id),
        )
    _audit(
        conn,
        "client_created",
        details={"client_id": user_id, "branch_id": branch_id},
    )
    return {
        "id": user_id,
        "full_name": full_name,
        "email": contacts["email"] or "",
        "phone": contacts["phone"] or "",
        "branch_id": branch_id,
        "login_enabled": False,
    }


@app.post("/api/calendar/clients")
@permission_required("client_database", "write_access")
def api_calendar_create_client():
    payload = request.get_json(silent=True) if request.is_json else request.form
    payload = payload or {}
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            client_record = _create_client_record(conn, payload)
        return jsonify({"success": True, "client": client_record}), 201
    except DuplicateClientError as exc:
        existing_client = None
        if exc.client_id:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT id, full_name, COALESCE(email, '') AS email, COALESCE(phone, '') AS phone, branch_id FROM users WHERE id = ? AND role = 'student'",
                    (exc.client_id,),
                ).fetchone()
                existing_client = dict(row) if row else None
        return jsonify(
            {
                "error": str(exc),
                "existing_client_id": exc.client_id,
                "existing_client": existing_client,
            }
        ), 409
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/calendar/clients/search")
@permission_required("client_database")
def api_calendar_search_clients():
    query = " ".join((request.args.get("q") or "").split())[:100]
    if len(query) < 2:
        return jsonify({"clients": []})
    pattern = f"%{query}%"
    phone_query = _phone_digits(query)
    match_clause = """(lower(COALESCE(u.full_name, '')) LIKE lower(?)
        OR lower(COALESCE(cp.admission_number, '')) LIKE lower(?)
        OR lower(COALESCE(u.email, '')) LIKE lower(?)
        OR COALESCE(u.phone, '') LIKE ?"""
    params = [pattern, pattern, pattern, pattern]
    if phone_query:
        match_clause += " OR REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(u.phone, ''), ' ', ''), '-', ''), '(', ''), ')', ''), '+', '') LIKE ?"
        params.append(f"%{phone_query}%")
    match_clause += ")"
    clauses = ["u.role = 'student'", "u.is_active = 1", match_clause]
    if _portal_branch_id() is not None:
        clauses.append("u.branch_id = ?")
        params.append(_portal_branch_id())
    clients = []
    emitted_client_ids = set()
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT u.id, u.full_name, COALESCE(u.email, '') AS email,
                   COALESCE(u.phone, '') AS phone, u.branch_id,
                   COALESCE(cp.admission_number, '') AS admission_number
            FROM users u
            LEFT JOIN client_profiles cp ON cp.user_id = u.id
            WHERE {' AND '.join(clauses)}
            ORDER BY CASE WHEN lower(u.full_name) = lower(?) THEN 0 ELSE 1 END,
                     lower(u.full_name)
            LIMIT 10
            """,
            (*params, query),
        ).fetchall()
        for row in rows:
            record = dict(row)
            if request.args.get("driving_test") == "1":
                related_ids = _driving_test_related_client_ids(conn, record["id"])
                canonical_id = min(related_ids) if related_ids else record["id"]
            else:
                canonical_id = _canonical_client_id(conn, record["id"])
            if canonical_id in emitted_client_ids:
                continue
            if canonical_id != record["id"]:
                canonical = conn.execute(
                    """
                    SELECT u.id, u.full_name, COALESCE(u.email, '') AS email,
                           COALESCE(u.phone, '') AS phone, u.branch_id,
                           COALESCE(cp.admission_number, '') AS admission_number
                    FROM users u
                    LEFT JOIN client_profiles cp ON cp.user_id = u.id
                    WHERE u.id = ? AND u.role = 'student'
                    """,
                    (canonical_id,),
                ).fetchone()
                if canonical:
                    record = dict(canonical)
            emitted_client_ids.add(canonical_id)
            record["full_name"], record["admission_number"] = _booking_client_identity_fields(
                record.get("full_name"), record.get("admission_number")
            )
            record.update(_client_absence_summary(conn, canonical_id))
            record.update(_client_booking_block_status(conn, canonical_id))
            if not current_user.has_permission("contact_details"):
                phone = record.get("phone") or ""
                email = record.get("email") or ""
                record["phone"] = ("•" * max(0, len(phone) - 3)) + phone[-3:] if phone else ""
                if email and "@" in email:
                    local, domain = email.split("@", 1)
                    record["email"] = (local[:1] + "•••@" + domain) if local else "•••@" + domain
            clients.append(record)
    return jsonify({"clients": clients})


@app.get("/clients/new")
@permission_required("client_database", "write_access")
def client_new():
    with get_db() as conn:
        if current_user.is_super_admin:
            branches = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, name FROM branches WHERE is_active = 1 ORDER BY name"
                ).fetchall()
            ]
        else:
            row = conn.execute(
                "SELECT id, name FROM branches WHERE id = ? AND is_active = 1",
                (current_user.branch_id,),
            ).fetchone()
            branches = [dict(row)] if row else []
    return render_template("client_new.html", branches=branches)


@app.post("/clients")
@permission_required("client_database", "write_access")
def client_create():
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            client_record = _create_client_record(conn, request.form)
        flash("Client record created.", "success")
        return redirect(url_for("client_detail", client_id=client_record["id"]))
    except DuplicateClientError as exc:
        flash(str(exc), "warning")
        if exc.client_id:
            return redirect(url_for("client_detail", client_id=exc.client_id))
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("clients_directory"))


def _client_access_row(conn, client_id):
    if current_user.role in {"admin", "booking_agent"}:
        branch_clause = ""
        params = [client_id]
        if _portal_branch_id() is not None:
            branch_clause = " AND u.branch_id = ?"
            params.append(_portal_branch_id())
        row = conn.execute(
            f"""
            SELECT u.*, br.name AS branch_name,
                   cp.admission_number,
                   cp.secondary_phone, cp.secondary_email, cp.birthday,
                   cp.gender, cp.zip_code, cp.city, cp.street,
                   cp.internal_notes, cp.tags,
                   COALESCE(cp.reminders_enabled, 1) AS reminders_enabled,
                   COALESCE(cp.preferred_channel, br.reminder_channel, 'email')
                       AS preferred_channel
            FROM users u
            LEFT JOIN branches br ON br.id = u.branch_id
            LEFT JOIN client_profiles cp ON cp.user_id = u.id
            WHERE u.id = ? AND u.role = 'student' {branch_clause}
            """,
            params,
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT u.*, br.name AS branch_name,
                   cp.admission_number,
                   cp.secondary_phone, cp.secondary_email, cp.birthday,
                   cp.gender, cp.zip_code, cp.city, cp.street,
                   cp.internal_notes, cp.tags,
                   COALESCE(cp.reminders_enabled, 1) AS reminders_enabled,
                       COALESCE(cp.preferred_channel, br.reminder_channel, 'email')
                           AS preferred_channel
            FROM users u
            LEFT JOIN branches br ON br.id = u.branch_id
            LEFT JOIN client_profiles cp ON cp.user_id = u.id
            WHERE u.id = ? AND u.role = 'student' AND u.is_active = 1
              AND (
                EXISTS (
                    SELECT 1 FROM student_instructor_assignments a
                    WHERE a.student_user_id = u.id AND a.instructor_id = ?
                      AND a.is_active = 1
                )
                OR EXISTS (
                    SELECT 1 FROM bookings b
                    WHERE b.student_user_id = u.id AND b.instructor_id = ?
                )
              )
            """,
            (client_id, current_user.instructor_id, current_user.instructor_id),
        ).fetchone()
    return row


@app.get("/api/calendar/clients/<int:client_id>/equipment/<int:machine_id>/upcoming")
@permission_required("client_database")
def api_calendar_client_equipment_upcoming(client_id, machine_id):
    now = datetime.now(IST)
    today = now.date().isoformat()
    with get_db() as conn:
        if not _client_access_row(conn, client_id):
            abort(404)
        client_ids = _related_client_ids(conn, client_id) or [client_id]
        client_placeholders = ",".join("?" for _ in client_ids)
        status_placeholders = ",".join("?" for _ in ACTIVE_BOOKING_STATUSES)
        clauses = [
            f"b.student_user_id IN ({client_placeholders})",
            "b.machine_id = ?",
            f"b.validation_status IN ({status_placeholders})",
            "(b.target_date > ? OR (b.target_date = ? AND b.end_time > ?))",
        ]
        params = [*client_ids, machine_id, *ACTIVE_BOOKING_STATUSES,
                  today, today, now.strftime("%H:%M")]
        branch_id = _portal_branch_id()
        if branch_id is not None:
            clauses.append("b.branch_id = ?")
            params.append(branch_id)
        rows = conn.execute(
            f"""
            SELECT b.target_date AS date, b.start_time, b.end_time, b.class_number,
                   m.machine_code, m.category AS equipment_category
            FROM bookings b JOIN machines m ON m.id = b.machine_id
            WHERE {' AND '.join(clauses)}
            ORDER BY b.target_date, b.start_time, b.id
            """,
            tuple(params),
        ).fetchall()
    return jsonify({"appointments": [dict(row) for row in rows]})


@app.get("/clients")
@permission_required("client_database")
def clients_directory():
    query = " ".join((request.args.get("q") or "").split())[:100]
    params = []
    clauses = ["u.role = 'student'", "u.deleted_at IS NULL"]
    if _portal_branch_id() is not None:
        clauses.append("u.branch_id = ?")
        params.append(_portal_branch_id())
    if current_user.role == "instructor":
        clauses.append("u.is_active = 1")
        clauses.append(
            """
            (
                EXISTS (
                    SELECT 1 FROM student_instructor_assignments a
                    WHERE a.student_user_id = u.id AND a.instructor_id = ?
                      AND a.is_active = 1
                )
                OR EXISTS (
                    SELECT 1 FROM bookings scoped_booking
                    WHERE scoped_booking.student_user_id = u.id
                      AND scoped_booking.instructor_id = ?
                )
            )
            """
        )
        params.extend((current_user.instructor_id, current_user.instructor_id))
    if query:
        pattern = f"%{query}%"
        clauses.append(
            """
            (lower(COALESCE(u.full_name, '')) LIKE lower(?)
             OR lower(COALESCE(u.email, '')) LIKE lower(?)
             OR COALESCE(u.phone, '') LIKE ?
             OR lower(COALESCE(cp.secondary_email, '')) LIKE lower(?)
             OR COALESCE(cp.secondary_phone, '') LIKE ?
             OR lower(COALESCE(cp.admission_number, '')) LIKE lower(?))
            """
        )
        params.extend((pattern, pattern, pattern, pattern, pattern, pattern))
    with get_db() as conn:
        client_rows = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT u.id, u.full_name, u.email, u.phone, u.is_active,
                       u.branch_id, br.name AS branch_name,
                       cp.secondary_phone, cp.admission_number,
                       COALESCE(cp.booking_blocked, 0) AS booking_blocked,
                       count(b.id) AS appointment_count,
                       sum(CASE WHEN b.validation_status = 'Approved'
                                  AND b.target_date >= date('now')
                                THEN 1 ELSE 0 END) AS upcoming_count,
                       max(CASE WHEN b.validation_status IN ('Completed', 'No-show')
                                THEN b.target_date END) AS last_visit
                FROM users u
                LEFT JOIN branches br ON br.id = u.branch_id
                LEFT JOIN client_profiles cp ON cp.user_id = u.id
                LEFT JOIN bookings b ON b.student_user_id = u.id
                WHERE {" AND ".join(clauses)}
                GROUP BY u.id, u.full_name, u.email, u.phone, u.is_active,
                         u.branch_id, br.name, cp.secondary_phone,
                         cp.admission_number, cp.booking_blocked
                ORDER BY u.is_active DESC, lower(u.full_name)
                LIMIT 300
                """,
                params,
            ).fetchall()
        ]
        clients = []
        consumed_ids = set()
        for record in client_rows:
            if record["id"] in consumed_ids:
                continue
            # Grow a connected group, rather than comparing only with the
            # first row.  This safely combines cases where A shares a phone
            # with B and B shares an admission number with C.
            duplicates = [record]
            duplicate_ids = {record["id"]}
            changed = True
            while changed:
                changed = False
                for candidate in client_rows:
                    if (
                        candidate["id"] in consumed_ids
                        or candidate["id"] in duplicate_ids
                    ):
                        continue
                    if any(
                        _client_records_same_person(member, candidate)
                        for member in duplicates
                    ):
                        duplicates.append(candidate)
                        duplicate_ids.add(candidate["id"])
                        changed = True
            consumed_ids.update(candidate["id"] for candidate in duplicates)
            representative = min(duplicates, key=lambda item: int(item["id"]))
            merged = dict(representative)
            for field in ("phone", "email", "secondary_phone", "admission_number"):
                if not merged.get(field):
                    merged[field] = next(
                        (item.get(field) for item in duplicates if item.get(field)),
                        merged.get(field),
                    )
            merged["appointment_count"] = sum(
                int(item.get("appointment_count") or 0) for item in duplicates
            )
            merged["upcoming_count"] = sum(
                int(item.get("upcoming_count") or 0) for item in duplicates
            )
            merged["last_visit"] = max(
                (item.get("last_visit") or "" for item in duplicates), default=""
            )
            merged["is_active"] = int(any(item.get("is_active") for item in duplicates))
            merged["booking_blocked"] = int(
                any(item.get("booking_blocked") for item in duplicates)
            )
            merged["duplicate_count"] = len(duplicates)
            merged["branch_name"] = ", ".join(
                sorted(
                    {
                        str(item["branch_name"])
                        for item in duplicates
                        if item.get("branch_name")
                    }
                )
            )
            clients.append(merged)
    if not current_user.has_permission("contact_details"):
        for client in clients:
            phone = client.get("phone") or ""
            email = client.get("email") or ""
            client["phone"] = ("•" * max(0, len(phone) - 3)) + phone[-3:] if phone else ""
            if email and "@" in email:
                local, domain = email.split("@", 1)
                client["email"] = (local[:1] + "•••@" + domain) if local else "•••@" + domain
    return render_template(
        "clients.html", clients=clients, search_query=query
    )


@app.get("/clients/<int:client_id>")
@permission_required("client_database")
def client_detail(client_id):
    with get_db() as conn:
        client = _client_access_row(conn, client_id)
        if not client:
            abort(404)
        related_client_ids = _related_client_ids(conn, client_id)
        related_placeholders = ",".join("?" for _ in related_client_ids)
        bookings = _booking_rows(
            conn,
            f"b.student_user_id IN ({related_placeholders})",
            tuple(related_client_ids),
            "b.target_date DESC, b.start_time DESC",
        )
        intake_values = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT biv.*, b.target_date, b.start_time,
                       COALESCE(NULLIF(b.service_name, ''), s.name, m.category)
                           AS service_name
                FROM booking_intake_values biv
                JOIN bookings b ON b.id = biv.booking_id
                JOIN machines m ON m.id = b.machine_id
                LEFT JOIN services s ON s.id = b.service_id
                WHERE b.student_user_id IN ({related_placeholders})
                ORDER BY b.target_date DESC, b.start_time DESC, biv.id
                """,
                tuple(related_client_ids),
            ).fetchall()
        ]
        branches = []
        available_instructors = []
        assigned_instructor_ids = []
        direct_booking_count = conn.execute(
            "SELECT count(*) FROM bookings WHERE student_user_id = ?",
            (client_id,),
        ).fetchone()[0]
        booking_block = _client_booking_block_status(conn, client_id)
        if current_user.role == "admin":
            branch_clause = ""
            branch_params = []
            instructor_branch_clause = ""
            instructor_branch_params = []
            if _portal_branch_id() is not None:
                branch_clause = " WHERE id = ?"
                branch_params.append(_portal_branch_id())
                instructor_branch_clause = " AND i.branch_id = ?"
                instructor_branch_params.append(_portal_branch_id())
            branches = [
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT id, name, is_active FROM branches
                    {branch_clause}
                    ORDER BY is_active DESC, lower(name)
                    """,
                    branch_params,
                ).fetchall()
            ]
            available_instructors = [
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT i.id, i.name, i.branch_id, br.name AS branch_name
                    FROM instructors i
                    JOIN branches br ON br.id = i.branch_id
                    WHERE i.is_active = 1
                      AND i.verification_status = 'verified'
                      {instructor_branch_clause}
                    ORDER BY br.name, lower(i.name)
                    """,
                    instructor_branch_params,
                ).fetchall()
            ]
            assigned_instructor_ids = [
                row["instructor_id"]
                for row in conn.execute(
                    f"""
                    SELECT DISTINCT instructor_id
                    FROM student_instructor_assignments
                    WHERE student_user_id IN ({related_placeholders})
                      AND is_active = 1
                    ORDER BY instructor_id
                    """,
                    tuple(related_client_ids),
                ).fetchall()
            ]
    client_record = dict(client)
    clean_client_name, inferred_admission = _booking_client_identity_fields(
        client_record.get("full_name"), client_record.get("admission_number")
    )
    client_record["full_name"] = clean_client_name
    client_record["admission_number"] = (
        client_record.get("admission_number") or inferred_admission
    )
    client_record.update(booking_block)
    if not current_user.has_permission("contact_details"):
        for field in ("phone", "secondary_phone"):
            value = client_record.get(field) or ""
            client_record[field] = ("•" * max(0, len(value) - 3)) + value[-3:] if value else ""
        for field in ("email", "secondary_email"):
            value = client_record.get(field) or ""
            if value and "@" in value:
                local, domain = value.split("@", 1)
                client_record[field] = (local[:1] + "•••@" + domain) if local else "•••@" + domain
    if not current_user.has_permission("client_notes"):
        client_record["internal_notes"] = ""
        client_record["tags"] = ""
    now_ist = datetime.now(IST)
    today = now_ist.date().isoformat()

    def booking_is_upcoming(booking):
        """Treat appointments that already ended today as past appointments."""
        try:
            appointment_end = datetime.strptime(
                f"{booking['target_date']} {booking['end_time']}",
                "%Y-%m-%d %H:%M",
            ).replace(tzinfo=IST)
        except (KeyError, TypeError, ValueError):
            # Keep malformed legacy data visible rather than silently hiding it.
            return str(booking.get("target_date") or "") >= today
        return appointment_end > now_ist

    upcoming_bookings = sorted(
        (booking for booking in bookings if booking_is_upcoming(booking)),
        key=lambda booking: (booking["target_date"], booking["start_time"]),
    )
    past_bookings = sorted(
        (booking for booking in bookings if not booking_is_upcoming(booking)),
        key=lambda booking: (booking["target_date"], booking["start_time"]),
        reverse=True,
    )
    return render_template(
        "client_detail.html",
        client=client_record,
        bookings=bookings,
        upcoming_bookings=upcoming_bookings,
        past_bookings=past_bookings,
        intake_values=intake_values,
        branches=branches,
        available_instructors=available_instructors,
        assigned_instructor_ids=assigned_instructor_ids,
        can_delete_client=(
            current_user.role in {"admin", "booking_agent"}
            and current_user.has_permission("write_access")
            and direct_booking_count == 0
        ),
        today=today,
    )


@app.post("/clients/<int:client_id>/appointments/<int:booking_id>/class-number")
@role_required("admin", "booking_agent")
def client_appointment_class_number(client_id, booking_id):
    try:
        class_number = _class_entries(request.form.get("class_number"))[0]
        try:
            revision = int(request.form.get("revision"))
        except (TypeError, ValueError):
            raise ValueError("Refresh the client page before editing this appointment.") from None
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            client = _client_access_row(conn, client_id)
            if not client:
                abort(404)
            booking = conn.execute(
                "SELECT * FROM bookings WHERE id = ?", (booking_id,)
            ).fetchone()
            if not booking or booking["student_user_id"] not in _related_client_ids(conn, client_id):
                abort(404)
            _require_branch_access(booking["branch_id"])
            if revision != booking["calendar_revision"]:
                raise ValueError("This appointment changed. Refresh the page and try again.")
            if class_number != booking["class_number"]:
                if booking["validation_status"] not in {"Cancelled", "Rejected", "No-show", "Absent"}:
                    _assert_unused_class_numbers(
                        conn, booking["student_user_id"], booking["machine_id"], booking["instructor_id"],
                        [class_number], booking_id,
                    )
                updated = conn.execute(
                    """
                    UPDATE bookings SET class_number = ?,
                        calendar_revision = calendar_revision + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND calendar_revision = ?
                    """,
                    (class_number, booking_id, revision),
                )
                if not updated.rowcount:
                    raise ValueError("This appointment changed. Refresh the page and try again.")
                _audit(
                    conn, "booking_class_number_updated", booking_id,
                    {"old": booking["class_number"], "new": class_number},
                )
        flash("Class number updated.", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("client_detail", client_id=client_id))


@app.post("/clients/<int:client_id>/profile")
@permission_required("client_database", "write_access")
def client_profile_update(client_id):
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = _client_access_row(conn, client_id)
            if not existing:
                abort(404)

            full_name = (
                _validate_full_name(request.form.get("full_name"))
                if "full_name" in request.form
                else existing["full_name"]
            )
            contact_payload = {
                "email": (
                    request.form.get("email")
                    if "email" in request.form
                    else existing["email"]
                ),
                "phone": (
                    request.form.get("phone")
                    if "phone" in request.form
                    else existing["phone"]
                ),
                "secondary_email": (
                    request.form.get("secondary_email")
                    if "secondary_email" in request.form
                    else existing["secondary_email"]
                ),
                "secondary_phone": (
                    request.form.get("secondary_phone")
                    if "secondary_phone" in request.form
                    else existing["secondary_phone"]
                ),
            }
            contacts = _client_contact_values(contact_payload)
            if not contacts["email"] and not contacts["phone"]:
                raise ValueError("Enter at least one email address or phone number.")
            duplicate = _matching_contact_record(
                conn,
                emails=(contacts["email"], contacts["secondary_email"]),
                phones=(contacts["phone"], contacts["secondary_phone"]),
                exclude_user_id=client_id,
                branch_id=existing["branch_id"],
            )
            # A legacy duplicate may legitimately hold the same phone/email.
            # Allow renaming/editing one record when that duplicate is already
            # part of this client's merged identity group.  A newly entered
            # contact belonging to an unrelated client remains blocked.
            related_client_ids = set(_related_client_ids(conn, client_id))
            if duplicate and int(duplicate["id"]) not in related_client_ids:
                raise DuplicateClientError(duplicate)

            profile_payload = {
                field: (
                    request.form.get(field)
                    if field in request.form
                    else existing[field]
                )
                for field in (
                    "admission_number",
                    "birthday",
                    "gender",
                    "zip_code",
                    "city",
                    "street",
                    "internal_notes",
                    "tags",
                    "preferred_channel",
                )
            }
            # The simplified form omits reminder settings. Older forms that
            # submit a channel still use an omitted checkbox to mean off.
            profile_payload["reminders_enabled"] = (
                request.form.get("reminders_enabled") == "1"
                if "preferred_channel" in request.form or "reminders_enabled" in request.form
                else existing["reminders_enabled"]
            )
            profile = _client_profile_values(profile_payload)

            branch_id = existing["branch_id"]
            selected_instructor_ids = None
            if current_user.role == "admin":
                branch_id = _validate_branch(
                    conn, request.form.get("branch_id", existing["branch_id"])
                )
                if "manage_instructor_assignments" in request.form:
                    selected_instructor_ids = sorted(
                        {
                            int(value)
                            for value in request.form.getlist("instructor_ids")
                            if str(value).isdigit()
                        }
                    )
                if branch_id != existing["branch_id"]:
                    active_booking = conn.execute(
                        """
                        SELECT 1 FROM bookings
                        WHERE student_user_id = ?
                          AND validation_status IN ('Pending', 'Approved')
                          AND target_date >= ? LIMIT 1
                        """,
                        (client_id, datetime.now(IST).date().isoformat()),
                    ).fetchone()
                    if active_booking:
                        raise ValueError(
                            "Cancel this client's future appointments before changing branch."
                        )
                if selected_instructor_ids:
                    placeholders = ",".join("?" for _ in selected_instructor_ids)
                    matching = conn.execute(
                        f"""
                        SELECT count(*) FROM instructors
                        WHERE id IN ({placeholders}) AND branch_id = ?
                          AND is_active = 1
                          AND verification_status = 'verified'
                        """,
                        (*selected_instructor_ids, branch_id),
                    ).fetchone()[0]
                    if matching != len(selected_instructor_ids):
                        raise ValueError(
                            "Assign only active, verified instructors from the client's branch."
                        )

            conn.execute(
                """
                UPDATE users
                SET full_name = ?, email = ?, phone = ?, branch_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    full_name,
                    contacts["email"],
                    contacts["phone"],
                    branch_id,
                    client_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO client_profiles
                    (user_id, admission_number, secondary_phone, secondary_email, birthday,
                     gender, zip_code, city, street, internal_notes, tags,
                     reminders_enabled, preferred_channel, updated_by,
                     updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    admission_number = excluded.admission_number,
                    secondary_phone = excluded.secondary_phone,
                    secondary_email = excluded.secondary_email,
                    birthday = excluded.birthday,
                    gender = excluded.gender,
                    zip_code = excluded.zip_code,
                    city = excluded.city,
                    street = excluded.street,
                    internal_notes = excluded.internal_notes,
                    tags = excluded.tags,
                    reminders_enabled = excluded.reminders_enabled,
                    preferred_channel = excluded.preferred_channel,
                    updated_by = excluded.updated_by,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    client_id,
                    profile["admission_number"],
                    contacts["secondary_phone"],
                    contacts["secondary_email"],
                    profile["birthday"],
                    profile["gender"],
                    profile["zip_code"],
                    profile["city"],
                    profile["street"],
                    profile["internal_notes"],
                    profile["tags"],
                    profile["reminders_enabled"],
                    profile["preferred_channel"],
                    current_user.id,
                ),
            )
            if selected_instructor_ids is not None:
                active_assignment_ids = {
                    row["instructor_id"]
                    for row in conn.execute(
                        """
                        SELECT instructor_id FROM student_instructor_assignments
                        WHERE student_user_id = ? AND is_active = 1
                        """,
                        (client_id,),
                    ).fetchall()
                }
                removed_instructor_ids = (
                    active_assignment_ids - set(selected_instructor_ids)
                )
                if removed_instructor_ids:
                    placeholders = ",".join("?" for _ in removed_instructor_ids)
                    active_pair_booking = conn.execute(
                        f"""
                        SELECT 1 FROM bookings
                        WHERE student_user_id = ?
                          AND instructor_id IN ({placeholders})
                          AND validation_status IN ('Pending', 'Approved')
                          AND target_date >= ? LIMIT 1
                        """,
                        (
                            client_id,
                            *sorted(removed_instructor_ids),
                            datetime.now(IST).date().isoformat(),
                        ),
                    ).fetchone()
                    if active_pair_booking:
                        raise ValueError(
                            "Keep an instructor assigned while they have a future appointment with this client."
                        )
                    conn.execute(
                        f"""
                        UPDATE student_instructor_assignments
                        SET is_active = 0, ended_at = CURRENT_TIMESTAMP
                        WHERE student_user_id = ?
                          AND instructor_id IN ({placeholders})
                          AND is_active = 1
                        """,
                        (client_id, *sorted(removed_instructor_ids)),
                    )
                for instructor_id in selected_instructor_ids:
                    conn.execute(
                        """
                        INSERT INTO student_instructor_assignments
                            (student_user_id, instructor_id, assigned_by)
                        VALUES (?, ?, ?)
                        ON CONFLICT(student_user_id, instructor_id) DO UPDATE SET
                            is_active = 1,
                            ended_at = NULL,
                            assigned_by = excluded.assigned_by,
                            assigned_at = CURRENT_TIMESTAMP
                        """,
                        (client_id, instructor_id, current_user.id),
                    )
            approved_booking_ids = [
                row["id"]
                for row in conn.execute(
                    """
                    SELECT id FROM bookings
                    WHERE student_user_id = ? AND validation_status = 'Approved'
                    """,
                    (client_id,),
                ).fetchall()
            ]
            for booking_id in approved_booking_ids:
                _rebuild_booking_reminders(conn, booking_id)
            _audit(
                conn,
                "client_profile_updated",
                details={
                    "client_id": client_id,
                    "branch_id": branch_id,
                    "instructor_ids": selected_instructor_ids,
                },
            )
        flash("Client record updated.", "success")
    except DuplicateClientError as exc:
        flash(str(exc), "warning")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("client_detail", client_id=client_id))


@app.post("/clients/<int:client_id>/booking-block")
@permission_required("client_database", "write_access")
def client_booking_block(client_id):
    """Block or unblock new bookings for one admission number."""
    action = str(request.form.get("action") or "").strip().lower()
    if action not in {"block", "unblock"}:
        abort(400, description="Choose block or unblock.")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        client = _client_access_row(conn, client_id)
        if not client:
            abort(404)
        admission_number = _client_admission_number(
            client["full_name"], client["admission_number"]
        )
        if not admission_number:
            flash(
                "Add an admission number before blocking this student from bookings.",
                "warning",
            )
            return redirect(url_for("client_detail", client_id=client_id))
        affected_client_ids = _client_ids_for_admission(conn, admission_number)
        if not affected_client_ids:
            affected_client_ids = [client_id]
        for affected_client_id in affected_client_ids:
            conn.execute(
                """
                INSERT INTO client_profiles
                    (user_id, admission_number, updated_by, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    admission_number = CASE
                        WHEN COALESCE(client_profiles.admission_number, '') = ''
                        THEN excluded.admission_number
                        ELSE client_profiles.admission_number
                    END,
                    updated_by = excluded.updated_by,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (affected_client_id, admission_number, current_user.id),
            )
        placeholders = ",".join("?" for _ in affected_client_ids)
        if action == "block":
            conn.execute(
                f"""
                UPDATE client_profiles
                SET booking_blocked = 1,
                    booking_blocked_at = CURRENT_TIMESTAMP,
                    booking_blocked_by = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id IN ({placeholders})
                """,
                (current_user.id, *affected_client_ids),
            )
        else:
            conn.execute(
                f"""
                UPDATE client_profiles
                SET booking_blocked = 0,
                    booking_blocked_at = NULL,
                    booking_blocked_by = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id IN ({placeholders})
                """,
                tuple(affected_client_ids),
            )
        _audit(
            conn,
            "client_booking_blocked" if action == "block" else "client_booking_unblocked",
            details={
                "client_id": client_id,
                "admission_number": admission_number,
                "affected_client_ids": affected_client_ids,
            },
        )
    flash(
        f"Bookings blocked for admission number {admission_number}."
        if action == "block"
        else f"Bookings unblocked for admission number {admission_number}.",
        "success",
    )
    return redirect(url_for("client_detail", client_id=client_id))


@app.post("/clients/<int:client_id>/toggle")
@role_required("admin")
def client_toggle(client_id):
    today = datetime.now(IST).date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        client = _client_access_row(conn, client_id)
        if not client:
            abort(404)
        deactivating = bool(client["is_active"])
        next_active = 0 if deactivating else 1
        conn.execute(
            """
            UPDATE users
            SET is_active = ?,
                deactivated_at = CASE
                    WHEN ? = 0 THEN CURRENT_TIMESTAMP ELSE NULL
                END,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (next_active, next_active, client_id),
        )
        if deactivating:
            conn.execute(
                """
                UPDATE student_instructor_assignments
                SET is_active = 0, ended_at = CURRENT_TIMESTAMP
                WHERE student_user_id = ? AND is_active = 1
                """,
                (client_id,),
            )
            booking_ids = [
                row["id"]
                for row in conn.execute(
                    """
                    SELECT id FROM bookings
                    WHERE student_user_id = ? AND target_date >= ?
                      AND validation_status IN ('Pending', 'Approved')
                    """,
                    (client_id, today),
                ).fetchall()
            ]
            _cancel_active_bookings(conn, booking_ids)
        _audit(
            conn,
            "client_archived" if deactivating else "client_reactivated",
            details={"client_id": client_id},
        )
    flash(
        "Client archived; future appointments were cancelled safely."
        if deactivating
        else "Client reactivated.",
        "success",
    )
    return redirect(url_for("client_detail", client_id=client_id))


@app.post("/clients/<int:client_id>/delete")
@role_required("admin", "booking_agent")
def client_delete(client_id):
    """Permanently remove an unused duplicate client from the current portal."""
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            client = _client_access_row(conn, client_id)
            if not client:
                abort(404)
            booking_count = conn.execute(
                "SELECT count(*) FROM bookings WHERE student_user_id = ?",
                (client_id,),
            ).fetchone()[0]
            if booking_count:
                raise ValueError(
                    "This client has appointment history and cannot be permanently deleted. "
                    "Archive the client instead so the booking records remain safe."
                )
            actor_reference_count = conn.execute(
                "SELECT count(*) FROM audit_events WHERE actor_user_id = ?",
                (client_id,),
            ).fetchone()[0]
            if actor_reference_count:
                raise ValueError(
                    "This account has audit history and cannot be permanently deleted."
                )
            conn.execute(
                "DELETE FROM student_instructor_assignments WHERE student_user_id = ?",
                (client_id,),
            )
            conn.execute(
                "UPDATE client_profiles SET updated_by = NULL WHERE updated_by = ?",
                (client_id,),
            )
            conn.execute("DELETE FROM client_profiles WHERE user_id = ?", (client_id,))
            conn.execute(
                "DELETE FROM users WHERE id = ? AND role = 'student'",
                (client_id,),
            )
            _audit(
                conn,
                "duplicate_client_deleted",
                details={
                    "client_id": client_id,
                    "client_name": client["full_name"],
                    "branch_id": client["branch_id"],
                },
            )
        flash("Duplicate client record permanently deleted.", "success")
        return redirect(url_for("clients_directory"))
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("client_detail", client_id=client_id))


@app.get("/intake-files/<int:value_id>")
@role_required("instructor", "admin")
def intake_file_download(value_id):
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT biv.*, b.student_user_id
            FROM booking_intake_values biv
            JOIN bookings b ON b.id = biv.booking_id
            WHERE biv.id = ? AND biv.file_path IS NOT NULL
            """,
            (value_id,),
        ).fetchone()
        if not row or not _client_access_row(conn, row["student_user_id"]):
            abort(404)
    storage_root = (Path(app.instance_path) / "intake_uploads").resolve()
    file_path = Path(row["file_path"]).resolve()
    if storage_root not in file_path.parents or not file_path.is_file():
        abort(404)
    response = send_file(
        file_path,
        as_attachment=True,
        download_name=row["file_name"],
        mimetype=row["mime_type"] or "application/octet-stream",
        max_age=0,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _csv_safe(value):
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def _csv_response(filename, headers, rows):
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_csv_safe(value) for value in row])
    response = Response(
        "\ufeff" + output.getvalue(),
        content_type="text/csv; charset=utf-8",
    )
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _booking_insights_data(
    conn, days, branch_id=None, start_date=None, end_date=None, instructor_id=None
):
    """Build anonymous booking statistics; no client fields leave this function."""
    today = datetime.now(IST).date()
    end = end_date or today
    start = start_date or (end - timedelta(days=days - 1))
    period_days = (end - start).days + 1
    previous_start = start - timedelta(days=period_days)
    booking_scope_clause = ""
    aliased_scope_clause = ""
    scope_params = []
    if branch_id is not None:
        booking_scope_clause += " AND branch_id = ?"
        aliased_scope_clause += " AND b.branch_id = ?"
        scope_params.append(branch_id)
    if instructor_id is not None:
        booking_scope_clause += " AND instructor_id = ?"
        aliased_scope_clause += " AND b.instructor_id = ?"
        scope_params.append(instructor_id)
    statuses = {
        row["validation_status"]: row["total"]
        for row in conn.execute(
            """
            SELECT validation_status, count(*) AS total
            FROM bookings WHERE target_date BETWEEN ? AND ?
            {booking_scope_clause}
            GROUP BY validation_status
            """.format(booking_scope_clause=booking_scope_clause),
            (start.isoformat(), end.isoformat(), *scope_params),
        ).fetchall()
    }
    total = sum(statuses.values())
    previous_total = conn.execute(
        """
        SELECT count(*) FROM bookings
        WHERE target_date BETWEEN ? AND ?
        {booking_scope_clause}
        """.format(booking_scope_clause=booking_scope_clause),
        (previous_start.isoformat(), (start - timedelta(days=1)).isoformat(), *scope_params),
    ).fetchone()[0]
    services = [
        dict(row)
        for row in conn.execute(
            """
            SELECT COALESCE(NULLIF(bs.service_name, ''), NULLIF(b.service_name, ''),
                            'Unspecified service') AS name,
                   count(DISTINCT b.id) AS bookings
            FROM bookings b
            LEFT JOIN booking_services bs ON bs.booking_id = b.id
            WHERE b.target_date BETWEEN ? AND ?
              AND b.validation_status NOT IN ('Cancelled', 'Rejected')
              {aliased_scope_clause}
            GROUP BY COALESCE(NULLIF(bs.service_name, ''), NULLIF(b.service_name, ''),
                              'Unspecified service')
            ORDER BY bookings DESC, name
            LIMIT 12
            """.format(aliased_scope_clause=aliased_scope_clause),
            (start.isoformat(), end.isoformat(), *scope_params),
        ).fetchall()
    ]
    equipment = [
        dict(row)
        for row in conn.execute(
            """
            SELECT COALESCE(NULLIF(m.category, ''), m.machine_code) AS name,
                   count(*) AS bookings
            FROM bookings b JOIN machines m ON m.id = b.machine_id
            WHERE b.target_date BETWEEN ? AND ?
              AND b.validation_status NOT IN ('Cancelled', 'Rejected')
              {aliased_scope_clause}
            GROUP BY COALESCE(NULLIF(m.category, ''), m.machine_code)
            ORDER BY bookings DESC, name
            LIMIT 10
            """.format(aliased_scope_clause=aliased_scope_clause),
            (start.isoformat(), end.isoformat(), *scope_params),
        ).fetchall()
    ]
    instructors = [
        dict(row)
        for row in conn.execute(
            """
            SELECT i.name, count(*) AS bookings
            FROM bookings b JOIN instructors i ON i.id = b.instructor_id
            WHERE b.target_date BETWEEN ? AND ?
              AND b.validation_status NOT IN ('Cancelled', 'Rejected')
              {aliased_scope_clause}
            GROUP BY i.id, i.name ORDER BY bookings DESC, i.name LIMIT 10
            """.format(aliased_scope_clause=aliased_scope_clause),
            (start.isoformat(), end.isoformat(), *scope_params),
        ).fetchall()
    ]
    # Keep this query database-neutral. Imported PostgreSQL dates are stored as
    # ISO text, so PostgreSQL's EXTRACT cannot operate on them without a cast.
    # Aggregating the small date result in Python also keeps SQLite parity.
    weekday_rows = conn.execute(
        """
        SELECT target_date, count(*) AS bookings
        FROM bookings WHERE target_date BETWEEN ? AND ?
          AND validation_status NOT IN ('Cancelled', 'Rejected')
          {booking_scope_clause}
        GROUP BY target_date
        """.format(booking_scope_clause=booking_scope_clause),
        (start.isoformat(), end.isoformat(), *scope_params),
    ).fetchall()
    weekday_totals = {index: 0 for index in range(7)}
    for row in weekday_rows:
        try:
            weekday_totals[date.fromisoformat(str(row["target_date"])).weekday()] += int(
                row["bookings"]
            )
        except (TypeError, ValueError):
            continue
    weekday_names = (
        "Monday", "Tuesday", "Wednesday", "Thursday",
        "Friday", "Saturday", "Sunday",
    )
    weekdays = [
        {"name": weekday_names[index], "bookings": bookings}
        for index, bookings in sorted(
            weekday_totals.items(), key=lambda item: (-item[1], item[0])
        )
        if bookings
    ]
    time_rows = conn.execute(
        """
        SELECT CAST(substr(start_time, 1, 2) AS INTEGER) AS hour,
               count(*) AS bookings
        FROM bookings WHERE target_date BETWEEN ? AND ?
          AND validation_status NOT IN ('Cancelled', 'Rejected')
          {booking_scope_clause}
        GROUP BY hour ORDER BY bookings DESC, hour LIMIT 8
        """.format(booking_scope_clause=booking_scope_clause),
        (start.isoformat(), end.isoformat(), *scope_params),
    ).fetchall()
    hours = [
        {"name": f"{(int(row['hour']) % 12) or 12}:00 {'am' if int(row['hour']) < 12 else 'pm'}", "hour": int(row["hour"]), "bookings": row["bookings"]}
        for row in time_rows
    ]
    unique_clients = conn.execute(
        """
        SELECT count(DISTINCT student_user_id) FROM bookings
        WHERE target_date BETWEEN ? AND ?
        {booking_scope_clause}
        """.format(booking_scope_clause=booking_scope_clause),
        (start.isoformat(), end.isoformat(), *scope_params),
    ).fetchone()[0]
    return {
        "period": {
            "days": period_days,
            "start": start.isoformat(),
            "end": end.isoformat(),
        },
        "totals": {
            "bookings": total,
            "previous_period_bookings": previous_total,
            "unique_clients": unique_clients,
            "completed": statuses.get("Completed", 0),
            "cancelled": statuses.get("Cancelled", 0),
            "no_show": statuses.get("No-show", 0),
            "approved": statuses.get("Approved", 0),
            "pending": statuses.get("Pending", 0),
        },
        "services": services,
        "equipment": equipment,
        "instructors": instructors,
        "weekdays": weekdays,
        "start_hours": hours,
    }


@app.post("/admin/driving-tests/import-pdf")
@role_required("admin")
def admin_driving_tests_import_pdf():
    try:
        upload = request.files.get("test_form_pdf")
        if not upload or not upload.filename:
            raise ValueError("Choose an SRTO test-form PDF to upload.")
        filename = secure_filename(upload.filename) or "srto-test-form.pdf"
        if Path(filename).suffix.lower() != ".pdf":
            raise ValueError("Upload a PDF test form.")
        content = upload.read(5 * 1024 * 1024 + 1)
        if len(content) > 5 * 1024 * 1024:
            raise ValueError("Keep the test-form PDF under 5 MB.")
        parsed = parse_driving_test_pdf(content, filename)

        with get_db() as conn:
            preview_rows = []
            phone_index = _driving_test_import_phone_index(conn)
            related_client_cache = {}
            for candidate in parsed["rows"]:
                item = dict(candidate)
                match = _driving_test_import_client(conn, item, phone_index)
                item["client_id"] = int(match["id"]) if match else None
                item["client_name"] = match["full_name"] if match else ""
                item["client_branch_name"] = match["branch_name"] if match else ""
                item["client_admission_number"] = match["admission_number"] if match else ""
                item["matched_client_count"] = 0
                item["duplicate_attempt_id"] = None
                if match:
                    matched_id = int(match["id"])
                    if matched_id not in related_client_cache:
                        related_client_cache[matched_id] = (
                            _driving_test_related_client_ids_from_index(
                                matched_id, phone_index
                            )
                        )
                    related_ids = related_client_cache[matched_id]
                    item["matched_client_count"] = len(related_ids)
                    placeholders = ",".join("?" for _ in related_ids)
                    duplicate = conn.execute(
                        f"""
                        SELECT id FROM driving_test_candidates
                        WHERE client_id IN ({placeholders}) AND test_date = ?
                        ORDER BY id LIMIT 1
                        """,
                        (*related_ids, parsed["test_date"]),
                    ).fetchone()
                    if duplicate:
                        item["duplicate_attempt_id"] = int(duplicate["id"])
                preview_rows.append(item)
        payload = {
            "filename": filename,
            "test_date": parsed["test_date"],
            "test_location": parsed["test_location"],
            "rows": preview_rows,
        }
        token = _save_driving_test_import(payload, content)
        registerable = sum(
            1 for item in preview_rows
            if item["client_id"] and not item["duplicate_attempt_id"]
        )
        return render_template(
            "driving_test_import_preview.html",
            import_data=payload,
            import_token=token,
            registerable=registerable,
            unmatched=sum(1 for item in preview_rows if not item["client_id"]),
            duplicates=sum(1 for item in preview_rows if item["duplicate_attempt_id"]),
        )
    except (TypeError, ValueError, DrivingTestPdfError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin_driving_tests", _anchor="upload-test-form"))


@app.post("/admin/driving-tests/import-pdf/confirm")
@role_required("admin")
def admin_driving_tests_import_pdf_confirm():
    try:
        payload, preview_path = _load_driving_test_import(request.form.get("import_token"))
        if payload.get("confirmed"):
            raise ValueError("This PDF import has already been confirmed.")
        registered = 0
        skipped = 0
        imported_branch_ids = set()
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for item in payload["rows"]:
                manual_value = request.form.get(
                    f"client_match_{int(item['serial_number'])}", ""
                ).strip()
                try:
                    manual_client_id = int(manual_value) if manual_value else 0
                except ValueError:
                    manual_client_id = 0
                client_id = manual_client_id or int(item.get("client_id") or 0)
                if not client_id:
                    skipped += 1
                    continue
                client = _client_access_row(conn, client_id)
                if not client or not client["is_active"]:
                    skipped += 1
                    continue
                related_ids = _driving_test_related_client_ids(conn, client_id)
                placeholders = ",".join("?" for _ in related_ids)
                duplicate = conn.execute(
                    f"""
                    SELECT id FROM driving_test_candidates
                    WHERE client_id IN ({placeholders}) AND test_date = ?
                    LIMIT 1
                    """,
                    (*related_ids, payload["test_date"]),
                ).fetchone()
                if duplicate:
                    skipped += 1
                    continue
                conn.execute(
                    """
                    INSERT INTO driving_test_candidates
                        (branch_id, client_id, test_date, test_type, test_location,
                         course_name, application_number, appointment_date,
                         source_filename, result_status, created_by)
                    VALUES (?, ?, ?, 'First attempt', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(client["branch_id"]), client_id, payload["test_date"],
                        payload["test_location"], item["course_name"],
                        item["application_number"], item["appointment_date"],
                        payload["filename"], item.get("result_status") or "Pending",
                        current_user.id,
                    ),
                )
                imported_branch_ids.add(int(client["branch_id"]))
                registered += 1
            _audit(
                conn,
                "driving_test_pdf_imported",
                details={
                    "filename": payload["filename"],
                    "branch_ids": sorted(imported_branch_ids),
                    "test_date": payload["test_date"], "registered": registered,
                    "skipped": skipped,
                },
            )
        payload["confirmed"] = True
        payload["confirmed_at"] = datetime.now(timezone.utc).isoformat()
        preview_path.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
        flash(
            f"PDF import completed: {registered} candidates registered; "
            f"{skipped} unmatched or duplicate rows skipped.",
            "success",
        )
        return redirect(
            url_for("admin_driving_tests", date_from=payload["test_date"], date_to=payload["test_date"])
        )
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin_driving_tests", _anchor="upload-test-form"))


@app.route("/admin/driving-tests", methods=["GET", "POST"])
@role_required("admin")
def admin_driving_tests():
    if request.method == "POST":
        try:
            test_date = _driving_test_date(request.form.get("test_date"))
            test_type = (request.form.get("test_type") or "").strip()
            if test_type not in DRIVING_TEST_TYPES:
                raise ValueError("Choose first attempt or retest.")
            test_location = _driving_test_text(
                request.form.get("test_location"), "test location", 180
            )
            course_name = _driving_test_text(
                request.form.get("course_name"), "course or category", 180
            )
            vehicle_details = _driving_test_text(
                request.form.get("vehicle_details"), "vehicle or equipment", 180
            )
            assigned_instructor_id = int(request.form.get("assigned_instructor_id") or 0) or None
            with get_db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if request.form.get("create_client") == "1":
                    client_record = _create_client_record(
                        conn,
                        {
                            "full_name": request.form.get("client_name"),
                            "phone": request.form.get("new_client_phone"),
                            "admission_number": request.form.get(
                                "new_client_admission_number"
                            ),
                            "branch_id": request.form.get("new_client_branch_id"),
                            "preferred_channel": "sms",
                        },
                    )
                    client_id = int(client_record["id"])
                else:
                    client_id = int(request.form.get("client_id") or 0)
                client = _client_access_row(conn, client_id)
                if not client:
                    raise ValueError("Choose a valid client from your branch.")
                branch_id = int(client["branch_id"])
                if assigned_instructor_id:
                    instructor = conn.execute(
                        """
                        SELECT id FROM instructors
                        WHERE id = ? AND branch_id = ? AND is_active = 1
                          AND verification_status = 'verified'
                        """,
                        (assigned_instructor_id, branch_id),
                    ).fetchone()
                    if not instructor:
                        raise ValueError("Choose an active instructor from the client's branch.")
                related_client_ids = _driving_test_related_client_ids(conn, client_id)
                related_placeholders = ",".join("?" for _ in related_client_ids)
                duplicate = conn.execute(
                    f"""
                    SELECT id FROM driving_test_candidates
                    WHERE client_id IN ({related_placeholders})
                      AND test_date = ? AND test_type = ?
                    LIMIT 1
                    """,
                    (*related_client_ids, test_date, test_type),
                ).fetchone()
                if duplicate:
                    raise ValueError("This candidate already has the same test attempt recorded for that date.")
                if not course_name:
                    recent_training = conn.execute(
                        """
                        SELECT COALESCE(NULLIF(b.service_name, ''), s.name, m.category)
                        FROM bookings b
                        LEFT JOIN services s ON s.id = b.service_id
                        LEFT JOIN machines m ON m.id = b.machine_id
                        WHERE b.student_user_id IN ({related_placeholders})
                          AND b.target_date <= ?
                        ORDER BY b.target_date DESC, b.start_time DESC, b.id DESC
                        LIMIT 1
                        """.format(related_placeholders=related_placeholders),
                        (*related_client_ids, test_date),
                    ).fetchone()
                    course_name = recent_training[0] if recent_training and recent_training[0] else ""
                cursor = conn.execute(
                    """
                    INSERT INTO driving_test_candidates
                        (branch_id, client_id, test_date, test_type, test_location,
                         course_name, vehicle_details, assigned_instructor_id, created_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        branch_id,
                        client_id,
                        test_date,
                        test_type,
                        test_location or None,
                        course_name or None,
                        vehicle_details or None,
                        assigned_instructor_id,
                        current_user.id,
                    ),
                )
                attempt_id = cursor.lastrowid
                _audit(
                    conn,
                    "driving_test_candidate_added",
                    details={
                        "driving_test_id": attempt_id,
                        "client_id": client_id,
                        "branch_id": branch_id,
                        "test_date": test_date,
                    },
                )
            flash("Driving test candidate added.", "success")
            return redirect(url_for("admin_driving_test_detail", attempt_id=attempt_id))
        except (TypeError, ValueError) as exc:
            flash(str(exc), "error")

    selected_status = (request.args.get("status") or "").strip().title()
    if selected_status not in DRIVING_TEST_STATUSES:
        selected_status = ""
    selected_branch = (request.args.get("branch") or "").strip()
    selected_instructor = (request.args.get("instructor") or "").strip()
    selected_date_from = (request.args.get("date_from") or "").strip()
    selected_date_to = (request.args.get("date_to") or "").strip()
    search_query = " ".join((request.args.get("q") or "").split())[:100]
    selected_failed_section = (request.args.get("failed_section") or "").strip().upper()
    if selected_status != "Failed" or selected_failed_section not in DRIVING_TEST_FAILED_SECTIONS:
        selected_failed_section = ""
    clauses = []
    params = []
    if selected_status:
        clauses.append("dt.result_status = ?")
        params.append(selected_status)
    if current_user.is_super_admin and selected_branch:
        try:
            clauses.append("dt.branch_id = ?")
            params.append(int(selected_branch))
        except ValueError:
            selected_branch = ""
    elif not current_user.is_super_admin:
        selected_branch = str(current_user.branch_id or "")
    if selected_date_from:
        try:
            selected_date_from = date.fromisoformat(selected_date_from).isoformat()
            clauses.append("dt.test_date >= ?")
            params.append(selected_date_from)
        except ValueError:
            selected_date_from = ""
    if selected_date_to:
        try:
            selected_date_to = date.fromisoformat(selected_date_to).isoformat()
            clauses.append("dt.test_date <= ?")
            params.append(selected_date_to)
        except ValueError:
            selected_date_to = ""
    if selected_date_from and selected_date_to and selected_date_from > selected_date_to:
        clauses.append("1 = 0")
        flash("From date must be on or before To date.", "error")
    if search_query:
        pattern = f"%{search_query}%"
        clauses.append(
            "(lower(COALESCE(u.full_name, '')) LIKE lower(?) "
            "OR lower(COALESCE(cp.admission_number, '')) LIKE lower(?) "
            "OR COALESCE(u.phone, '') LIKE ? "
            "OR lower(COALESCE(dt.course_name, '')) LIKE lower(?))"
        )
        params.extend((pattern, pattern, pattern, pattern))
    if selected_instructor:
        try:
            instructor_id = int(selected_instructor)
        except ValueError:
            selected_instructor = ""
            instructor_id = None
    else:
        instructor_id = None

    with get_db() as conn:
        attempts = _driving_test_rows(conn, clauses, params)
        if selected_failed_section:
            attempts = [
                attempt for attempt in attempts
                if selected_failed_section in {
                    " ".join(section.upper().split())
                    for section in (attempt.get("failed_section") or "").split(",")
                }
            ]
        histories = _driving_test_training_histories(conn, attempts)
        if instructor_id:
            attempts = [
                attempt for attempt in attempts
                if int(attempt.get("assigned_instructor_id") or 0) == instructor_id
                or int(attempt.get("responsible_instructor_id") or 0) == instructor_id
                or any(
                    int(item["instructor_id"]) == instructor_id
                    for item in histories.get(int(attempt["id"]), [])
                )
            ]
        for attempt in attempts:
            history = histories.get(int(attempt["id"]), [])
            attempt["primary_instructor_name"] = history[0]["instructor_name"] if history else "Not found"
            attempt["training_instructor_names"] = ", ".join(
                item["instructor_name"] for item in history
            ) or "Not found"
            attempt["training_instructor_count"] = len(history)
            attempt["training_sessions"] = sum(item["sessions"] for item in history)
            attempt["training_minutes"] = sum(item["total_minutes"] for item in history)
        branch_clause = ""
        branch_values = []
        if _portal_branch_id() is not None:
            branch_clause = " WHERE id = ?"
            branch_values.append(_portal_branch_id())
        branches = [
            dict(row)
            for row in conn.execute(
                f"SELECT id, name FROM branches{branch_clause} ORDER BY name", branch_values
            ).fetchall()
        ]
        instructor_clause = ""
        instructor_values = []
        if _portal_branch_id() is not None:
            instructor_clause = " AND i.branch_id = ?"
            instructor_values.append(_portal_branch_id())
        instructors = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT i.id, i.name, i.branch_id, br.name AS branch_name
                FROM instructors i JOIN branches br ON br.id = i.branch_id
                WHERE i.is_active = 1 AND i.verification_status = 'verified'
                {instructor_clause}
                ORDER BY br.name, lower(i.name)
                """,
                instructor_values,
            ).fetchall()
        ]
        selected_instructor_name = ""
        for instructor in instructors:
            if str(instructor["id"]) != selected_instructor:
                continue
            selected_instructor_name = instructor["name"]
            if current_user.is_super_admin:
                selected_instructor_name += f" · {instructor['branch_name']}"
            break

    counts = {status: 0 for status in DRIVING_TEST_STATUSES}
    instructor_report = {}
    for attempt in attempts:
        counts[attempt["result_status"]] = counts.get(attempt["result_status"], 0) + 1
        history = histories.get(int(attempt["id"]), [])
        if not history or attempt["result_status"] not in {"Passed", "Failed", "Absent"}:
            continue
        primary = history[0]
        report = instructor_report.setdefault(
            primary["instructor_id"],
            {"name": primary["instructor_name"], "passed": 0, "failed": 0, "absent": 0},
        )
        report[attempt["result_status"].lower()] += 1
    instructor_performance = []
    for report in instructor_report.values():
        decided = report["passed"] + report["failed"]
        report["candidates"] = decided + report["absent"]
        report["pass_rate"] = round(report["passed"] * 100 / decided, 1) if decided else 0
        instructor_performance.append(report)
    instructor_performance.sort(key=lambda item: (-item["candidates"], item["name"].lower()))
    decided_total = counts["Passed"] + counts["Failed"]
    stats = {
        "total": len(attempts),
        "pending": counts["Pending"],
        "passed": counts["Passed"],
        "failed": counts["Failed"],
        "absent": counts["Absent"],
        "pass_rate": round(counts["Passed"] * 100 / decided_total, 1) if decided_total else 0,
    }
    return render_template(
        "driving_tests.html",
        attempts=attempts,
        branches=branches,
        instructors=instructors,
        stats=stats,
        instructor_performance=instructor_performance,
        statuses=DRIVING_TEST_STATUSES,
        failed_sections=DRIVING_TEST_FAILED_SECTIONS,
        today=datetime.now(IST).date().isoformat(),
        filters={
            "status": selected_status,
            "failed_section": selected_failed_section,
            "branch": selected_branch,
            "instructor": selected_instructor,
            "instructor_name": selected_instructor_name,
            "date_from": selected_date_from,
            "date_to": selected_date_to,
            "q": search_query,
        },
    )


@app.get("/admin/driving-tests/<int:attempt_id>")
@role_required("admin")
def admin_driving_test_detail(attempt_id):
    return_url = _safe_next_url(request.args.get("next")) or url_for(
        "admin_driving_tests", _anchor="driving-test-register"
    )
    with get_db() as conn:
        rows = _driving_test_rows(conn, ["dt.id = ?"], [attempt_id])
        if not rows:
            abort(404)
        attempt = rows[0]
        history = _driving_test_training_histories(conn, rows).get(attempt_id, [])
        training_instructor_ids = sorted(
            {int(item["instructor_id"]) for item in history}
        )
        instructor_clauses = ["branch_id = ?"]
        instructor_values = [attempt["branch_id"]]
        if training_instructor_ids:
            placeholders = ",".join("?" for _ in training_instructor_ids)
            instructor_clauses.append(f"id IN ({placeholders})")
            instructor_values.extend(training_instructor_ids)
        instructors = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT id, name FROM instructors
                WHERE ({' OR '.join(instructor_clauses)}) AND is_active = 1
                  AND verification_status = 'verified'
                ORDER BY lower(name)
                """,
                instructor_values,
            ).fetchall()
        ]
    return render_template(
        "driving_test_detail.html",
        attempt=attempt,
        history=history,
        instructors=instructors,
        statuses=DRIVING_TEST_STATUSES,
        failed_sections=DRIVING_TEST_FAILED_SECTIONS,
        responsibility_statuses=DRIVING_TEST_RESPONSIBILITY_STATUSES,
        return_url=return_url,
    )


def _driving_test_for_update(conn, attempt_id):
    rows = _driving_test_rows(conn, ["dt.id = ?"], [attempt_id])
    if not rows:
        abort(404)
    return rows[0]


@app.post("/admin/driving-tests/<int:attempt_id>/delete")
@role_required("admin")
def admin_driving_test_delete(attempt_id):
    return_url = _safe_next_url(request.form.get("next")) or url_for(
        "admin_driving_tests", _anchor="driving-test-register"
    )
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = _driving_test_for_update(conn, attempt_id)
            conn.execute(
                "DELETE FROM driving_test_candidates WHERE id = ?", (attempt_id,)
            )
            _audit(
                conn,
                "driving_test_candidate_deleted",
                details={
                    "driving_test_id": attempt_id,
                    "client_id": attempt["client_id"],
                    "client_name": attempt["client_name"],
                    "test_date": attempt["test_date"],
                    "application_number": attempt.get("application_number"),
                },
            )
        flash("Incorrect driving test entry deleted. The client and bookings were not changed.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(return_url)


def _driving_test_detail_return_url(attempt_id):
    return_url = _safe_next_url(request.form.get("next"))
    if return_url:
        return url_for(
            "admin_driving_test_detail", attempt_id=attempt_id, next=return_url
        )
    return url_for("admin_driving_test_detail", attempt_id=attempt_id)


@app.post("/admin/driving-tests/<int:attempt_id>/details")
@role_required("admin")
def admin_driving_test_details_update(attempt_id):
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = _driving_test_for_update(conn, attempt_id)
            test_date = _driving_test_date(request.form.get("test_date"))
            test_type = (request.form.get("test_type") or "").strip()
            if test_type not in DRIVING_TEST_TYPES:
                raise ValueError("Choose first attempt or retest.")
            assigned_instructor_id = int(request.form.get("assigned_instructor_id") or 0) or None
            if assigned_instructor_id:
                valid = conn.execute(
                    """
                    SELECT 1 FROM instructors WHERE id = ? AND branch_id = ?
                      AND is_active = 1 AND verification_status = 'verified'
                    """,
                    (assigned_instructor_id, attempt["branch_id"]),
                ).fetchone()
                if not valid:
                    raise ValueError("Choose an active instructor from this branch.")
            conn.execute(
                """
                UPDATE driving_test_candidates
                SET test_date = ?, test_type = ?, test_location = ?, course_name = ?,
                    vehicle_details = ?, assigned_instructor_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    test_date,
                    test_type,
                    _driving_test_text(request.form.get("test_location"), "test location", 180) or None,
                    _driving_test_text(request.form.get("course_name"), "course or category", 180) or None,
                    _driving_test_text(request.form.get("vehicle_details"), "vehicle or equipment", 180) or None,
                    assigned_instructor_id,
                    attempt_id,
                ),
            )
            _audit(conn, "driving_test_details_updated", details={"driving_test_id": attempt_id})
        flash("Test details updated.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(_driving_test_detail_return_url(attempt_id))


@app.post("/admin/driving-tests/<int:attempt_id>/result")
@role_required("admin")
def admin_driving_test_result_update(attempt_id):
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = _driving_test_for_update(conn, attempt_id)
            result_status = (request.form.get("result_status") or "").strip().title()
            if result_status not in DRIVING_TEST_STATUSES:
                raise ValueError("Choose a valid test result.")
            failure_reason = _driving_test_text(
                request.form.get("failure_reason"), "failure reason", 500,
                required=result_status == "Failed",
            )
            failed_section = _driving_test_failed_sections_from_form(
                required=result_status == "Failed"
            )
            examiner_remarks = _driving_test_text(
                request.form.get("examiner_remarks"), "examiner remarks", 1000
            )
            if result_status != "Failed":
                failure_reason = ""
                failed_section = ""
            retest_required = result_status == "Failed" and request.form.get("retest_required") == "1"
            retest_date = _driving_test_date(
                request.form.get("retest_date"), "retest date", required=False
            ) if retest_required else None
            if retest_date and retest_date < attempt["test_date"]:
                raise ValueError("Retest date cannot be before the current test date.")
            additional_training = (
                result_status == "Failed"
                and request.form.get("additional_training_required") == "1"
            )
            reset_review = result_status != "Failed"
            conn.execute(
                """
                UPDATE driving_test_candidates
                SET result_status = ?, failure_reason = ?, failed_section = ?,
                    examiner_remarks = ?, retest_required = ?, retest_date = ?,
                    additional_training_required = ?,
                    responsibility_status = CASE WHEN ? = 1 THEN 'Not reviewed' ELSE responsibility_status END,
                    responsible_instructor_id = CASE WHEN ? = 1 THEN NULL ELSE responsible_instructor_id END,
                    review_reason = CASE WHEN ? = 1 THEN NULL ELSE review_reason END,
                    management_notes = CASE WHEN ? = 1 THEN NULL ELSE management_notes END,
                    reviewed_by = CASE WHEN ? = 1 THEN NULL ELSE reviewed_by END,
                    reviewed_at = CASE WHEN ? = 1 THEN NULL ELSE reviewed_at END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    result_status,
                    failure_reason or None,
                    failed_section or None,
                    examiner_remarks or None,
                    int(retest_required),
                    retest_date,
                    int(additional_training),
                    int(reset_review), int(reset_review), int(reset_review),
                    int(reset_review), int(reset_review), int(reset_review),
                    attempt_id,
                ),
            )
            _audit(
                conn,
                "driving_test_result_updated",
                details={"driving_test_id": attempt_id, "result_status": result_status},
            )
        flash("Driving test result updated.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(_driving_test_detail_return_url(attempt_id))


@app.post("/admin/driving-tests/<int:attempt_id>/quick-result")
@role_required("admin")
def admin_driving_test_quick_result_update(attempt_id):
    next_url = _safe_next_url(request.form.get("next")) or url_for("admin_driving_tests")
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _driving_test_for_update(conn, attempt_id)
            result_status = (request.form.get("result_status") or "").strip().title()
            if result_status not in DRIVING_TEST_STATUSES:
                raise ValueError("Choose a valid test result.")
            failed_section = _driving_test_failed_sections_from_form(
                required=result_status == "Failed"
            )
            reset_review = result_status != "Failed"
            conn.execute(
                """
                UPDATE driving_test_candidates
                SET result_status = ?,
                    failure_reason = CASE WHEN ? = 'Failed' THEN failure_reason ELSE NULL END,
                    failed_section = CASE WHEN ? = 'Failed' THEN ? ELSE NULL END,
                    retest_required = CASE WHEN ? = 'Failed' THEN retest_required ELSE 0 END,
                    retest_date = CASE WHEN ? = 'Failed' THEN retest_date ELSE NULL END,
                    additional_training_required = CASE WHEN ? = 'Failed' THEN additional_training_required ELSE 0 END,
                    responsibility_status = CASE WHEN ? = 1 THEN 'Not reviewed' ELSE responsibility_status END,
                    responsible_instructor_id = CASE WHEN ? = 1 THEN NULL ELSE responsible_instructor_id END,
                    review_reason = CASE WHEN ? = 1 THEN NULL ELSE review_reason END,
                    management_notes = CASE WHEN ? = 1 THEN NULL ELSE management_notes END,
                    reviewed_by = CASE WHEN ? = 1 THEN NULL ELSE reviewed_by END,
                    reviewed_at = CASE WHEN ? = 1 THEN NULL ELSE reviewed_at END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    result_status,
                    result_status, result_status, failed_section or None,
                    result_status, result_status, result_status,
                    int(reset_review), int(reset_review), int(reset_review),
                    int(reset_review), int(reset_review), int(reset_review),
                    attempt_id,
                ),
            )
            _audit(
                conn,
                "driving_test_result_updated",
                details={
                    "driving_test_id": attempt_id,
                    "result_status": result_status,
                    "quick_update": True,
                },
            )
        flash("Driving test result updated.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(next_url)


@app.post("/admin/driving-tests/<int:attempt_id>/review")
@role_required("admin")
def admin_driving_test_review_update(attempt_id):
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = _driving_test_for_update(conn, attempt_id)
            if attempt["result_status"] != "Failed":
                raise ValueError("Instructor responsibility can only be reviewed for a failed result.")
            responsibility_status = (request.form.get("responsibility_status") or "").strip()
            if responsibility_status not in DRIVING_TEST_RESPONSIBILITY_STATUSES:
                raise ValueError("Choose a valid responsibility review status.")
            responsible_instructor_id = int(request.form.get("responsible_instructor_id") or 0) or None
            if responsibility_status in {"Confirmed", "Partially responsible"} and not responsible_instructor_id:
                raise ValueError("Choose the instructor included in this review.")
            if responsibility_status in {"Not reviewed", "Not responsible"}:
                responsible_instructor_id = None
            if responsible_instructor_id:
                history = _driving_test_training_histories(conn, [attempt]).get(attempt_id, [])
                training_instructor_ids = {
                    int(item["instructor_id"]) for item in history
                }
                valid = conn.execute(
                    "SELECT 1 FROM instructors WHERE id = ? AND is_active = 1",
                    (responsible_instructor_id,),
                ).fetchone()
                same_branch = conn.execute(
                    "SELECT 1 FROM instructors WHERE id = ? AND branch_id = ?",
                    (responsible_instructor_id, attempt["branch_id"]),
                ).fetchone()
                if not valid or (
                    responsible_instructor_id not in training_instructor_ids and not same_branch
                ):
                    raise ValueError(
                        "Choose an instructor from the test branch or this candidate's training history."
                    )
            review_reason = _driving_test_text(
                request.form.get("review_reason"), "review reason", 1000,
                required=responsibility_status in {"Confirmed", "Partially responsible"},
            )
            management_notes = _driving_test_text(
                request.form.get("management_notes"), "management notes", 1000
            )
            reviewed = responsibility_status != "Not reviewed"
            conn.execute(
                """
                UPDATE driving_test_candidates
                SET responsibility_status = ?, responsible_instructor_id = ?,
                    review_reason = ?, management_notes = ?, reviewed_by = ?,
                    reviewed_at = CASE WHEN ? = 1 THEN CURRENT_TIMESTAMP ELSE NULL END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    responsibility_status,
                    responsible_instructor_id,
                    review_reason or None,
                    management_notes or None,
                    current_user.id if reviewed else None,
                    int(reviewed),
                    attempt_id,
                ),
            )
            _audit(
                conn,
                "driving_test_failure_reviewed",
                details={
                    "driving_test_id": attempt_id,
                    "responsibility_status": responsibility_status,
                    "responsible_instructor_id": responsible_instructor_id,
                },
            )
        flash("Failure review saved.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(_driving_test_detail_return_url(attempt_id))


@app.route("/admin/booking-insights", methods=["GET", "POST"])
@role_required("admin")
def admin_booking_insights():
    try:
        days = int(request.values.get("days", 90))
    except (TypeError, ValueError):
        days = 90
    if days not in {30, 90, 180, 365}:
        days = 90
    today = datetime.now(IST).date()
    selected_start = (request.values.get("date_from") or "").strip()
    selected_end = (request.values.get("date_to") or "").strip()
    custom_start = None
    custom_end = None
    if selected_start or selected_end:
        try:
            custom_start = date.fromisoformat(selected_start)
            custom_end = date.fromisoformat(selected_end)
            if custom_start > custom_end:
                raise ValueError
            if custom_end > today:
                custom_end = today
                selected_end = today.isoformat()
            if (custom_end - custom_start).days > 365:
                flash("Insight date ranges can cover up to 366 days.", "error")
                custom_start = custom_end = None
                selected_start = selected_end = ""
        except (TypeError, ValueError):
            flash("Choose a valid insight date range.", "error")
            custom_start = custom_end = None
            selected_start = selected_end = ""
    portal_branch_id = _portal_branch_id()
    selected_branch = str(portal_branch_id or "")
    if portal_branch_id is None:
        selected_branch = (request.values.get("branch") or "").strip()
        if selected_branch:
            try:
                selected_branch_id = int(selected_branch)
            except (TypeError, ValueError):
                selected_branch = ""
                selected_branch_id = None
        else:
            selected_branch_id = None
    else:
        selected_branch_id = portal_branch_id
    selected_instructor = (request.values.get("instructor") or "").strip()
    try:
        selected_instructor_id = int(selected_instructor) if selected_instructor else None
    except (TypeError, ValueError):
        selected_instructor = ""
        selected_instructor_id = None
    analysis = None
    with get_db() as conn:
        if selected_branch_id is not None:
            branch_exists = conn.execute(
                "SELECT 1 FROM branches WHERE id = ?", (selected_branch_id,)
            ).fetchone()
            if not branch_exists:
                selected_branch = ""
                selected_branch_id = None if portal_branch_id is None else portal_branch_id
        instructor_params = []
        instructor_where = ""
        if portal_branch_id is not None:
            instructor_where = "WHERE i.branch_id = ?"
            instructor_params.append(portal_branch_id)
        instructors = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT i.id, i.name, i.branch_id, br.name AS branch_name
                FROM instructors i
                JOIN branches br ON br.id = i.branch_id
                {instructor_where}
                ORDER BY i.is_active DESC, i.name, br.name
                """,
                instructor_params,
            ).fetchall()
        ]
        allowed_instructor_ids = {int(item["id"]) for item in instructors}
        if (
            selected_instructor_id is not None
            and (
                selected_instructor_id not in allowed_instructor_ids
                or (
                    selected_branch_id is not None
                    and next(
                        int(item["branch_id"])
                        for item in instructors
                        if int(item["id"]) == selected_instructor_id
                    ) != int(selected_branch_id)
                )
            )
        ):
            selected_instructor = ""
            selected_instructor_id = None
        insights = _booking_insights_data(
            conn,
            days,
            selected_branch_id,
            custom_start,
            custom_end,
            selected_instructor_id,
        )
        if portal_branch_id is None:
            branches = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, name FROM branches WHERE is_active = 1 ORDER BY name"
                ).fetchall()
            ]
        else:
            branches = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, name FROM branches WHERE id = ?", (portal_branch_id,)
                ).fetchall()
            ]
        if request.method == "POST":
            try:
                analysis = generate_booking_insights(insights)
                _audit(
                    conn,
                    "gemini_booking_insights_generated",
                    details={
                        "days": insights["period"]["days"],
                        "branch_id": selected_branch_id,
                        "instructor_id": selected_instructor_id,
                        "aggregate_only": True,
                    },
                )
            except GeminiInsightsError as exc:
                flash(str(exc), "error")
    total = max(1, int(insights["totals"]["bookings"] or 0))
    change = insights["totals"]["bookings"] - insights["totals"]["previous_period_bookings"]
    return render_template(
        "booking_insights.html",
        insights=insights,
        analysis=analysis,
        gemini_ready=gemini_configured(),
        openai_chat_ready=openai_chat_configured(),
        selected_days=days,
        selected_branch=selected_branch,
        selected_instructor=selected_instructor,
        selected_date_from=selected_start,
        selected_date_to=selected_end,
        branches=branches,
        instructors=instructors,
        booking_change=change,
        cancellation_rate=round(insights["totals"]["cancelled"] * 100 / total, 1),
        no_show_rate=round(insights["totals"]["no_show"] * 100 / total, 1),
    )


@app.post("/admin/booking-insights/chat")
@role_required("admin")
def admin_booking_insights_chat():
    payload = request.get_json(silent=True) or {}
    try:
        days = int(payload.get("days", 90))
    except (TypeError, ValueError):
        days = 90
    if days not in {30, 90, 180, 365}:
        days = 90
    portal_branch_id = _portal_branch_id()
    branch_id = portal_branch_id
    if portal_branch_id is None and str(payload.get("branch") or "").strip():
        try:
            branch_id = int(payload["branch"])
        except (TypeError, ValueError):
            return jsonify({"error": "Choose a valid branch."}), 400
    instructor_id = None
    if str(payload.get("instructor") or "").strip():
        try:
            instructor_id = int(payload["instructor"])
        except (TypeError, ValueError):
            return jsonify({"error": "Choose a valid instructor."}), 400
    start_date = None
    end_date = None
    raw_start = str(payload.get("date_from") or "").strip()
    raw_end = str(payload.get("date_to") or "").strip()
    if raw_start or raw_end:
        try:
            start_date = date.fromisoformat(raw_start)
            end_date = date.fromisoformat(raw_end)
            today = datetime.now(IST).date()
            if start_date > end_date or end_date > today or (end_date - start_date).days > 365:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"error": "Choose a valid date range up to 366 days."}), 400
    with get_db() as conn:
        if branch_id is not None and not conn.execute(
            "SELECT 1 FROM branches WHERE id = ?", (branch_id,)
        ).fetchone():
            return jsonify({"error": "Choose a valid branch."}), 400
        if instructor_id is not None:
            instructor = conn.execute(
                "SELECT branch_id FROM instructors WHERE id = ?", (instructor_id,)
            ).fetchone()
            if not instructor or (
                branch_id is not None and int(instructor["branch_id"]) != int(branch_id)
            ):
                return jsonify({"error": "Choose a valid instructor."}), 400
        insights = _booking_insights_data(
            conn, days, branch_id, start_date, end_date, instructor_id
        )
        try:
            answer = generate_openai_booking_chat(
                insights,
                payload.get("question"),
                payload.get("history") if isinstance(payload.get("history"), list) else [],
            )
        except OpenAIBookingChatError as exc:
            return jsonify({"error": str(exc)}), 400
        _audit(
            conn,
            "openai_booking_insights_question",
            details={
                "days": insights["period"]["days"],
                "branch_id": branch_id,
                "instructor_id": instructor_id,
                "aggregate_only": True,
            },
        )
    return jsonify({"answer": answer})


@app.get("/exports/appointments.csv")
@permission_required("export_appointments")
def export_appointments_csv():
    clauses = []
    params = []
    if current_user.role == "instructor":
        clauses.append("b.instructor_id = ?")
        params.append(current_user.instructor_id)
    elif _portal_branch_id() is not None:
        clauses.append("b.branch_id = ?")
        params.append(_portal_branch_id())
    # Match the Booking Register's cutoff for imported Smart Scheduling recurrences.
    clauses.append(
        "(b.source_reference IS NULL OR b.source_reference NOT LIKE ? "
        "OR b.target_date <= ?)"
    )
    params.extend(("smart:%", "2026-12-31"))

    with get_db() as conn:
        bookings = _booking_rows(
            conn,
            " AND ".join(clauses),
            params,
            "b.target_date DESC, b.start_time DESC",
        )
        _audit(
            conn,
            "appointments_exported",
            details={"record_count": len(bookings)},
        )
    rows = [
        (
            booking["id"],
            booking["target_date"],
            friendly_time(booking["start_time"]),
            friendly_time(booking["end_time"]),
            (booking["client_profile_name"] or "").strip() or booking["student_name"],
            booking["admission_number"],
            booking["service_name"],
            booking["machine_code"],
            booking["instructor_name"],
            booking["branch_name"],
            booking["validation_status"],
            booking["service_price_cents"] / 100,
            booking["currency"],
        )
        for booking in bookings
    ]
    return _csv_response(
        f"a2z-appointments-{datetime.now(IST).date().isoformat()}.csv",
        (
            "Booking ID",
            "Date",
            "Start (IST)",
            "End (IST)",
            "Client Name",
            "Admission Number",
            "Services",
            "Equipment",
            "Instructor",
            "Branch",
            "Status",
            "Price",
            "Currency",
        ),
        rows,
    )


@app.get("/exports/clients.csv")
@permission_required("export_clients")
def export_clients_csv():
    params = []
    scope = ""
    if current_user.role == "instructor":
        scope = """
            AND EXISTS (
                SELECT 1 FROM student_instructor_assignments a
                WHERE a.student_user_id = u.id AND a.instructor_id = ?
                  AND a.is_active = 1
            )
        """
        params.append(current_user.instructor_id)
    elif _portal_branch_id() is not None:
        scope = " AND u.branch_id = ?"
        params.append(_portal_branch_id())
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT u.id, u.full_name, u.email, u.phone, br.name AS branch_name,
                   cp.secondary_email, cp.secondary_phone, cp.birthday,
                   cp.gender, cp.street, cp.city, cp.zip_code,
                   u.is_active, COALESCE(cp.reminders_enabled, 1) AS reminders_enabled,
                   COALESCE(cp.preferred_channel, br.reminder_channel, 'email')
                       AS preferred_channel
            FROM users u
            LEFT JOIN branches br ON br.id = u.branch_id
            LEFT JOIN client_profiles cp ON cp.user_id = u.id
            WHERE u.role = 'student' {scope}
            ORDER BY lower(u.full_name)
            """,
            params,
        ).fetchall()
        _audit(conn, "clients_exported", details={"record_count": len(rows)})
    return _csv_response(
        f"a2z-clients-{datetime.now(IST).date().isoformat()}.csv",
        (
            "Client ID",
            "Name",
            "Email",
            "Secondary Email",
            "Mobile",
            "Secondary Mobile",
            "Birthday",
            "Gender",
            "Street",
            "City",
            "Postcode",
            "Branch",
            "Active",
            "Reminders",
            "Channel",
        ),
        [
            (
                row["id"],
                row["full_name"],
                row["email"],
                row["secondary_email"],
                row["phone"],
                row["secondary_phone"],
                row["birthday"],
                row["gender"],
                row["street"],
                row["city"],
                row["zip_code"],
                row["branch_name"],
                "Yes" if row["is_active"] else "No",
                "Enabled" if row["reminders_enabled"] else "Disabled",
                row["preferred_channel"].title(),
            )
            for row in rows
        ],
    )


@app.route("/clients/import", methods=["GET", "POST"])
@super_admin_required
def import_clients_view():
    if request.method == "POST":
        upload = request.files.get("client_file")
        if not upload or not upload.filename:
            flash("Choose an Excel client file.", "error")
            return redirect(url_for("import_clients_view"))
        if Path(upload.filename).suffix.lower() != ".xlsx":
            flash("Client imports must use an .xlsx file.", "error")
            return redirect(url_for("import_clients_view"))
        import_dir = Path(app.instance_path) / "imports"
        import_dir.mkdir(parents=True, exist_ok=True)
        source = import_dir / f"clients-{secrets.token_hex(8)}.xlsx"
        try:
            upload.save(source)
            added, updated = import_clients(source)
            with get_db() as conn:
                _audit(conn, "clients_imported", details={"added": added, "updated": updated})
            flash(f"Client import complete: {added} added and {updated} updated.", "success")
            return redirect(url_for("clients_directory"))
        except (ValueError, OSError, sqlite3.Error) as exc:
            flash(str(exc), "error")
        finally:
            source.unlink(missing_ok=True)
    return render_template("client_import.html")


@app.get("/admin/backups/download")
@super_admin_required
def download_database_backup():
    try:
        target = create_backup(
            once_per_day=False,
            retain=int(os.environ.get("A2Z_BACKUP_RETENTION", "30")),
        )
    except (BackupError, OSError, sqlite3.Error):
        app.logger.exception("Administrator database backup failed")
        abort(503, description="The database backup could not be created. Try again shortly.")
    if target is None:
        abort(503, description="The configured database is not available for backup.")
    with get_db() as conn:
        _audit(conn, "database_backup_downloaded", details={"file": target.name})
    return send_file(target, as_attachment=True, download_name=target.name)


@app.get("/exports/activity.csv")
@super_admin_required
def export_activity_csv():
    with get_db() as conn:
        rows = conn.execute(
            """SELECT ae.id, ae.created_at, ae.event_type, ae.booking_id,
                      COALESCE(u.full_name, u.username, 'System') AS actor,
                      ae.details
               FROM audit_events ae LEFT JOIN users u ON u.id=ae.actor_user_id
               ORDER BY ae.created_at DESC, ae.id DESC"""
        ).fetchall()
    return _csv_response(
        "a2z-activity-log.csv",
        ("ID", "Date", "Activity", "Booking ID", "Actor", "Details"),
        [(row["id"], row["created_at"], row["event_type"], row["booking_id"] or "", row["actor"], row["details"] or "") for row in rows],
    )


def _branch_management_values(payload):
    name = " ".join((payload.get("name") or "").split())
    address = " ".join((payload.get("address") or "").split())
    phone = _optional_phone(payload.get("phone"))
    timezone_name = (payload.get("timezone") or "").strip()
    currency = (payload.get("currency") or "").strip().upper()
    reminder_channel = (payload.get("reminder_channel") or "").strip().lower()
    allowed_timezones = {value for value, _label in BRANCH_TIMEZONE_OPTIONS}
    allowed_currencies = {value for value, _label in BRANCH_CURRENCY_OPTIONS}

    if len(name) < 2 or len(name) > 100:
        raise ValueError("Enter a branch name between 2 and 100 characters.")
    if len(address) > 300:
        raise ValueError("Keep the branch address under 300 characters.")
    if timezone_name not in allowed_timezones:
        raise ValueError("Choose a supported branch timezone.")
    if currency not in allowed_currencies:
        raise ValueError("Choose a supported branch currency.")
    if reminder_channel not in {"email", "sms"}:
        raise ValueError("Choose email or SMS as the reminder channel.")
    return {
        "name": name,
        "address": address or None,
        "phone": phone,
        "timezone": timezone_name,
        "currency": currency,
        "reminder_channel": reminder_channel,
    }


def _equipment_management_values(payload):
    machine_code = " ".join((payload.get("machine_code") or "").split()).upper()
    category = " ".join((payload.get("category") or "").split())
    location = " ".join((payload.get("location") or "").split())
    if (
        len(machine_code) < 2
        or len(machine_code) > 80
        or not re.fullmatch(r"[A-Z0-9][A-Z0-9 ._()/&+-]*", machine_code)
    ):
        raise ValueError(
            "Equipment code must be 2–80 letters, numbers, spaces or common separators."
        )
    if len(category) < 2 or len(category) > 100:
        raise ValueError("Enter an equipment category between 2 and 100 characters.")
    if len(location) > 160:
        raise ValueError("Keep the equipment location under 160 characters.")
    return {
        "machine_code": machine_code,
        "category": category,
        "location": location or None,
    }


def _admin_resources_context(conn):
    today = datetime.now(IST).date().isoformat()
    branches = [
        dict(row)
        for row in conn.execute(
            """
            SELECT br.*,
                   (
                       SELECT count(*) FROM machines m
                       WHERE m.branch_id = br.id AND m.is_active = 1
                   ) AS active_machine_count,
                   (
                       SELECT count(*) FROM instructors i
                       WHERE i.branch_id = br.id AND i.is_active = 1
                   ) AS active_instructor_count,
                   (
                       SELECT count(*) FROM services s
                       WHERE s.branch_id = br.id AND s.is_active = 1
                   ) AS active_service_count,
                   (
                       SELECT count(*) FROM bookings b
                       WHERE b.branch_id = br.id AND b.target_date >= ?
                         AND b.validation_status IN ('Pending', 'Approved')
                   ) AS active_future_booking_count
            FROM branches br
            ORDER BY br.is_active DESC, lower(br.name)
            """,
            (today,),
        ).fetchall()
    ]
    machines = [
        dict(row)
        for row in conn.execute(
            """
            SELECT m.*, br.name AS branch_name, br.is_active AS branch_is_active,
                   (
                       SELECT count(*) FROM service_machines sm
                       WHERE sm.machine_id = m.id
                   ) AS service_count,
                   (
                       SELECT count(*) FROM bookings b
                       WHERE b.machine_id = m.id
                   ) AS booking_count,
                   (
                       SELECT count(*) FROM bookings b
                       WHERE b.machine_id = m.id AND b.target_date >= ?
                         AND b.validation_status IN ('Pending', 'Approved')
                   ) AS active_future_booking_count
            FROM machines m
            JOIN branches br ON br.id = m.branch_id
            ORDER BY m.is_active DESC, br.is_active DESC, lower(br.name),
                     lower(m.category), lower(m.machine_code)
            """,
            (today,),
        ).fetchall()
    ]
    if _portal_branch_id() is not None:
        portal_id = _portal_branch_id()
        branches = [item for item in branches if item["id"] == portal_id]
        machines = [item for item in machines if item["branch_id"] == portal_id]
    return {
        "branches": branches,
        "machines": machines,
        "timezone_options": BRANCH_TIMEZONE_OPTIONS,
        "currency_options": BRANCH_CURRENCY_OPTIONS,
    }


@app.get("/admin/resources")
@role_required("admin")
def admin_resources():
    with get_db() as conn:
        context = _admin_resources_context(conn)
    return render_template("admin_resources.html", **context)


@app.post("/admin/resources/branches")
@super_admin_required
def admin_branch_create():
    try:
        values = _branch_management_values(request.form)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            duplicate = conn.execute(
                "SELECT 1 FROM branches WHERE lower(name) = lower(?)",
                (values["name"],),
            ).fetchone()
            if duplicate:
                raise ValueError("A branch with that name already exists.")
            branch_id = conn.execute(
                """
                INSERT INTO branches
                    (name, address, phone, timezone, currency,
                     reminder_channel, is_active)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    values["name"],
                    values["address"],
                    values["phone"],
                    values["timezone"],
                    values["currency"],
                    values["reminder_channel"],
                ),
            ).lastrowid
            _audit(
                conn,
                "branch_created",
                details={"branch_id": branch_id, "name": values["name"]},
            )
        flash("Branch created.", "success")
        return redirect(url_for("admin_resources", _anchor=f"branch-{branch_id}"))
    except (sqlite3.IntegrityError, TypeError, ValueError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin_resources", _anchor="new-branch"))


@app.post("/admin/resources/branches/<int:branch_id>/edit")
@super_admin_required
def admin_branch_update(branch_id):
    try:
        values = _branch_management_values(request.form)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            branch = conn.execute(
                "SELECT * FROM branches WHERE id = ?", (branch_id,)
            ).fetchone()
            if not branch:
                abort(404)
            duplicate = conn.execute(
                """
                SELECT 1 FROM branches
                WHERE id != ? AND lower(name) = lower(?)
                """,
                (branch_id, values["name"]),
            ).fetchone()
            if duplicate:
                raise ValueError("A branch with that name already exists.")
            conn.execute(
                """
                UPDATE branches
                SET name = ?, address = ?, phone = ?, timezone = ?,
                    currency = ?, reminder_channel = ?
                WHERE id = ?
                """,
                (
                    values["name"],
                    values["address"],
                    values["phone"],
                    values["timezone"],
                    values["currency"],
                    values["reminder_channel"],
                    branch_id,
                ),
            )
            _audit(
                conn,
                "branch_updated",
                details={
                    "branch_id": branch_id,
                    "old_name": branch["name"],
                    "new_name": values["name"],
                },
            )
        flash("Branch details updated.", "success")
    except (sqlite3.IntegrityError, TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin_resources", _anchor=f"branch-{branch_id}"))


@app.post("/admin/resources/branches/<int:branch_id>/toggle")
@super_admin_required
def admin_branch_toggle(branch_id):
    today = datetime.now(IST).date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        branch = conn.execute(
            "SELECT * FROM branches WHERE id = ?", (branch_id,)
        ).fetchone()
        if not branch:
            abort(404)
        deactivating = bool(branch["is_active"])
        if deactivating:
            active_future = conn.execute(
                """
                SELECT count(*) FROM bookings
                WHERE branch_id = ? AND target_date >= ?
                  AND validation_status IN ('Pending', 'Approved')
                """,
                (branch_id, today),
            ).fetchone()[0]
            if active_future:
                flash(
                    "Cancel, complete or move this branch's future appointments before archiving it.",
                    "warning",
                )
                return redirect(
                    url_for("admin_resources", _anchor=f"branch-{branch_id}")
                )
            dependencies = conn.execute(
                """
                SELECT
                    (SELECT count(*) FROM machines
                     WHERE branch_id = ? AND is_active = 1) AS machines,
                    (SELECT count(*) FROM instructors
                     WHERE branch_id = ? AND is_active = 1) AS instructors,
                    (SELECT count(*) FROM services
                     WHERE branch_id = ? AND is_active = 1) AS services
                """,
                (branch_id, branch_id, branch_id),
            ).fetchone()
            if any(dependencies):
                flash(
                    "Archive this branch's active services, instructors and equipment first.",
                    "warning",
                )
                return redirect(
                    url_for("admin_resources", _anchor=f"branch-{branch_id}")
                )
        next_active = 0 if deactivating else 1
        conn.execute(
            "UPDATE branches SET is_active = ? WHERE id = ?",
            (next_active, branch_id),
        )
        _audit(
            conn,
            "branch_archived" if deactivating else "branch_reactivated",
            details={"branch_id": branch_id},
        )
    flash(
        "Branch archived. Historical records are retained."
        if deactivating
        else "Branch reactivated.",
        "success",
    )
    return redirect(url_for("admin_resources", _anchor=f"branch-{branch_id}"))


@app.post("/admin/resources/equipment")
@role_required("admin")
def admin_equipment_create():
    try:
        values = _equipment_management_values(request.form)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            branch_id = _validate_branch(conn, request.form.get("branch_id"))
            duplicate = conn.execute(
                "SELECT 1 FROM machines WHERE lower(machine_code) = lower(?)",
                (values["machine_code"],),
            ).fetchone()
            if duplicate:
                raise ValueError("Equipment with that code already exists.")
            machine_id = conn.execute(
                """
                INSERT INTO machines
                    (machine_code, category, location, branch_id, is_active)
                VALUES (?, ?, ?, ?, 1)
                """,
                (
                    values["machine_code"],
                    values["category"],
                    values["location"],
                    branch_id,
                ),
            ).lastrowid
            _audit(
                conn,
                "equipment_created",
                details={
                    "machine_id": machine_id,
                    "machine_code": values["machine_code"],
                    "branch_id": branch_id,
                },
            )
        flash("Equipment added.", "success")
        return redirect(
            url_for("admin_resources", _anchor=f"equipment-{machine_id}")
        )
    except (sqlite3.IntegrityError, TypeError, ValueError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin_resources", _anchor="new-equipment"))


@app.post("/admin/resources/equipment/<int:machine_id>/edit")
@role_required("admin")
def admin_equipment_update(machine_id):
    try:
        values = _equipment_management_values(request.form)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            machine = conn.execute(
                "SELECT * FROM machines WHERE id = ?", (machine_id,)
            ).fetchone()
            if not machine:
                abort(404)
            _require_branch_access(machine["branch_id"])
            branch_id = _validate_branch(conn, request.form.get("branch_id", ""))
            branch = conn.execute(
                "SELECT id, is_active FROM branches WHERE id = ?", (branch_id,)
            ).fetchone()
            if not branch:
                raise ValueError("Choose a valid branch.")
            if branch_id != machine["branch_id"] and not branch["is_active"]:
                raise ValueError("Move equipment only to an active branch.")
            if machine["is_active"] and not branch["is_active"]:
                raise ValueError("Active equipment must belong to an active branch.")
            duplicate = conn.execute(
                """
                SELECT 1 FROM machines
                WHERE id != ? AND lower(machine_code) = lower(?)
                """,
                (machine_id, values["machine_code"]),
            ).fetchone()
            if duplicate:
                raise ValueError("Equipment with that code already exists.")
            if branch_id != machine["branch_id"]:
                booking_count = conn.execute(
                    "SELECT count(*) FROM bookings WHERE machine_id = ?",
                    (machine_id,),
                ).fetchone()[0]
                if booking_count:
                    raise ValueError(
                        "Equipment with appointment history cannot move to another branch."
                    )
                service_count = conn.execute(
                    "SELECT count(*) FROM service_machines WHERE machine_id = ?",
                    (machine_id,),
                ).fetchone()[0]
                if service_count:
                    raise ValueError(
                        "Remove this equipment from its services before moving it to another branch."
                    )
            conn.execute(
                """
                UPDATE machines
                SET machine_code = ?, category = ?, location = ?, branch_id = ?
                WHERE id = ?
                """,
                (
                    values["machine_code"],
                    values["category"],
                    values["location"],
                    branch_id,
                    machine_id,
                ),
            )
            _audit(
                conn,
                "equipment_updated",
                details={
                    "machine_id": machine_id,
                    "old_branch_id": machine["branch_id"],
                    "new_branch_id": branch_id,
                },
            )
        flash("Equipment details updated.", "success")
    except (sqlite3.IntegrityError, TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(
        url_for("admin_resources", _anchor=f"equipment-{machine_id}")
    )


@app.post("/admin/resources/equipment/<int:machine_id>/toggle")
@role_required("admin")
def admin_equipment_toggle(machine_id):
    today = datetime.now(IST).date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        machine = conn.execute(
            """
            SELECT m.*, br.is_active AS branch_is_active
            FROM machines m
            JOIN branches br ON br.id = m.branch_id
            WHERE m.id = ?
            """,
            (machine_id,),
        ).fetchone()
        if not machine:
            abort(404)
        _require_branch_access(machine["branch_id"])
        deactivating = bool(machine["is_active"])
        if deactivating:
            active_future = conn.execute(
                """
                SELECT count(*) FROM bookings
                WHERE machine_id = ? AND target_date >= ?
                  AND validation_status IN ('Pending', 'Approved')
                """,
                (machine_id, today),
            ).fetchone()[0]
            if active_future:
                flash(
                    "Cancel, complete or move this equipment's future appointments before archiving it.",
                    "warning",
                )
                return redirect(
                    url_for("admin_resources", _anchor=f"equipment-{machine_id}")
                )
            unsupported_service = conn.execute(
                """
                SELECT s.name
                FROM services s
                JOIN service_machines sm ON sm.service_id = s.id
                WHERE sm.machine_id = ? AND s.is_active = 1
                  AND NOT EXISTS (
                      SELECT 1
                      FROM service_machines alternative
                      JOIN machines other ON other.id = alternative.machine_id
                      WHERE alternative.service_id = s.id
                        AND alternative.machine_id != ?
                        AND other.is_active = 1
                  )
                ORDER BY lower(s.name)
                LIMIT 1
                """,
                (machine_id, machine_id),
            ).fetchone()
            if unsupported_service:
                flash(
                    f"Keep this equipment active until {unsupported_service['name']} "
                    "has another active compatible machine or is archived.",
                    "warning",
                )
                return redirect(
                    url_for("admin_resources", _anchor=f"equipment-{machine_id}")
                )
        elif not machine["branch_is_active"]:
            flash("Reactivate the equipment's branch first.", "warning")
            return redirect(
                url_for("admin_resources", _anchor=f"equipment-{machine_id}")
            )
        next_active = 0 if deactivating else 1
        conn.execute(
            "UPDATE machines SET is_active = ? WHERE id = ?",
            (next_active, machine_id),
        )
        _audit(
            conn,
            "equipment_archived" if deactivating else "equipment_reactivated",
            details={"machine_id": machine_id},
        )
    flash(
        "Equipment archived. Historical appointments are retained."
        if deactivating
        else "Equipment reactivated.",
        "success",
    )
    return redirect(
        url_for("admin_resources", _anchor=f"equipment-{machine_id}")
    )


def _money_to_cents(value):
    try:
        amount = Decimal(str(value or "0")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError):
        raise ValueError("Enter a valid price.") from None
    if amount < 0 or amount > Decimal("1000000"):
        raise ValueError("Enter a price between 0 and 1,000,000.")
    return int(amount * 100)


def _currency_code(value):
    currency = (value or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Enter a three-letter currency code, such as INR or GBP.")
    return currency


def _service_field_values(form, *, default_sort_order):
    label = " ".join((form.get("label") or "").split())
    field_type = (form.get("field_type") or "text").strip().lower()
    allowed_types = {"text", "textarea", "select", "checkbox", "file"}
    if len(label) < 2 or len(label) > 120:
        raise ValueError("Enter a field label between 2 and 120 characters.")
    if field_type not in allowed_types:
        raise ValueError("Choose a supported field type.")

    options = [
        line.strip()
        for line in (form.get("options") or "").splitlines()
        if line.strip()
    ]
    if len(options) > 50 or any(len(option) > 120 for option in options):
        raise ValueError("Use no more than 50 dropdown choices of 120 characters each.")
    if field_type == "select" and not options:
        raise ValueError("Add at least one choice for a dropdown field.")

    duration_adjustment = int(form.get("duration_adjustment_minutes", "0"))
    if (
        duration_adjustment < 0
        or duration_adjustment > 120
        or duration_adjustment % 30
    ):
        raise ValueError("Duration changes must use 30-minute steps up to 2 hours.")
    price_adjustment = _money_to_cents(form.get("price_adjustment"))

    raw_sort_order = (form.get("sort_order") or "").strip()
    sort_order = int(raw_sort_order) if raw_sort_order else int(default_sort_order)
    if sort_order < 0 or sort_order > 10000:
        raise ValueError("Question order must be between 0 and 10,000.")

    return {
        "label": label,
        "field_type": field_type,
        "help_text": (form.get("help_text") or "").strip()[:300] or None,
        "placeholder": (form.get("placeholder") or "").strip()[:200] or None,
        "is_required": 1 if form.get("is_required") == "1" else 0,
        "options_json": (
            json.dumps(options, ensure_ascii=False)
            if field_type == "select"
            else None
        ),
        "price_adjustment_cents": price_adjustment,
        "duration_adjustment_minutes": duration_adjustment,
        "sort_order": sort_order,
    }


def _require_service_access(conn, service_id):
    service = conn.execute(
        "SELECT id, branch_id FROM services WHERE id = ?", (service_id,)
    ).fetchone()
    if not service:
        abort(404)
    _require_branch_access(service["branch_id"])
    return service


def _service_management_context(conn):
    services = [
        dict(row)
        for row in conn.execute(
            """
            SELECT s.*, br.name AS branch_name
            FROM services s JOIN branches br ON br.id = s.branch_id
            ORDER BY s.is_active DESC, br.name, lower(s.name)
            """
        ).fetchall()
    ]
    for service in services:
        service["machine_ids"] = [
            row["machine_id"]
            for row in conn.execute(
                "SELECT machine_id FROM service_machines WHERE service_id = ?",
                (service["id"],),
            ).fetchall()
        ]
        service["instructor_ids"] = [
            row["instructor_id"]
            for row in conn.execute(
                "SELECT instructor_id FROM service_instructors WHERE service_id = ?",
                (service["id"],),
            ).fetchall()
        ]
        service["weekday_numbers"] = {
            int(value)
            for value in (service["available_weekdays"] or "").split(",")
            if value.strip().isdigit()
        }
        service["intake_fields"] = []
        for row in conn.execute(
            """
            SELECT * FROM service_intake_fields
            WHERE service_id = ?
            ORDER BY sort_order, id
            """,
            (service["id"],),
        ).fetchall():
            field = dict(row)
            try:
                options = json.loads(field["options_json"] or "[]")
            except (TypeError, ValueError, json.JSONDecodeError):
                options = []
            field["options_text"] = "\n".join(
                str(option) for option in options if str(option).strip()
            )
            service["intake_fields"].append(field)
    branches = [
        dict(row)
        for row in conn.execute(
            """
            SELECT id, name, currency
            FROM branches WHERE is_active = 1 ORDER BY name
            """
        ).fetchall()
    ]
    machines = [
        dict(row)
        for row in conn.execute(
            """
            SELECT m.id, m.machine_code, m.category, m.branch_id,
                   br.name AS branch_name
            FROM machines m JOIN branches br ON br.id = m.branch_id
            WHERE m.is_active = 1
            ORDER BY br.name, m.category, m.machine_code
            """
        ).fetchall()
    ]
    instructors = [
        dict(row)
        for row in conn.execute(
            """
            SELECT i.id, i.name, i.branch_id, br.name AS branch_name
            FROM instructors i JOIN branches br ON br.id = i.branch_id
            WHERE i.is_active = 1 AND i.verification_status = 'verified'
            ORDER BY br.name, lower(i.name)
            """
        ).fetchall()
    ]
    portal_branch_id = _portal_branch_id()
    if portal_branch_id is not None:
        services = [
            item for item in services
            if int(item["branch_id"]) == int(portal_branch_id)
        ]
        branches = [
            item for item in branches
            if int(item["id"]) == int(portal_branch_id)
        ]
        machines = [
            item for item in machines
            if int(item["branch_id"]) == int(portal_branch_id)
        ]
        instructors = [
            item for item in instructors
            if int(item["branch_id"]) == int(portal_branch_id)
        ]
    return {
        "services": services,
        "branches": branches,
        "machines": machines,
        "instructors": instructors,
        "day_names": DAY_NAMES,
    }


@app.route("/admin/services", methods=["GET", "POST"])
@role_required("admin")
def admin_services():
    if request.method == "POST":
        try:
            raw_service_id = request.form.get("service_id", "")
            service_id = int(raw_service_id) if raw_service_id else None
            if service_id is not None and service_id < 1:
                raise ValueError("Choose a valid course.")
            name = " ".join((request.form.get("name") or "").split())
            description = (request.form.get("description") or "").strip()
            category = " ".join((request.form.get("category") or "").split())
            branch_value = request.form.get("branch_id")
            duration = int(request.form.get("duration_minutes", ""))
            price_cents = _money_to_cents(request.form.get("price"))
            raw_currency = request.form.get("currency")
            buffer_before = int(request.form.get("buffer_before_minutes", "0"))
            buffer_after = int(request.form.get("buffer_after_minutes", "0"))
            color = (request.form.get("color") or "#C8141B").strip().upper()
            weekdays = sorted(
                {
                    int(value)
                    for value in request.form.getlist("weekday")
                    if value.isdigit()
                }
            )
            if len(name) < 2 or len(name) > 100:
                raise ValueError("Enter a course name between 2 and 100 characters.")
            if len(description) > 600 or len(category) > 100:
                raise ValueError("Keep the description and category concise.")
            if duration < 30 or duration > 240 or duration % 30:
                raise ValueError("Course duration must use 30-minute steps up to 4 hours.")
            if (
                buffer_before not in range(0, 121, 5)
                or buffer_after not in range(0, 121, 5)
            ):
                raise ValueError("Padding must use 5-minute steps up to 2 hours.")
            if not re.fullmatch(r"#[0-9A-F]{6}", color):
                raise ValueError("Choose a valid course colour.")
            if not weekdays or any(value not in range(7) for value in weekdays):
                raise ValueError("Choose at least one bookable weekday.")
            machine_ids = sorted(
                {
                    int(value)
                    for value in request.form.getlist("machine_id")
                    if value.isdigit()
                }
            )
            instructor_ids = sorted(
                {
                    int(value)
                    for value in request.form.getlist("instructor_id")
                    if value.isdigit()
                }
            )
            if not machine_ids:
                raise ValueError("Choose at least one compatible piece of equipment.")
            with get_db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                branch_id = _validate_branch(conn, branch_value)
                if raw_currency:
                    currency = _currency_code(raw_currency)
                else:
                    currency = conn.execute(
                        "SELECT currency FROM branches WHERE id = ?", (branch_id,)
                    ).fetchone()["currency"]
                existing_service = None
                if service_id is not None:
                    existing_service = conn.execute(
                        "SELECT id, branch_id FROM services WHERE id = ?",
                        (service_id,),
                    ).fetchone()
                    if not existing_service:
                        abort(404)
                    _require_branch_access(existing_service["branch_id"])
                    if existing_service["branch_id"] != branch_id:
                        future_appointment = conn.execute(
                            """
                            SELECT 1
                            FROM bookings b
                            WHERE b.target_date >= ?
                              AND b.validation_status IN (?, ?)
                              AND (
                                  b.service_id = ?
                                  OR EXISTS (
                                      SELECT 1 FROM booking_services bs
                                      WHERE bs.booking_id = b.id
                                        AND bs.service_id = ?
                                  )
                              )
                            LIMIT 1
                            """,
                            (
                                datetime.now(IST).date().isoformat(),
                                *ACTIVE_BOOKING_STATUSES,
                                service_id,
                                service_id,
                            ),
                        ).fetchone()
                        if future_appointment:
                            raise ValueError(
                                "Cancel or finish this course's future active "
                                "appointments before changing its branch."
                            )
                if machine_ids:
                    placeholders = ",".join("?" for _ in machine_ids)
                    count = conn.execute(
                        f"""
                        SELECT count(*) FROM machines
                        WHERE id IN ({placeholders}) AND branch_id = ? AND is_active = 1
                        """,
                        (*machine_ids, branch_id),
                    ).fetchone()[0]
                    if count != len(machine_ids):
                        raise ValueError("Choose equipment from the course branch.")
                if instructor_ids:
                    placeholders = ",".join("?" for _ in instructor_ids)
                    count = conn.execute(
                        f"""
                        SELECT count(*) FROM instructors
                        WHERE id IN ({placeholders}) AND branch_id = ?
                          AND is_active = 1 AND verification_status = 'verified'
                        """,
                        (*instructor_ids, branch_id),
                    ).fetchone()[0]
                    if count != len(instructor_ids):
                        raise ValueError("Choose verified instructors from the course branch.")
                values = (
                    branch_id,
                    name,
                    description or None,
                    category or None,
                    duration,
                    price_cents,
                    currency,
                    buffer_before,
                    buffer_after,
                    color,
                    ",".join(str(value) for value in weekdays),
                    1 if request.form.get("requires_approval") == "1" else 0,
                    1 if request.form.get("is_active") == "1" else 0,
                )
                if service_id:
                    cursor = conn.execute(
                        """
                        UPDATE services SET branch_id = ?, name = ?,
                            description = ?, category = ?, duration_minutes = ?,
                            price_cents = ?, currency = ?, buffer_before_minutes = ?,
                            buffer_after_minutes = ?, color = ?,
                            available_weekdays = ?, requires_approval = ?,
                            is_active = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (*values, service_id),
                    )
                    if not cursor.rowcount:
                        abort(404)
                else:
                    cursor = conn.execute(
                        """
                        INSERT INTO services
                            (branch_id, name, description, category,
                             duration_minutes, price_cents, currency,
                             buffer_before_minutes, buffer_after_minutes,
                             color, available_weekdays, requires_approval,
                             is_active)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        values,
                    )
                    service_id = cursor.lastrowid
                conn.execute(
                    "DELETE FROM service_machines WHERE service_id = ?", (service_id,)
                )
                conn.execute(
                    "DELETE FROM service_instructors WHERE service_id = ?", (service_id,)
                )
                conn.executemany(
                    """
                    INSERT INTO service_machines (service_id, machine_id)
                    VALUES (?, ?)
                    """,
                    [(service_id, machine_id) for machine_id in machine_ids],
                )
                conn.executemany(
                    """
                    INSERT INTO service_instructors (service_id, instructor_id)
                    VALUES (?, ?)
                    """,
                    [(service_id, instructor_id) for instructor_id in instructor_ids],
                )
                _audit(
                    conn,
                    "service_updated" if existing_service else "service_created",
                    details={
                        "service_id": service_id,
                        "branch_id": branch_id,
                        "currency": currency,
                    },
                )
            flash("Course saved.", "success")
            return redirect(url_for("admin_services"))
        except (TypeError, ValueError) as exc:
            flash(str(exc), "error")
        except DATABASE_INTEGRITY_ERRORS:
            flash("A course with that name already exists at this branch.", "error")
    with get_db() as conn:
        context = _service_management_context(conn)
    return render_template("services.html", **context)


@app.post("/admin/services/<int:service_id>/fields")
@role_required("admin")
def admin_service_field_add(service_id):
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _require_service_access(conn, service_id)
            next_sort_order = conn.execute(
                """
                SELECT COALESCE(max(sort_order), 0) + 10
                FROM service_intake_fields WHERE service_id = ?
                """,
                (service_id,),
            ).fetchone()[0]
            values = _service_field_values(
                request.form, default_sort_order=next_sort_order
            )
            base_key = (
                re.sub(r"[^a-z0-9]+", "_", values["label"].lower()).strip("_")[:36]
                or "field"
            )
            field_key = f"{base_key}_{secrets.token_hex(3)}"
            cursor = conn.execute(
                """
                INSERT INTO service_intake_fields
                    (service_id, field_key, label, field_type, help_text,
                     placeholder, is_required, options_json,
                     price_adjustment_cents, duration_adjustment_minutes,
                     sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    service_id,
                    field_key,
                    values["label"],
                    values["field_type"],
                    values["help_text"],
                    values["placeholder"],
                    values["is_required"],
                    values["options_json"],
                    values["price_adjustment_cents"],
                    values["duration_adjustment_minutes"],
                    values["sort_order"],
                ),
            )
            _audit(
                conn,
                "service_field_created",
                details={"service_id": service_id, "field_id": cursor.lastrowid},
            )
        flash("Booking question added.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin_services", service=service_id))


@app.post("/admin/services/<int:service_id>/fields/<int:field_id>/edit")
@role_required("admin")
def admin_service_field_edit(service_id, field_id):
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _require_service_access(conn, service_id)
            field = conn.execute(
                """
                SELECT * FROM service_intake_fields
                WHERE id = ? AND service_id = ?
                """,
                (field_id, service_id),
            ).fetchone()
            if not field:
                abort(404)
            values = _service_field_values(
                request.form, default_sort_order=field["sort_order"]
            )
            conn.execute(
                """
                UPDATE service_intake_fields
                SET label = ?, field_type = ?, help_text = ?, placeholder = ?,
                    is_required = ?, options_json = ?,
                    price_adjustment_cents = ?,
                    duration_adjustment_minutes = ?, sort_order = ?
                WHERE id = ? AND service_id = ?
                """,
                (
                    values["label"],
                    values["field_type"],
                    values["help_text"],
                    values["placeholder"],
                    values["is_required"],
                    values["options_json"],
                    values["price_adjustment_cents"],
                    values["duration_adjustment_minutes"],
                    values["sort_order"],
                    field_id,
                    service_id,
                ),
            )
            _audit(
                conn,
                "service_field_updated",
                details={
                    "service_id": service_id,
                    "field_id": field_id,
                    "sort_order": values["sort_order"],
                },
            )
        flash("Booking question updated.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin_services", service=service_id))


@app.post("/admin/services/<int:service_id>/fields/<int:field_id>/archive")
@role_required("admin")
def admin_service_field_archive(service_id, field_id):
    with get_db() as conn:
        _require_service_access(conn, service_id)
        cursor = conn.execute(
            """
            UPDATE service_intake_fields SET is_active = 0
            WHERE id = ? AND service_id = ? AND is_active = 1
            """,
            (field_id, service_id),
        )
        if not cursor.rowcount:
            abort(404)
        _audit(
            conn,
            "service_field_archived",
            details={"service_id": service_id, "field_id": field_id},
        )
    flash("Booking question archived. Historical answers are retained.", "success")
    return redirect(url_for("admin_services", service=service_id))


@app.post("/admin/services/<int:service_id>/fields/<int:field_id>/reactivate")
@role_required("admin")
def admin_service_field_reactivate(service_id, field_id):
    with get_db() as conn:
        _require_service_access(conn, service_id)
        cursor = conn.execute(
            """
            UPDATE service_intake_fields SET is_active = 1
            WHERE id = ? AND service_id = ? AND is_active = 0
            """,
            (field_id, service_id),
        )
        if not cursor.rowcount:
            abort(404)
        _audit(
            conn,
            "service_field_reactivated",
            details={"service_id": service_id, "field_id": field_id},
        )
    flash("Booking question reactivated.", "success")
    return redirect(url_for("admin_services", service=service_id))


@app.route("/admin/reminders", methods=["GET", "POST"])
@role_required("admin")
def admin_reminders():
    if request.method == "POST":
        channel = (request.form.get("reminder_channel") or "").lower()
        if channel not in {"email", "sms"}:
            flash("Choose email or SMS reminders.", "error")
        else:
            try:
                with get_db() as conn:
                    branch_id = _validate_branch(conn, request.form.get("branch_id"))
                    conn.execute(
                        "UPDATE branches SET reminder_channel = ? WHERE id = ?",
                        (channel, branch_id),
                    )
                    _audit(
                        conn,
                        "reminder_settings_updated",
                        details={"branch_id": branch_id, "channel": channel},
                    )
                flash("Reminder channel updated for future notifications.", "success")
            except ValueError as exc:
                flash(str(exc), "error")
        return redirect(url_for("admin_reminders"))
    with get_db() as conn:
        portal_branch_id = _portal_branch_id()
        branches = [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, name, reminder_channel FROM branches
                WHERE is_active = 1 ORDER BY name
                """
            ).fetchall()
        ]
        if portal_branch_id is not None:
            branches = [
                branch for branch in branches
                if int(branch["id"]) == int(portal_branch_id)
            ]
        notification_scope = ""
        notification_params = ()
        if portal_branch_id is not None:
            notification_scope = " WHERE b.branch_id = ?"
            notification_params = (portal_branch_id,)
        queue_stats = {
            row["status"]: row["count"]
            for row in conn.execute(
                f"""
                SELECT nq.status, count(*) AS count
                FROM notification_queue nq
                JOIN bookings b ON b.id = nq.booking_id
                {notification_scope}
                GROUP BY nq.status
                """,
                notification_params,
            ).fetchall()
        }
        jobs = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT nq.id, nq.channel, nq.event_type, nq.destination,
                       nq.scheduled_for, nq.status, nq.attempts, nq.last_error,
                       nq.sent_at, b.student_name, b.target_date, b.start_time
                FROM notification_queue nq
                JOIN bookings b ON b.id = nq.booking_id
                {notification_scope}
                ORDER BY
                    CASE nq.status
                      WHEN 'failed' THEN 0
                      WHEN 'queued' THEN 1
                      WHEN 'processing' THEN 2
                      ELSE 3
                    END,
                    nq.scheduled_for DESC, nq.id DESC
                LIMIT 100
                """,
                notification_params,
            ).fetchall()
        ]
    provider_status = {
        "worker_enabled": os.environ.get("A2Z_ENABLE_NOTIFICATIONS", "0") == "1",
        "email_configured": bool(
            os.environ.get("A2Z_SMTP_HOST") and os.environ.get("A2Z_SMTP_FROM")
        ),
        "sms_configured": bool(os.environ.get("A2Z_SMS_WEBHOOK_URL")),
    }
    return render_template(
        "reminders.html",
        branches=branches,
        queue_stats=queue_stats,
        jobs=jobs,
        provider_status=provider_status,
    )


@app.post("/admin/reminders/<int:job_id>/retry")
@role_required("admin")
def admin_reminder_retry(job_id):
    with get_db() as conn:
        job = conn.execute(
            """
            SELECT nq.id, b.branch_id
            FROM notification_queue nq JOIN bookings b ON b.id = nq.booking_id
            WHERE nq.id = ?
            """,
            (job_id,),
        ).fetchone()
        if not job:
            abort(404)
        _require_branch_access(job["branch_id"])
        cursor = conn.execute(
            """
            UPDATE notification_queue
            SET status = 'queued', attempts = 0, last_error = NULL,
                next_attempt_at = ?, locked_at = NULL
            WHERE id = ? AND status = 'failed'
            """,
            (datetime.now(IST).isoformat(), job_id),
        )
        if not cursor.rowcount:
            abort(404)
        _audit(conn, "notification_retried", details={"notification_id": job_id})
    flash("Notification queued for another delivery attempt.", "success")
    return redirect(url_for("admin_reminders"))


@app.post("/admin/reminders/send-due")
@super_admin_required
def admin_reminders_send_due():
    from notifications import dispatch_due_notifications

    result = dispatch_due_notifications(limit=25)
    flash(
        f"Delivery run finished: {result['sent']} sent, {result['failed']} need attention.",
        "success" if not result["failed"] else "warning",
    )
    return redirect(url_for("admin_reminders"))


def _availability_context(conn, instructor_id):
    profile = conn.execute(
        """
        SELECT i.*, br.name AS branch_name
        FROM instructors i JOIN branches br ON br.id = i.branch_id
        WHERE i.id = ?
        """,
        (instructor_id,),
    ).fetchone()
    weekly_availability = [
        dict(row)
        for row in conn.execute(
            """
            SELECT * FROM instructor_weekly_availability
            WHERE instructor_id = ? ORDER BY weekday, start_time
            """,
            (instructor_id,),
        ).fetchall()
    ]
    for row in weekly_availability:
        row["day_name"] = DAY_NAMES[row["weekday"]]
    today = datetime.now(IST).date().isoformat()
    time_off = [
        dict(row)
        for row in conn.execute(
            """
            SELECT * FROM instructor_time_off
            WHERE instructor_id = ? AND target_date >= ?
            ORDER BY target_date, start_time
            """,
            (instructor_id, today),
        ).fetchall()
    ]
    return {
        "instructor_profile": dict(profile) if profile else None,
        "weekly_availability": weekly_availability,
        "time_off": time_off,
        "uses_custom_availability": bool(profile["uses_custom_availability"]) if profile else False,
        "work_windows": WORK_WINDOWS,
        "day_names": DAY_NAMES[:6],
        "today": today,
    }


def _availability_target_id(conn):
    """Resolve whose schedule is being edited without widening instructor access."""
    if current_user.role == "instructor":
        if not current_user.instructor_id:
            abort(403)
        return current_user.instructor_id

    try:
        instructor_id = int(
            request.values.get("instructor_id")
            or request.args.get("instructor_id")
            or ""
        )
    except (TypeError, ValueError):
        abort(400, description="Choose an instructor to manage.")
    instructor = conn.execute(
        "SELECT id, branch_id FROM instructors WHERE id = ?", (instructor_id,)
    ).fetchone()
    if not instructor:
        abort(404)
    _require_branch_access(instructor["branch_id"])
    return instructor_id


def _availability_redirect(instructor_id=None):
    if current_user.role == "admin" and instructor_id:
        return redirect(
            url_for("instructor_availability", instructor_id=instructor_id)
        )
    return redirect(url_for("instructor_availability"))


@app.get("/instructor/availability")
@role_required("instructor", "admin")
def instructor_availability():
    with get_db() as conn:
        managed_by_admin = current_user.role == "admin"
        available_instructors = []
        if managed_by_admin:
            portal_branch_id = _portal_branch_id()
            branch_clause = " AND i.branch_id = ?" if portal_branch_id is not None else ""
            branch_params = (portal_branch_id,) if portal_branch_id is not None else ()
            available_instructors = [
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT i.id, i.name, i.is_active, i.verification_status,
                           br.name AS branch_name
                    FROM instructors i
                    JOIN branches br ON br.id = i.branch_id
                    WHERE 1 = 1 {branch_clause}
                    ORDER BY i.is_active DESC, br.name, lower(i.name)
                    """,
                    branch_params,
                ).fetchall()
            ]
            raw_instructor_id = request.args.get("instructor_id")
            if raw_instructor_id:
                try:
                    instructor_id = int(raw_instructor_id)
                except (TypeError, ValueError):
                    abort(400, description="Choose a valid instructor.")
                if not any(
                    item["id"] == instructor_id for item in available_instructors
                ):
                    abort(404)
            else:
                instructor_id = (
                    available_instructors[0]["id"] if available_instructors else None
                )
        else:
            if not current_user.instructor_id:
                abort(403)
            instructor_id = current_user.instructor_id

        context = _availability_context(conn, instructor_id)
        context.update(
            managed_by_admin=managed_by_admin,
            available_instructors=available_instructors,
            availability_target_id=instructor_id,
        )
    return render_template("instructor_availability.html", **context)


def _availability_overlap(conn, instructor_id, weekday, start_time, end_time, exclude_id=None):
    query = """
        SELECT 1 FROM instructor_weekly_availability
        WHERE instructor_id = ? AND weekday = ?
          AND ? < end_time AND ? > start_time
    """
    params = [instructor_id, weekday, start_time, end_time]
    if exclude_id is not None:
        query += " AND id != ?"
        params.append(exclude_id)
    return bool(conn.execute(query, tuple(params)).fetchone())


@app.post("/instructor/availability/weekly")
@role_required("admin")
def instructor_availability_add():
    instructor_id = None
    try:
        weekday = int(request.form.get("weekday", ""))
        if weekday < 0 or weekday > 5:
            raise ValueError("Choose Monday through Saturday.")
        start_time, end_time = _validate_availability_range(
            request.form.get("start_time"), request.form.get("end_time")
        )
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            instructor_id = _availability_target_id(conn)
            if _availability_overlap(
                conn, instructor_id, weekday, start_time, end_time
            ):
                raise ValueError("That time overlaps another availability range.")
            conn.execute(
                """
                INSERT INTO instructor_weekly_availability
                    (instructor_id, weekday, start_time, end_time)
                VALUES (?, ?, ?, ?)
                """,
                (instructor_id, weekday, start_time, end_time),
            )
            conn.execute(
                """
                UPDATE instructors SET uses_custom_availability = 1,
                    updated_at = CURRENT_TIMESTAMP WHERE id = ?
                """,
                (instructor_id,),
            )
            _audit(
                conn,
                "weekly_availability_added",
                details={
                    "instructor_id": instructor_id,
                    "weekday": weekday,
                    "start": start_time,
                    "end": end_time,
                },
            )
        flash("Weekly availability added.", "success")
    except (sqlite3.IntegrityError, TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return _availability_redirect(instructor_id)


@app.post("/instructor/availability/weekly/<int:availability_id>/update")
@role_required("admin")
def instructor_availability_update(availability_id):
    instructor_id = None
    try:
        weekday = int(request.form.get("weekday", ""))
        if weekday < 0 or weekday > 5:
            raise ValueError("Choose Monday through Saturday.")
        start_time, end_time = _validate_availability_range(
            request.form.get("start_time"), request.form.get("end_time")
        )
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            instructor_id = _availability_target_id(conn)
            row = conn.execute(
                """
                SELECT id FROM instructor_weekly_availability
                WHERE id = ? AND instructor_id = ?
                """,
                (availability_id, instructor_id),
            ).fetchone()
            if not row:
                abort(404)
            if _availability_overlap(
                conn,
                instructor_id,
                weekday,
                start_time,
                end_time,
                exclude_id=availability_id,
            ):
                raise ValueError("That time overlaps another availability range.")
            conn.execute(
                """
                UPDATE instructor_weekly_availability
                SET weekday = ?, start_time = ?, end_time = ?,
                    updated_at = CURRENT_TIMESTAMP WHERE id = ?
                """,
                (weekday, start_time, end_time, availability_id),
            )
            _audit(
                conn,
                "weekly_availability_updated",
                details={
                    "availability_id": availability_id,
                    "instructor_id": instructor_id,
                },
            )
        flash("Availability updated.", "success")
    except (sqlite3.IntegrityError, TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return _availability_redirect(instructor_id)


@app.post("/instructor/availability/weekly/<int:availability_id>/delete")
@role_required("admin")
def instructor_availability_delete(availability_id):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        instructor_id = _availability_target_id(conn)
        cursor = conn.execute(
            """
            DELETE FROM instructor_weekly_availability
            WHERE id = ? AND instructor_id = ?
            """,
            (availability_id, instructor_id),
        )
        if not cursor.rowcount:
            abort(404)
        _audit(
            conn,
            "weekly_availability_removed",
            details={
                "availability_id": availability_id,
                "instructor_id": instructor_id,
            },
        )
    flash("Availability range removed. That time is now unavailable.", "success")
    return _availability_redirect(instructor_id)


@app.post("/instructor/availability/reset")
@role_required("admin")
def instructor_availability_reset():
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        instructor_id = _availability_target_id(conn)
        conn.execute(
            "DELETE FROM instructor_weekly_availability WHERE instructor_id = ?",
            (instructor_id,),
        )
        conn.execute(
            """
            UPDATE instructors SET uses_custom_availability = 0,
                updated_at = CURRENT_TIMESTAMP WHERE id = ?
            """,
            (instructor_id,),
        )
        _audit(
            conn,
            "weekly_availability_reset",
            details={"instructor_id": instructor_id},
        )
    flash("Institute hours restored for every open day.", "success")
    return _availability_redirect(instructor_id)


@app.post("/instructor/time-off")
@role_required("admin")
def instructor_time_off_add():
    instructor_id = None
    try:
        target = date.fromisoformat(request.form.get("target_date") or "")
        today = datetime.now(IST).date()
        if target < today:
            raise ValueError("Time off cannot be added in the past.")
        if target > today + timedelta(days=365):
            raise ValueError("Time off can be planned up to one year ahead.")
        all_day = request.form.get("all_day") == "1"
        if all_day:
            start_time, end_time = "00:00", "23:59"
            start_minutes, end_minutes = 0, (24 * 60) - 1
        else:
            start_time, end_time = _validate_availability_range(
                request.form.get("start_time"), request.form.get("end_time"), within_hours=False
            )
            start_minutes = _time_to_minutes(start_time)
            end_minutes = _time_to_minutes(end_time)
        reason = " ".join((request.form.get("reason") or "").split())[:160]
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            instructor_id = _availability_target_id(conn)
            _assert_busy_time_available(
                conn,
                instructor_id,
                target,
                start_minutes,
                end_minutes,
            )
            conn.execute(
                """
                INSERT INTO instructor_time_off
                    (instructor_id, target_date, start_time, end_time, reason)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    instructor_id,
                    target.isoformat(),
                    start_time,
                    end_time,
                    reason or None,
                ),
            )
            _audit(
                conn,
                "time_off_added",
                details={
                    "instructor_id": instructor_id,
                    "target_date": target.isoformat(),
                    "start": start_time,
                    "end": end_time,
                },
            )
        flash("Time off added to the instructor's availability.", "success")
    except (TypeError, ValueError) as exc:
        flash(str(exc), "error")
    return _availability_redirect(instructor_id)


@app.post("/instructor/time-off/<int:time_off_id>/delete")
@role_required("admin")
def instructor_time_off_delete(time_off_id):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        instructor_id = _availability_target_id(conn)
        cursor = conn.execute(
            "DELETE FROM instructor_time_off WHERE id = ? AND instructor_id = ?",
            (time_off_id, instructor_id),
        )
        if not cursor.rowcount:
            abort(404)
        _audit(
            conn,
            "time_off_removed",
            details={"time_off_id": time_off_id, "instructor_id": instructor_id},
        )
    flash("Time off removed.", "success")
    return _availability_redirect(instructor_id)


def _approval_conflict(conn, booking):
    existing_rows = conn.execute(
        """
        SELECT machine_id, instructor_id, student_user_id, student_name,
               target_date AS date, start_time, end_time,
               buffer_before_minutes, buffer_after_minutes
        FROM bookings
        WHERE id != ? AND target_date = ? AND validation_status = 'Approved'
        """,
        (booking["id"], booking["target_date"]),
    ).fetchall()
    new_start = _time_to_minutes(booking["start_time"])
    new_end = _time_to_minutes(booking["end_time"])
    new_reserved_start = new_start - int(booking["buffer_before_minutes"] or 0)
    new_reserved_end = new_end + int(booking["buffer_after_minutes"] or 0)
    for existing in existing_rows:
        existing_start = _time_to_minutes(existing["start_time"])
        existing_end = _time_to_minutes(existing["end_time"])
        same_student = (
            booking["student_user_id"] is not None
            and existing["student_user_id"] == booking["student_user_id"]
        )
        if same_student and new_start < existing_end and new_end > existing_start:
            return True, "REJECTED - Student conflict with existing booking"
        same_machine = existing["machine_id"] == booking["machine_id"]
        same_instructor = existing["instructor_id"] == booking["instructor_id"]
        if not (same_machine or same_instructor):
            continue
        existing_reserved_start = existing_start - int(
            existing["buffer_before_minutes"] or 0
        )
        existing_reserved_end = existing_end + int(
            existing["buffer_after_minutes"] or 0
        )
        if (
            new_reserved_start < existing_reserved_end
            and new_reserved_end > existing_reserved_start
        ):
            resource = "Machine" if same_machine else "Instructor"
            return True, f"REJECTED - {resource} conflict with existing booking"
    return False, "APPROVED"


def _approval_invalid_reason(conn, booking):
    """Return why a pending request is no longer operationally valid."""
    if not booking["student_user_id"]:
        return "the request is not linked to a managed student account"
    relationship = conn.execute(
        """
        SELECT 1
        FROM users s
        JOIN instructors i ON i.id = ?
        JOIN machines m ON m.id = ?
        JOIN student_instructor_assignments a
          ON a.student_user_id = s.id AND a.instructor_id = i.id
        WHERE s.id = ? AND s.role = 'student' AND s.is_active = 1
          AND i.is_active = 1 AND i.verification_status = 'verified'
          AND m.is_active = 1 AND a.is_active = 1
          AND s.branch_id = ? AND i.branch_id = ? AND m.branch_id = ?
        """,
        (
            booking["instructor_id"],
            booking["machine_id"],
            booking["student_user_id"],
            booking["branch_id"],
            booking["branch_id"],
            booking["branch_id"],
        ),
    ).fetchone()
    if not relationship:
        return "the student, verified instructor, equipment or assignment is no longer active"
    try:
        target = date.fromisoformat(booking["target_date"])
    except (TypeError, ValueError):
        return "the training date is invalid"
    today = datetime.now(IST).date()
    if target < today:
        return "the requested session is in the past"
    start_minutes = _time_to_minutes(booking["start_time"])
    end_minutes = _time_to_minutes(booking["end_time"])
    reserved_start = start_minutes - int(booking["buffer_before_minutes"] or 0)
    reserved_end = end_minutes + int(booking["buffer_after_minutes"] or 0)
    if target == today:
        now = datetime.now(IST)
        start_at = datetime.combine(
            target, datetime.strptime(booking["start_time"], "%H:%M").time(), IST
        )
        if start_at <= now:
            return "the requested start time has already passed"
    windows = _instructor_work_windows(conn, booking["instructor_id"], target)
    if not any(
        reserved_start >= _time_to_minutes(window_start)
        and reserved_end <= _time_to_minutes(window_end)
        for window_start, window_end in windows
    ):
        return "the instructor is no longer available during that time"
    leave_rows = conn.execute(
        """
        SELECT start_time, end_time FROM instructor_time_off
        WHERE instructor_id = ? AND target_date = ?
        """,
        (booking["instructor_id"], booking["target_date"]),
    ).fetchall()
    if any(
        reserved_start < _time_to_minutes(leave["end_time"])
        and reserved_end > _time_to_minutes(leave["start_time"])
        for leave in leave_rows
    ):
        return "the instructor has recorded time off during that session"
    return None


@app.post("/bookings/<int:booking_id>/decision")
@role_required("admin")
def booking_decision(booking_id):
    decision = (request.form.get("decision") or "").strip().lower()
    review_notes = " ".join((request.form.get("review_notes") or "").split())
    status_map = {
        "approve": "Approved",
        "approved": "Approved",
        "reject": "Rejected",
        "rejected": "Rejected",
    }
    next_status = status_map.get(decision)
    if not next_status:
        abort(400, description="Choose approve or decline.")
    if len(review_notes) > 500:
        flash("Keep the review note under 500 characters.", "error")
        return redirect(_role_home())
    if next_status == "Rejected" and not review_notes:
        flash("Add a short reason so the student knows what to change.", "warning")
        return redirect(_role_home())

    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            booking = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
            if not booking:
                abort(404)
            _require_branch_access(booking["branch_id"])
            if current_user.role == "instructor" and booking["instructor_id"] != current_user.instructor_id:
                abort(403)
            if booking["validation_status"] != "Pending":
                flash("Another user has already reviewed this request.", "warning")
                return redirect(_role_home())
            if next_status == "Approved":
                invalid_reason = _approval_invalid_reason(conn, booking)
                if invalid_reason:
                    flash(f"This request cannot be approved because {invalid_reason}.", "error")
                    return redirect(_role_home())
                conflict, reason = _approval_conflict(conn, booking)
                if conflict:
                    flash(f"This request now conflicts with the live schedule: {reason}.", "error")
                    return redirect(_role_home())
            conn.execute(
                """
                UPDATE bookings SET validation_status = ?, review_notes = ?,
                    reviewed_by = ?, reviewed_at = CURRENT_TIMESTAMP,
                    calendar_revision = calendar_revision + 1,
                    updated_at = CURRENT_TIMESTAMP WHERE id = ?
                """,
                (next_status, review_notes or None, current_user.id, booking_id),
            )
            _audit(
                conn,
                "booking_approved" if next_status == "Approved" else "booking_rejected",
                booking_id,
                {"review_notes": review_notes},
            )
            _queue_booking_notifications(
                conn,
                booking_id,
                "appointment_approved"
                if next_status == "Approved"
                else "appointment_rejected",
            )
        flash(
            "Booking approved and added to the schedule."
            if next_status == "Approved"
            else "Request declined. The student can see your reason.",
            "success",
        )
    except DATABASE_INTEGRITY_ERRORS:
        flash("The slot now conflicts with another approved booking.", "error")
    return redirect(_role_home())


@app.post("/bookings/<int:booking_id>/attendance")
@role_required("admin", "instructor")
def booking_attendance(booking_id):
    status = (request.form.get("status") or "").strip().lower()
    status_map = {"completed": "Completed", "absent": "No-show", "no-show": "No-show"}
    next_status = status_map.get(status)
    if not next_status:
        abort(400, description="Choose completed or absent.")
    now = datetime.now(IST)
    today = now.date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        booking = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        if not booking:
            abort(404)
        _require_branch_access(booking["branch_id"])
        if current_user.role == "instructor" and booking["instructor_id"] != current_user.instructor_id:
            abort(403)
        if booking["validation_status"] not in {"Approved", "Running Late"} or booking["target_date"] > today:
            flash("Attendance can only be recorded for a confirmed session on or before today.", "warning")
            return redirect(_role_home())
        if booking["target_date"] == today:
            session_end = datetime.combine(
                now.date(), datetime.strptime(booking["end_time"], "%H:%M").time(), IST
            )
            if session_end > now:
                flash("Attendance can be recorded after the scheduled session has ended.", "warning")
                return redirect(_role_home())
        conn.execute(
            """
            UPDATE bookings SET validation_status = ?, attendance_recorded_by = ?,
                attendance_recorded_at = CURRENT_TIMESTAMP,
                calendar_revision = calendar_revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (next_status, current_user.id, booking_id),
        )
        _cancel_queued_booking_notifications(conn, booking_id)
        _audit(conn, "attendance_recorded", booking_id, {"status": next_status})
    flash(
        "Attendance recorded as absent."
        if next_status == "No-show"
        else "Attendance recorded as completed.",
        "success",
    )
    return redirect(_role_home())


@app.get("/admin")
@role_required("admin")
def admin_dashboard():
    now = datetime.now(IST)
    today = now.date().isoformat()
    current_time = now.strftime("%H:%M")
    selected_status = (request.args.get("status") or "").strip().lower()
    selected_branch = request.args.get("branch", "")
    selected_date_from = request.args.get("date_from", "")
    selected_date_to = request.args.get("date_to", "")
    legacy_date = request.args.get("date", "")
    if legacy_date and not selected_date_from and not selected_date_to:
        selected_date_from = legacy_date
        selected_date_to = legacy_date
    search_query = " ".join((request.args.get("q") or "").split())[:100]
    selected_start_hour = (request.args.get("start_hour") or "").strip()
    selected_service_missing = request.args.get("service_missing") == "1"
    try:
        page = max(1, int(request.args.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    page_size = 100
    clauses = []
    params = []
    portal_branch_id = _portal_branch_id()
    status_values = {
        "pending": "Pending",
        "approved": "Approved",
        "rejected": "Rejected",
        "cancelled": "Cancelled",
        "completed": "Completed",
        "no-show": "No-show",
        "running-late": "Running Late",
    }
    if selected_status in status_values:
        clauses.append("b.validation_status = ?")
        params.append(status_values[selected_status])
    else:
        selected_status = ""
    if portal_branch_id is not None:
        clauses.append("b.branch_id = ?")
        params.append(portal_branch_id)
        selected_branch = str(portal_branch_id)
    elif selected_branch:
        try:
            branch_id = int(selected_branch)
            clauses.append("b.branch_id = ?")
            params.append(branch_id)
        except ValueError:
            selected_branch = ""
    if selected_date_from:
        try:
            date.fromisoformat(selected_date_from)
            clauses.append("b.target_date >= ?")
            params.append(selected_date_from)
        except ValueError:
            selected_date_from = ""
    if selected_date_to:
        try:
            date.fromisoformat(selected_date_to)
            clauses.append("b.target_date <= ?")
            params.append(selected_date_to)
        except ValueError:
            selected_date_to = ""
    if selected_date_from and selected_date_to and selected_date_from > selected_date_to:
        flash("From date must be on or before To date.", "error")
        clauses.append("1 = 0")
    if search_query:
        clauses.append(
            "(lower(b.student_name) LIKE lower(?) OR lower(m.machine_code) LIKE lower(?) "
            "OR lower(i.name) LIKE lower(?))"
        )
        search_pattern = f"%{search_query}%"
        params.extend((search_pattern, search_pattern, search_pattern))
    if selected_start_hour:
        try:
            start_hour = int(selected_start_hour)
            if start_hour < 0 or start_hour > 23:
                raise ValueError
            clauses.append("substr(b.start_time, 1, 2) = ?")
            params.append(f"{start_hour:02d}")
        except (TypeError, ValueError):
            selected_start_hour = ""
    if selected_service_missing:
        clauses.append(
            "COALESCE(NULLIF(trim(b.service_name), ''), '') = '' "
            "AND NOT EXISTS (SELECT 1 FROM booking_services ibs "
            "WHERE ibs.booking_id = b.id AND NULLIF(trim(ibs.service_name), '') IS NOT NULL)"
        )

    # Preserve imported records and their client history, but keep invalid
    # decades-long Smart Scheduling recurrences out of the operational register
    # across every branch.
    clauses.append(
        "(b.source_reference IS NULL OR b.source_reference NOT LIKE ? "
        "OR b.target_date <= ?)"
    )
    params.extend(("smart:%", "2026-12-31"))

    with get_db() as conn:
        booking_total = _booking_count(conn, " AND ".join(clauses), params)
        page_count = max(1, (booking_total + page_size - 1) // page_size)
        page = min(page, page_count)
        bookings = _booking_rows(
            conn,
            " AND ".join(clauses),
            params,
            "b.target_date DESC, b.start_time DESC, b.created_at DESC",
            limit=page_size,
            offset=(page - 1) * page_size,
        )
        if portal_branch_id is None:
            branches = [
                dict(row)
                for row in conn.execute("SELECT id, name FROM branches ORDER BY name").fetchall()
            ]
        else:
            branches = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, name FROM branches WHERE id = ?", (portal_branch_id,)
                ).fetchall()
            ]
        stats_branch_clause = " AND branch_id = ?" if portal_branch_id is not None else ""
        stats_branch_params = (portal_branch_id,) if portal_branch_id is not None else ()
        stats = {
            "pending": conn.execute(
                f"SELECT count(*) FROM bookings WHERE validation_status = 'Pending'{stats_branch_clause}",
                stats_branch_params,
            ).fetchone()[0],
            "today": conn.execute(
                f"SELECT count(*) FROM bookings WHERE validation_status = 'Approved' AND target_date = ?{stats_branch_clause}",
                (today, *stats_branch_params),
            ).fetchone()[0],
            "students": conn.execute(
                f"SELECT count(*) FROM users WHERE role = 'student' AND is_active = 1{stats_branch_clause}",
                stats_branch_params,
            ).fetchone()[0],
            "active_resources": conn.execute(
                f"SELECT count(*) FROM machines WHERE is_active = 1{stats_branch_clause}",
                stats_branch_params,
            ).fetchone()[0],
            "active_users": conn.execute(
                f"SELECT count(*) FROM users WHERE is_active = 1{stats_branch_clause}",
                stats_branch_params,
            ).fetchone()[0],
            "unverified_instructors": conn.execute(
                f"""
                SELECT count(*) FROM instructors
                WHERE is_active = 1 AND verification_status = 'unverified'
                {stats_branch_clause}
                """,
                stats_branch_params,
            ).fetchone()[0],
        }
        recent_clause = ""
        recent_params = ()
        if portal_branch_id is not None:
            recent_clause = "WHERE b.branch_id = ? OR (b.id IS NULL AND u.branch_id = ?)"
            recent_params = (portal_branch_id, portal_branch_id)
        recent_events = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT ae.event_type, ae.created_at, ae.booking_id,
                       COALESCE(u.full_name, u.username, 'System') AS actor_name,
                       b.student_name
                FROM audit_events ae
                LEFT JOIN users u ON u.id = ae.actor_user_id
                LEFT JOIN bookings b ON b.id = ae.booking_id
                {recent_clause}
                ORDER BY ae.created_at DESC, ae.id DESC LIMIT 10
                """,
                recent_params,
            ).fetchall()
        ]
    pagination_args = request.args.to_dict(flat=True)
    pagination_args.pop("page", None)
    previous_page_url = (
        url_for("admin_dashboard", page=page - 1, **pagination_args)
        if page > 1 else None
    )
    next_page_url = (
        url_for("admin_dashboard", page=page + 1, **pagination_args)
        if page < page_count else None
    )
    return render_template(
        "admin_dashboard.html",
        bookings=bookings,
        stats=stats,
        branches=branches,
        filters={
            "status": selected_status,
            "branch": selected_branch,
            "date_from": selected_date_from,
            "date_to": selected_date_to,
            "q": search_query,
            "start_hour": selected_start_hour,
            "service_missing": "1" if selected_service_missing else "",
        },
        recent_events=recent_events,
        booking_total=booking_total,
        booking_page=page,
        booking_page_count=page_count,
        booking_page_size=page_size,
        previous_page_url=previous_page_url,
        next_page_url=next_page_url,
        today=today,
        current_time=current_time,
    )


@app.get("/admin/bookings/export.csv")
@role_required("admin")
def admin_bookings_export():
    """Download the Booking Register using the same custom filters as the page."""
    selected_status = (request.args.get("status") or "").strip().lower()
    selected_branch = request.args.get("branch", "")
    selected_date_from = request.args.get("date_from", "")
    selected_date_to = request.args.get("date_to", "")
    search_query = " ".join((request.args.get("q") or "").split())[:100]
    clauses = []
    params = []
    status_values = {
        "pending": "Pending",
        "approved": "Approved",
        "rejected": "Rejected",
        "cancelled": "Cancelled",
        "completed": "Completed",
        "no-show": "No-show",
        "running-late": "Running Late",
    }
    if selected_status in status_values:
        clauses.append("b.validation_status = ?")
        params.append(status_values[selected_status])

    portal_branch_id = _portal_branch_id()
    if portal_branch_id is not None:
        clauses.append("b.branch_id = ?")
        params.append(portal_branch_id)
    elif selected_branch:
        try:
            clauses.append("b.branch_id = ?")
            params.append(int(selected_branch))
        except ValueError:
            pass

    try:
        if selected_date_from:
            date.fromisoformat(selected_date_from)
            clauses.append("b.target_date >= ?")
            params.append(selected_date_from)
        if selected_date_to:
            date.fromisoformat(selected_date_to)
            clauses.append("b.target_date <= ?")
            params.append(selected_date_to)
    except ValueError:
        abort(400, description="Choose valid From and To dates.")
    if selected_date_from and selected_date_to and selected_date_from > selected_date_to:
        abort(400, description="From date must be on or before To date.")

    if search_query:
        clauses.append(
            "(lower(b.student_name) LIKE lower(?) OR lower(m.machine_code) LIKE lower(?) "
            "OR lower(i.name) LIKE lower(?))"
        )
        search_pattern = f"%{search_query}%"
        params.extend((search_pattern, search_pattern, search_pattern))

    clauses.append(
        "(b.source_reference IS NULL OR b.source_reference NOT LIKE ? "
        "OR b.target_date <= ?)"
    )
    params.extend(("smart:%", "2026-12-31"))

    with get_db() as conn:
        bookings = _booking_rows(
            conn,
            " AND ".join(clauses),
            params,
            "br.name ASC, i.name ASC, b.target_date ASC, b.start_time ASC",
        )

    date_label = (
        f"{selected_date_from or 'first'}-to-{selected_date_to or 'latest'}"
    )
    rows = [
        (
            booking["id"],
            booking["target_date"],
            friendly_time(booking["start_time"]),
            friendly_time(booking["end_time"]),
            (booking["client_profile_name"] or "").strip() or booking["student_name"],
            booking["admission_number"],
            booking["mobile_number"],
            booking["instructor_name"],
            booking["service_name"] or booking["machine_code"] or booking["machine_category"],
            booking["branch_name"],
            booking["validation_status"],
            booking["notes"],
        )
        for booking in bookings
    ]
    return _csv_response(
        f"a2z-bookings-{date_label}.csv",
        (
            "Booking ID", "Date", "Start (IST)", "Finish (IST)", "Client Name",
            "Admission Number", "Phone", "Instructor", "Training / Equipment",
            "Branch", "Status", "Notes",
        ),
        rows,
    )


@app.get("/health")
def health():
    try:
        with get_db() as conn:
            if postgres_url():
                conn.execute("SELECT 1").fetchone()
            else:
                result = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
                if result != "ok":
                    raise sqlite3.DatabaseError(result)
        return jsonify({"status": "ok"})
    except Exception:
        return jsonify({"status": "unavailable"}), 503


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(500)
def render_error(error):
    status = getattr(error, "code", 500) or 500
    messages = {
        400: ("We could not complete that request", getattr(error, "description", "Check the details and try again.")),
        403: ("This area is not available to your account", "Return to your dashboard or sign in with the correct role."),
        404: ("We could not find that page", "The link may be old, or the page may have moved."),
        500: ("Something went wrong", "Your data is safe. Please try again in a moment."),
    }
    title, message = messages.get(status, messages[500])
    if request.path.startswith("/api/"):
        return jsonify({"error": message}), status
    return render_template("error.html", status=status, title=title, message=message), status


def initialise_application():
    init_db()
    if os.environ.get("A2Z_SEED_REFERENCE_DATA", "1") == "1":
        seed_reference_data()
    seed_portal_accounts()


initialise_application()


if __name__ == "__main__":
    host = os.environ.get("A2Z_HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    app.run(host=host, port=port, debug=os.environ.get("A2Z_DEBUG", "0") == "1")
