import hmac
import math
import os
import secrets
import time
from datetime import date, timedelta
from mysql.connector import IntegrityError
from datetime import datetime
from flask import (Flask,render_template,request,send_file,redirect,url_for,flash,session,abort)
from werkzeug.middleware.proxy_fix import ProxyFix
from html import escape as html_escape
from performance_monitor import install_performance_monitor
from database import connect_db, get_absences_by_date, fetch_only_today_substitutions,search_upcoming_substitutions,fetch_upcoming_substitutions,search_previous_substitutions,search_upcoming_absences,fetch_upcoming_absences,search_previous_absences,update_teacher_full,get_teacher_name,get_dashboard_stats,generate_substitution_candidates,search_today_substitutions_with_absent_teacher,insert_substitutions_batch, get_teacher_classes ,get_all_absences_report,get_all_substitutions_report, update_user_password, update_admin_password, update_staff_password, get_staff_password, verify_staff_password, validate_new_password, get_today_substitutions ,get_my_absences, get_my_substitutions, get_teacher_full_timetable, get_teacher_details, login_user ,create_database,initialize_database ,add_teacher, search_substitutions ,search_teachers,search_absences ,count_teachers,count_absences_today,count_substitutions_today_dashboard, count_unavailable_substitutions ,count_absent_teachers,fetch_substitutions,absence_exists, delete_absence, fetch_absences ,record_absence , get_teacher_id, fetch_all_teachers,update_timetable,get_full_timetable,delete_teacher, get_teacher_timetable ,get_teacher_names,update_teacher,get_teacher,update_substitution_teacher as save_substitution_teacher, track_database_queries
from reportlab.platypus import (SimpleDocTemplate,Table,TableStyle,Paragraph,Spacer)
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from openpyxl.styles import Font, Alignment,Border, Side
from openpyxl.utils import get_column_letter
from openpyxl import Workbook
from io import BytesIO



create_database()
initialize_database()

app = Flask(__name__)
WEB_SESSION_DAYS = 7
WEB_SESSION_SECONDS = WEB_SESSION_DAYS * 24 * 60 * 60
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # Reject oversized request bodies.
if os.environ.get("RENDER", "").strip().lower() == "true":
    # Trust only the forwarded scheme from Render's proxy. Client IP bucketing
    # uses the platform-provided CF-Connecting-IP header in security.py rather
    # than guessing how many proxies are present in X-Forwarded-For.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)

# Request-wide API, database and response-time monitoring for Render logs.
install_performance_monitor(app)


def load_secret_key():
    """SECRET_KEY env var if set, else a random key generated once and kept
    in a local .secret_key file (never hardcode this in source)."""
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    with open(path) as f:
        return f.read().strip()


app.secret_key = load_secret_key()
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Render sets RENDER=true; only send the login cookie over HTTPS there
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("RENDER", "").strip().lower() == "true"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=WEB_SESSION_DAYS)
# Keep the seven-day limit fixed from login instead of extending it on every request.
app.config["SESSION_REFRESH_EACH_REQUEST"] = False


# Additive mobile JSON API. The API authenticates bearer tokens itself;
# existing browser-session routes and login behaviour remain unchanged.
from mobile_api import mobile_api, initialize_mobile_api
app.register_blueprint(mobile_api)
initialize_mobile_api()

# New notification tables are additive and live independently of Alpha's
# existing substitution and teacher data tables.
from notifications import initialize_notifications
initialize_notifications()
from security import initialize_auth_rate_limits
initialize_auth_rate_limits()


# ---------------------------------------------------------------
# CENTRAL ACCESS CONTROL  (fail-closed)
# Every route is ADMIN-ONLY unless it is listed below.
# New routes you add later are therefore protected by default.
# ---------------------------------------------------------------
PUBLIC_ENDPOINTS = {"login_page", "static"}

# any logged-in user (admin or teacher)
TEACHER_ENDPOINTS = {
    "logout",
    "teacher_dashboard",
    "my_absences",
    "my_substitutions",
    "my_timetable",
    "change_password",
    "staff_password",
    "today_substitutions",
}

# teachers may open these only for THEIR OWN teacher_id
SELF_OR_ADMIN_ENDPOINTS = {
    "timetable_page",
    "export_timetable_pdf",
    "export_timetable_excel",
}


@app.before_request
def enforce_access_control():
    endpoint = request.endpoint

    # Mobile API endpoints manage their own bearer-token authentication.
    if (
        endpoint is None
        or endpoint in PUBLIC_ENDPOINTS
        or endpoint.startswith("mobile_api.")
    ):
        return None

    role = session.get("role")

    if role is None:
        return redirect(url_for("login_page"))

    # Flask's signed cookie is otherwise valid until its signature expires.
    # Compare a database version on every authenticated web request so
    # password changes and account deletion invalidate older browser cookies.
    user_id = session.get("user_id")
    session_version = session.get("session_version")
    if user_id is None or session_version is None:
        session.clear()
        return redirect(url_for("login_page"))

    # Absolute session age: active use does not extend the seven-day limit.
    login_at = session.get("login_at")
    if login_at is None:
        # Preserve already-authenticated browser sessions during deployment;
        # give them seven days from their first request on this version.
        login_at = int(time.time())
        session["login_at"] = login_at
        session.permanent = True
    try:
        login_at = int(login_at)
    except (TypeError, ValueError, OverflowError):
        session.clear()
        return redirect(url_for("login_page"))
    if time.time() >= login_at + WEB_SESSION_SECONDS:
        session.clear()
        flash("Your session has expired. Please sign in again.", "warning")
        return redirect(url_for("login_page"))

    try:
        from database import get_user_session_version
        current_version = get_user_session_version(user_id)
    except Exception:
        app.logger.exception("Could not validate the web-session version")
        abort(503)
    if current_version is None or int(current_version) != int(session_version):
        session.clear()
        flash("Your session is no longer valid. Please sign in again.", "warning")
        return redirect(url_for("login_page"))

    if role == "admin":
        return None

    if endpoint in TEACHER_ENDPOINTS:
        return None

    if endpoint in SELF_OR_ADMIN_ENDPOINTS:
        own_id = session.get("teacher_id")
        if own_id is not None and request.view_args.get("teacher_id") == own_id:
            return None

    flash("You are not authorised to open that page.", "danger")
    return redirect(url_for("teacher_dashboard"))


# ---------------------------------------------------------------
# CSRF PROTECTION (no extra dependency)
# Every POST must carry the secret token stored in the user's session.
# Templates add it with:
#   <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
# ---------------------------------------------------------------
def csrf_token():
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def verify_csrf_token():
    # Native mobile JSON requests use bearer-token authentication, not the
    # browser's cookie + CSRF-token flow. Do not alter the web form checks.
    if request.path.startswith("/api/mobile/"):
        return None

    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None

    sent = request.form.get("csrf_token") or request.headers.get("X-CSRFToken", "")
    expected = session.get("_csrf_token", "")

    if expected and sent and hmac.compare_digest(sent, expected):
        return None

    flash(
        "Your session expired or the request could not be verified. "
        "Please try again.",
        "danger"
    )
    return redirect(url_for("login_page"))

@app.route("/home")
def home():

    # Allow only admin
    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if session["role"] != "admin":

        return redirect(
            url_for(
                "teacher_dashboard"
            )
        )

    today = datetime.today()

    date = today.strftime(
        "%Y-%m-%d"
    )

    display_date = today.strftime(
        "%d %B %Y (%A)"
    )


    # Load all dashboard statistics
    # using ONE database connection

    stats = get_dashboard_stats(date)


    return render_template(

        "index.html",

        today=display_date,

        total_teachers=
        stats["total_teachers"],

        absences_today=
        stats["absences_today"],

        substitutions_today=
        stats["substitutions_today"],

        unavailable_today=
        stats["unavailable_today"]
    )

def _print_substitution_db_stats(label, stats):
    print(
        "[ALPHA_PERF] %s DB: connections=%d (%.4fs) | closes=%d (%.4fs) | SQL execute/executemany calls=%d (%.4fs) | fetch=%.4fs | commits=%d (%.4fs)"
        % (
            label,
            stats.get("connection_count", 0),
            stats.get("connection_seconds", 0.0),
            stats.get("close_count", 0),
            stats.get("close_seconds", 0.0),
            stats.get("query_count", 0),
            stats.get("execute_seconds", 0.0),
            stats.get("fetch_seconds", 0.0),
            stats.get("commit_count", 0),
            stats.get("commit_seconds", 0.0),
        ),
        flush=True,
    )


def _log_substitution_performance(trace, suggestion_stats, generation_seconds,
                                  template_seconds, suggestion_request_seconds,
                                  end_to_end_seconds):
    print("\n" + "=" * 88, flush=True)
    trace_id = trace.get("trace_id", "direct") if trace else "direct"
    print("[ALPHA_PERF] SUBSTITUTION GENERATION | trace=%s" % trace_id, flush=True)

    if trace:
        print("[ALPHA_PERF] RECORD ABSENCE POST", flush=True)
        print(
            "[ALPHA_PERF] selected_teachers=%d | absences_inserted=%d | duplicate_absences=%d"
            % (
                trace.get("selected_teacher_count", 0),
                trace.get("inserted_absence_count", 0),
                trace.get("duplicate_count", 0),
            ),
            flush=True,
        )
        print(
            "[ALPHA_PERF] input/date preparation=%.4fs | get_teacher_id=%.4fs (%d calls, %d SQL) | "
            "absence_exists=%.4fs (%d calls, %d SQL) | record_absence=%.4fs (%d calls, %d SQL) | "
            "session/flash/redirect preparation=%.4fs | POST total=%.4fs"
            % (
                trace.get("input_preparation_seconds", 0.0),
                trace.get("teacher_lookup_seconds", 0.0),
                trace.get("teacher_lookup_calls", 0),
                trace.get("teacher_lookup_queries", 0),
                trace.get("duplicate_check_seconds", 0.0),
                trace.get("duplicate_check_calls", 0),
                trace.get("duplicate_check_queries", 0),
                trace.get("absence_insert_seconds", 0.0),
                trace.get("absence_insert_calls", 0),
                trace.get("absence_insert_queries", 0),
                trace.get("post_bookkeeping_seconds", 0.0),
                trace.get("post_total_seconds", 0.0),
            ),
            flush=True,
        )
        _print_substitution_db_stats("Record Absence POST", trace.get("db_stats", {}))

    print("[ALPHA_PERF] SUGGESTIONS PAGE GET", flush=True)
    print(
        "[ALPHA_PERF] generate_substitution_candidates=%.4fs | template_render=%.4fs | "
        "suggestions_request_total=%.4fs"
        % (generation_seconds, template_seconds, suggestion_request_seconds),
        flush=True,
    )
    _print_substitution_db_stats("Suggestions GET", suggestion_stats)

    if trace:
        post_db = trace.get("db_stats", {})
        total_queries = post_db.get("query_count", 0) + suggestion_stats.get("query_count", 0)
        total_connections = post_db.get("connection_count", 0) + suggestion_stats.get("connection_count", 0)
        total_closes = post_db.get("close_count", 0) + suggestion_stats.get("close_count", 0)
        print(
            "[ALPHA_PERF] FLOW TOTAL: end_to_end_record_absence_to_suggestions=%.4fs | "
            "total_SQL_execute/executemany_calls=%d | total_DB_connections=%d | total_DB_closes=%d"
            % (end_to_end_seconds, total_queries, total_connections, total_closes),
            flush=True,
        )
    else:
        print(
            "[ALPHA_PERF] No matching Record Absence POST trace was found in this session; "
            "showing this suggestions request only.",
            flush=True,
        )

    print("=" * 88 + "\n", flush=True)


@app.route("/suggest_substitutions")
def suggest_substitutions():
    suggestion_request_start = time.perf_counter()
    trace = session.pop("_substitution_perf_trace", None)
    absence_ids = session.get("pending_absence_ids", [])

    with track_database_queries() as suggestion_db_stats:
        generation_start = time.perf_counter()
        if absence_ids:
            # Share a single connection across the absence fetch and all cache
            # reads made by this suggestions-page generation request.
            suggestion_connection = connect_db()
            try:
                suggestions = generate_substitution_candidates(
                    absence_ids,
                    conn=suggestion_connection,
                )
            finally:
                suggestion_connection.close()
        else:
            suggestions = generate_substitution_candidates(absence_ids)
        generation_seconds = time.perf_counter() - generation_start

    template_start = time.perf_counter()
    rendered_page = render_template(
        "suggest_substitutions.html",
        suggestions=suggestions,
    )
    template_seconds = time.perf_counter() - template_start
    suggestion_request_seconds = time.perf_counter() - suggestion_request_start

    end_to_end_seconds = None
    if trace:
        # time.time() is used across the POST -> redirect -> GET request boundary.
        end_to_end_seconds = max(0.0, time.time() - trace.get("started_at_epoch", time.time()))

    _log_substitution_performance(
        trace,
        dict(suggestion_db_stats),
        generation_seconds,
        template_seconds,
        suggestion_request_seconds,
        end_to_end_seconds,
    )
    return rendered_page

@app.route(
    "/preview_substitutions",
    methods=["POST"])
def preview_substitutions():
    preview_started = time.perf_counter()
    preview_conn = None
    teacher_lookup_calls = 0
    teacher_lookup_seconds = 0.0
    template_seconds = 0.0
    outcome = "success"
    try:
        count = int(request.form.get("count", "0"))
    except (TypeError, ValueError):
        flash("Invalid substitution preview request.", "danger")
        return redirect(url_for("suggest_substitutions"))

    if count < 0 or count > 100:
        flash("Invalid number of substitution requirements.", "danger")
        return redirect(url_for("suggest_substitutions"))

    with track_database_queries() as preview_db_stats:
        try:
            pending_ids = {int(value) for value in session.get("pending_absence_ids", [])}
            preview_data = []
            assigned_substitutes = set()
            seen_requirements = set()

            for i in range(1, count + 1):
                try:
                    period = int(request.form[f"period_{i}"])
                except (KeyError, TypeError, ValueError):
                    flash("A substitution requirement has an invalid period.", "danger")
                    return redirect(url_for("suggest_substitutions"))

                if period < 1 or period > 9:
                    flash("A substitution requirement has an invalid period.", "danger")
                    return redirect(url_for("suggest_substitutions"))

                raw_ids = request.form.get(f"absence_ids_{i}", "").strip()
                if raw_ids:
                    try:
                        absence_ids = list(dict.fromkeys(int(value.strip()) for value in raw_ids.split(",") if value.strip()))
                    except ValueError:
                        flash("An absence association is invalid. Please regenerate the suggestions.", "danger")
                        return redirect(url_for("suggest_substitutions"))
                else:
                    # Backward compatibility with a single-absence suggestion form.
                    try:
                        absence_ids = [int(request.form[f"absence_id_{i}"])]
                    except (KeyError, TypeError, ValueError):
                        flash("A substitution requirement has no associated absence.", "danger")
                        return redirect(url_for("suggest_substitutions"))

                if not absence_ids or not set(absence_ids).issubset(pending_ids):
                    flash("An absence association does not match this recording session.", "danger")
                    return redirect(url_for("suggest_substitutions"))

                class_name = request.form.get(f"class_{i}", "").strip()
                group_label = request.form.get(f"group_label_{i}", "").strip() or None
                if not class_name:
                    flash("A substitution requirement is missing its class.", "danger")
                    return redirect(url_for("suggest_substitutions"))

                requirement_key = (
                    period,
                    class_name.casefold(),
                    (group_label or "").casefold(),
                    tuple(sorted(absence_ids)),
                )
                if requirement_key in seen_requirements:
                    flash(f"Duplicate requirement detected for {class_name}, Period {period}.", "danger")
                    return redirect(url_for("suggest_substitutions"))
                seen_requirements.add(requirement_key)

                teacher_value = request.form.get(f"teacher_{i}", "NONE")
                manual_substitute_name = None
                duplicate_key = None

                if teacher_value == "NONE":
                    teacher_id = None
                    teacher_name = "Substitute Not Available"
                elif teacher_value == "MANUAL":
                    teacher_id = None
                    manual_substitute_name = request.form.get(f"manual_teacher_{i}", "").strip()
                    if manual_substitute_name:
                        teacher_name = manual_substitute_name + " (Manual Entry)"
                        duplicate_key = (manual_substitute_name.casefold(), period)
                    else:
                        teacher_name = "Substitute Not Available"
                else:
                    try:
                        teacher_id = int(teacher_value)
                    except (TypeError, ValueError):
                        flash("Invalid substitute selection.", "danger")
                        return redirect(url_for("suggest_substitutions"))
                    if preview_conn is None:
                        preview_conn = connect_db()
                    lookup_started = time.perf_counter()
                    teacher_lookup_calls += 1
                    try:
                        teacher_name = get_teacher_name(teacher_id, conn=preview_conn)
                    finally:
                        teacher_lookup_seconds += time.perf_counter() - lookup_started
                    if not teacher_name:
                        flash("The selected substitute no longer exists.", "danger")
                        return redirect(url_for("suggest_substitutions"))
                    duplicate_key = (teacher_name.strip().casefold(), period)

                if duplicate_key is not None:
                    if duplicate_key in assigned_substitutes:
                        warning_name = manual_substitute_name or teacher_name
                        flash(
                            f"{warning_name} is already assigned to another class during Period {period}. "
                            "Please select a different substitute.",
                            "danger",
                        )
                        return redirect(url_for("suggest_substitutions"))
                    assigned_substitutes.add(duplicate_key)

                absent_teacher = request.form.get(f"absent_teacher_{i}", "").strip()
                preview_data.append({
                    "absence_id": absence_ids[0],
                    "absence_ids": absence_ids,
                    "period": period,
                    "class_name": class_name,
                    "group_label": group_label,
                    "teacher_id": teacher_id,
                    "teacher_name": teacher_name,
                    "manual_substitute_name": manual_substitute_name,
                    "absent_teacher": absent_teacher,
                })

            session["preview_substitutions"] = preview_data
            template_started = time.perf_counter()
            response = render_template("preview_substitutions.html", substitutions=preview_data)
            template_seconds = time.perf_counter() - template_started
            return response
        except Exception:
            outcome = "error"
            raise
        finally:
            if preview_conn is not None:
                try:
                    preview_conn.close()
                except Exception:
                    app.logger.exception("Failed to close preview substitutions DB connection")

            total_seconds = time.perf_counter() - preview_started
            print("\n" + "=" * 88, flush=True)
            print("[ALPHA_PERF] PREVIEW SUBSTITUTIONS POST", flush=True)
            print(
                f"[ALPHA_PERF] outcome={outcome} | requirements={request.form.get('count', '0')} "
                f"| teacher_lookups={teacher_lookup_calls}",
                flush=True,
            )
            print(
                f"[ALPHA_PERF] teacher_lookup_time={teacher_lookup_seconds:.4f}s "
                f"| template_render={template_seconds:.4f}s "
                f"| request_total={total_seconds:.4f}s",
                flush=True,
            )
            print(
                f"[ALPHA_PERF] Preview POST DB: connections={preview_db_stats['connection_count']} "
                f"({preview_db_stats['connection_seconds']:.4f}s) "
                f"| closes={preview_db_stats['close_count']} "
                f"({preview_db_stats['close_seconds']:.4f}s) "
                f"| SQL execute/executemany calls={preview_db_stats['query_count']} "
                f"({preview_db_stats['execute_seconds']:.4f}s) "
                f"| fetch={preview_db_stats['fetch_seconds']:.4f}s "
                f"| commits={preview_db_stats['commit_count']} "
                f"({preview_db_stats['commit_seconds']:.4f}s)",
                flush=True,
            )
            print("=" * 88, flush=True)


@app.route("/finalize_substitutions",methods=["POST"])
def finalize_substitutions():

    substitutions = session.get(
        "preview_substitutions",
        []
    )

    if substitutions:

        insert_substitutions_batch(
            substitutions
        )
        from notifications import notify_substitutions_finalized, safe_notification_call
        safe_notification_call(notify_substitutions_finalized, substitutions, session.get("user_id"))

    session.pop(
        "preview_substitutions",
        None
    )

    session.pop(
        "pending_absence_ids",
        None
    )

    flash(
        "Substitution timetable finalized successfully!",
        "success"
    )

    return redirect(
        url_for(
            "substitutions_page"
        )
    )

@app.route("/", methods=["GET", "POST"])
def login_page():
    if "role" in session:
        return redirect(url_for("home" if session["role"] == "admin" else "teacher_dashboard"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        if not username or not password or len(username) > 150 or len(password) > 1024:
            flash("Enter a valid username and password.", "danger")
            return render_template("login.html")

        from security import check_auth_rate_limit, clear_auth_rate_limit, RateLimitStoreUnavailable
        try:
            if not check_auth_rate_limit("account-login", username, subject_limit=10, ip_limit=120):
                flash("Too many sign-in attempts. Please try again in 15 minutes.", "danger")
                return render_template("login.html"), 429
            user = login_user(username, password)
        except RateLimitStoreUnavailable:
            app.logger.exception("Shared login rate limiter unavailable")
            flash("The authentication service is temporarily unavailable. Please try again.", "danger")
            return render_template("login.html"), 503
        except Exception:
            app.logger.exception("Web login failed because the user store was unavailable")
            flash("The authentication service is temporarily unavailable. Please try again.", "danger")
            return render_template("login.html"), 503

        if user:
            try:
                clear_auth_rate_limit("account-login", username, clear_ip=True)
            except RateLimitStoreUnavailable:
                app.logger.exception("Could not reset successful login rate-limit counters")
            session.clear()
            session.permanent = True
            session["login_at"] = int(time.time())
            session["user_id"] = user[0]
            session["username"] = user[1]
            session["role"] = user[2]
            session["teacher_id"] = user[3]
            session["session_version"] = int(user[4])
            return redirect(url_for("home" if user[2] == "admin" else "teacher_dashboard"))

        flash("Invalid username or password!", "danger")

    return render_template("login.html")

def _web_password_change_allowed(scope, subject):
    from security import check_auth_rate_limit, RateLimitStoreUnavailable
    try:
        return check_auth_rate_limit(scope, str(subject), subject_limit=5, ip_limit=60)
    except RateLimitStoreUnavailable:
        app.logger.exception("Shared password-change rate limiter unavailable")
        return None


def _web_password_is_valid(password):
    try:
        validate_new_password(password)
        return True
    except ValueError as error:
        flash(str(error), "danger")
        return False


@app.route(
    "/change_admin_password",
    methods=["GET", "POST"]
)
def change_admin_password():

    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if session["role"] != "admin":

        return redirect(
            url_for(
                "teacher_dashboard"
            )
        )

    if request.method == "POST":

        current_password = request.form[
            "current_password"
        ]

        new_password = request.form[
            "new_password"
        ]

        confirm_password = request.form[
            "confirm_password"
        ]

        if not isinstance(current_password, str) or len(current_password) > 1024:
            flash("Enter a valid current password.", "danger")
            return render_template("change_password.html")
        allowed = _web_password_change_allowed("user-password-change", session.get("user_id", "admin"))
        if allowed is None:
            flash("The password service is temporarily unavailable. Please try again.", "danger")
            return render_template("change_password.html"), 503
        if not allowed:
            flash("Too many password-change attempts. Please try again in 15 minutes.", "danger")
            return render_template("change_password.html"), 429
        user = login_user(
            "admin",
            current_password
        )

        if user is None:

            flash(
                "Current password is incorrect!",
                "danger"
            )

        elif new_password != confirm_password:

            flash(
                "Passwords do not match!",
                "danger"
            )

        elif not _web_password_is_valid(new_password):
            pass

        else:

            update_admin_password(
                new_password
            )
            from security import clear_auth_rate_limit, RateLimitStoreUnavailable
            try:
                clear_auth_rate_limit("user-password-change", str(session.get("user_id", "admin")))
            except RateLimitStoreUnavailable:
                app.logger.exception("Could not clear admin password-change rate limit")
            from notifications import notify_password_changed, safe_notification_call
            safe_notification_call(notify_password_changed, session.get("user_id"), "admin")

            session.clear()
            flash("Admin password changed successfully. Please sign in again.", "success")
            return redirect(url_for("login_page"))

    return render_template(
        "change_password.html"
    )

@app.route("/logout")
def logout():

    session.clear()

    flash(
        "Logged out successfully!",
        "success"
    )

    return redirect(
        url_for(
            "login_page"
        )
    )

@app.route("/export_substitutions_pdf")
def export_substitutions_pdf():

    # ---------------------------------
    # GET TODAY'S DATE
    # ---------------------------------

    today = date.today()


    # ---------------------------------
    # FETCH ONLY TODAY'S SUBSTITUTIONS
    # ---------------------------------
    records = fetch_only_today_substitutions(today)

    # ---------------------------------
    # CREATE PDF
    # ---------------------------------

    buffer = BytesIO()

    pdf = SimpleDocTemplate(
        buffer,
    )


    # ---------------------------------
    # PDF STYLES
    # ---------------------------------

    styles = getSampleStyleSheet()


    school_heading = Paragraph(

        "<b>ALPHA SCHOOL, CIT NAGAR</b>",

        styles["Title"]
    )

    system_heading_style=styles["Heading2"].clone("SystemHeading")

    system_heading = Paragraph(

        "<b>SUBSTITUTION MANAGEMENT SYSTEM</b>",

        system_heading_style
    )


    formatted_date = today.strftime(
        "%d-%m-%Y"
    )


    date_heading = Paragraph(

        f"<b>Date: {formatted_date}</b>",

        styles["Heading3"]
    )


    # ---------------------------------
    # TABLE DATA
    # ---------------------------------

    data = [

        [
            "Period",
            "Absent Teacher",
            "Class",
            "Substitute Teacher"
        ]

    ]


    for row in records:

        period = row[0]

        absent_teacher = row[1]

        class_name = row[2]

        substitute_teacher = row[3]

        manual_substitute_name = row[4]


        # Normal database teacher
        if substitute_teacher:

            teacher_name = substitute_teacher


        # Manual substitute
        elif manual_substitute_name:

            teacher_name = manual_substitute_name


        # No substitute available
        else:

            teacher_name = (
                "Substitute Not Available"
            )


        data.append(

            [
                period,
                absent_teacher,
                class_name,
                teacher_name
            ]

        )


    # ---------------------------------
    # CREATE TABLE
    # ---------------------------------

    table = Table(
        data
    )


    table.setStyle(

        TableStyle(

            [

                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.grey
                ),

                (
                    "TEXTCOLOR",
                    (0, 0),
                    (-1, 0),
                    colors.whitesmoke
                ),

                (
                    "BACKGROUND",
                    (0, 1),
                    (-1, -1),
                    colors.beige
                ),

                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    1,
                    colors.black
                ),

                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "MIDDLE"
                )

            ]

        )

    )


    # ---------------------------------
    # BUILD PDF
    # ---------------------------------

    elements = [

        school_heading,

        Spacer(1, 8),

        system_heading,

        Spacer(1, 20),

        date_heading,

        Spacer(1, 15),

        table

    ]


    pdf.build(
        elements
    )


    buffer.seek(0)


    return send_file(

        buffer,

        as_attachment=True,

        download_name=(
            f"substitutions_{formatted_date}.pdf"
        ),

        mimetype="application/pdf"
    )

@app.route("/export_substitutions_excel")
def export_substitutions_excel():

    today = datetime.today()

    date = today.strftime(
        "%Y-%m-%d"
    )

    day = today.strftime(
        "%A"
    )

    records = get_today_substitutions(
        date
    )

    wb = Workbook()

    ws = wb.active

    ws.title = "Substitutions"

    # Title
    ws.merge_cells(
        "A1:C1"
    )

    title = ws["A1"]

    title.value = (
    "ALPHA SUBSTITUTION MANAGEMENT SYSTEM"
)

    title.font = Font(
    bold=True,
    size=16
)

    title.alignment = Alignment(
    horizontal="center"
)

    # Subtitle
    ws.merge_cells(
    "A2:C2"
)

    subtitle = ws["A2"]

    subtitle.value = (
    f"Substitution Timetable for {date} ({day})"
)

    subtitle.font = Font(
    bold=True,
    size=13
)

    subtitle.alignment = Alignment(
    horizontal="center"
)

    title.font = Font(
        bold=True,
        size=14
    )

    title.alignment = Alignment(
        horizontal="center"
    )

    # Headers
    ws["A4"] = "Period"

    ws["B4"] = "Class"

    ws["C4"] = "Substitute Teacher"

    header_font = Font(
        bold=True
    )

    ws["A4"].font = header_font

    ws["B4"].font = header_font

    ws["C4"].font = header_font

    row_num = 5

    for row in records:

        teacher = row[2]

        if teacher is None:

            teacher = (
                "Substitute Not Available"
            )

        ws.cell(
            row=row_num,
            column=1,
            value=row[0]
        )

        ws.cell(
            row=row_num,
            column=2,
            value=row[1]
        )

        ws.cell(
            row=row_num,
            column=3,
            value=teacher
        )

        row_num += 1

    # Auto-adjust column width
    for column in ws.iter_cols():

        max_length = 0

        column_number = column[0].column

        for cell in column:

            if cell.value:

                max_length = max(
                    max_length,
                    len(str(cell.value)))

        ws.column_dimensions[
        get_column_letter(
            column_number
        )
    ].width = max_length + 2

    buffer = BytesIO()

    wb.save(
        buffer
    )

    buffer.seek(
        0
    )

    return send_file(

        buffer,

        as_attachment=True,

        download_name=
        f"Substitution_Timetable_{date}.xlsx",

        mimetype=
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@app.route("/export_absences_pdf")
def export_absences_pdf():

    records = get_all_absences_report()

    buffer = BytesIO()

    pdf = SimpleDocTemplate(
    buffer
)

    data = [

        [
            "Teacher",
            "Date",
            "Day"
        ]

    ]

    for row in records:

        data.append(

            [
                row[0],
                str(row[1]),
                row[2]
            ]

        )

    table = Table(
        data
    )

    table.setStyle(

        TableStyle(

            [

                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.grey
                ),

                (
                    "TEXTCOLOR",
                    (0, 0),
                    (-1, 0),
                    colors.whitesmoke
                ),

                (
                    "BACKGROUND",
                    (0, 1),
                    (-1, -1),
                    colors.beige
                ),

                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    1,
                    colors.black
                )

            ]

        )

    )

    pdf.build(

        [

            table

        ]

    )
    buffer.seek(0)

    return send_file(
    buffer,
    as_attachment=True,
    download_name="absences_report.pdf",
    mimetype="application/pdf"
)

@app.route(
    "/change_password",
    methods=["GET", "POST"]
)
def change_password():

    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if request.method == "POST":

        current_password = request.form[
            "current_password"
        ]

        new_password = request.form[
            "new_password"
        ]

        confirm_password = request.form[
            "confirm_password"
        ]

        if not isinstance(current_password, str) or len(current_password) > 1024:
            flash("Enter a valid current password.", "danger")
            return render_template("change_password.html")
        allowed = _web_password_change_allowed("user-password-change", session.get("user_id", "unknown"))
        if allowed is None:
            flash("The password service is temporarily unavailable. Please try again.", "danger")
            return render_template("change_password.html"), 503
        if not allowed:
            flash("Too many password-change attempts. Please try again in 15 minutes.", "danger")
            return render_template("change_password.html"), 429
        user = login_user(
            session["username"],
            current_password
        )

        if user is None:

            flash(
                "Current password is incorrect!",
                "danger"
            )

        elif new_password != confirm_password:

            flash(
                "Passwords do not match!",
                "danger"
            )

        elif not _web_password_is_valid(new_password):
            pass

        else:

            update_user_password(
                session["user_id"],
                new_password
            )
            from security import clear_auth_rate_limit, RateLimitStoreUnavailable
            try:
                clear_auth_rate_limit("user-password-change", str(session.get("user_id", "unknown")))
            except RateLimitStoreUnavailable:
                app.logger.exception("Could not clear user password-change rate limit")
            from notifications import notify_password_changed, safe_notification_call
            safe_notification_call(notify_password_changed, session.get("user_id"), session.get("role", "teacher"))

            session.clear()
            flash("Password changed successfully. Please sign in again.", "success")
            return redirect(url_for("login_page"))

    return render_template(
        "change_password.html"
    )

@app.route(
    "/change_staff_password",
    methods=["GET", "POST"]
)
def change_staff_password():
    if "role" not in session:
        return redirect(url_for("login_page"))
    if session["role"] != "admin":
        return redirect(url_for("teacher_dashboard"))

    if request.method == "POST":
        current_password = request.form.get("current_password") or ""
        new_password = request.form.get("new_password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        if not current_password or len(current_password) > 1024:
            flash("Enter a valid current staff password.", "danger")
            return render_template("change_password.html")

        allowed = _web_password_change_allowed("staff-password-change", session.get("user_id", "admin"))
        if allowed is None:
            flash("The password service is temporarily unavailable. Please try again.", "danger")
            return render_template("change_password.html"), 503
        if not allowed:
            flash("Too many staff-password change attempts. Please try again in 15 minutes.", "danger")
            return render_template("change_password.html"), 429

        if not verify_staff_password(current_password):
            flash("Current staff password is incorrect!", "danger")
        elif new_password != confirm_password:
            flash("Passwords do not match!", "danger")
        elif not _web_password_is_valid(new_password):
            pass
        else:
            update_staff_password(new_password)
            from security import clear_auth_rate_limit, RateLimitStoreUnavailable
            try:
                clear_auth_rate_limit("staff-password-change", str(session.get("user_id", "admin")))
            except RateLimitStoreUnavailable:
                app.logger.exception("Could not clear staff-password change rate limit")
            from notifications import notify_staff_password_changed, safe_notification_call
            safe_notification_call(notify_staff_password_changed, session.get("user_id"))
            session.pop("staff_verified", None)
            session.pop("staff_password_hash", None)
            flash("Staff password changed successfully!", "success")
            return redirect(url_for("home"))

    return render_template("change_password.html")

@app.route("/upcoming_absences")
def upcoming_absences():

    name = request.args.get(
        "name",
        ""
    )

    date = request.args.get(
        "date",
        ""
    )

    if name or date:

        absences = search_upcoming_absences(
            name,
            date
        )

    else:

        absences = fetch_upcoming_absences()

    return render_template(
        "upcoming_absences.html",
        absences=absences,
        search_name=name,
        search_date=date
    )

@app.route("/previous_absences")
def previous_absences():

    name = request.args.get(
        "name",
        ""
    )

    date = request.args.get(
        "date",
        ""
    )

    if name or date:

        absences = search_previous_absences(
            name,
            date
        )

    else:

        absences = fetch_absences()

    return render_template(

        "previous_absences.html",

        absences=absences,

        search_name=name,

        search_date=date
    )

@app.route("/today_substitutions")
def today_substitutions():

    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if session["role"] != "admin":
        verified_hash = session.get("staff_password_hash")
        current_hash = get_staff_password()
        if (not session.get("staff_verified") or not verified_hash
                or not current_hash or not hmac.compare_digest(str(verified_hash), str(current_hash))):
            session.pop("staff_verified", None)
            session.pop("staff_password_hash", None)
            return redirect(url_for("staff_password"))

    today = datetime.today().strftime(
        "%Y-%m-%d"
    )

    substitutions = get_today_substitutions(
        today
    )

    return render_template(

        "today_substitutions.html",

        substitutions=substitutions,

        today=today
    )

@app.route(
    "/staff_password",
    methods=["GET", "POST"]
)
def staff_password():

    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if request.method == "POST":

        password = request.form.get("password") or ""
        if not password or len(password) > 1024:
            flash("Enter a valid staff password.", "danger")
            return render_template("staff_password.html")
        from security import check_auth_rate_limit, clear_auth_rate_limit, RateLimitStoreUnavailable
        try:
            # Scope attempts to this authenticated staff account and IP, with a
            # broader IP ceiling. This avoids one teacher locking out everyone
            # sharing the school's network address.
            allowed = check_auth_rate_limit(
                "staff-shared-password", str(session["user_id"]),
                subject_limit=10, ip_limit=120,
            )
        except RateLimitStoreUnavailable:
            app.logger.exception("Shared staff-password rate limiter unavailable")
            flash("The authentication service is temporarily unavailable.", "danger")
            return render_template("staff_password.html"), 503
        if not allowed:
            flash("Too many incorrect attempts. Please try again in 15 minutes.", "danger")
            return render_template("staff_password.html"), 429

        if verify_staff_password(password):
            try:
                clear_auth_rate_limit("staff-shared-password", str(session["user_id"]))
            except RateLimitStoreUnavailable:
                app.logger.exception("Could not reset staff-password rate limit")
            session["staff_verified"] = True
            session["staff_password_hash"] = get_staff_password()

            return redirect(
        url_for(
            "today_substitutions"
        )
    )

        flash(
    "Incorrect Staff Password!",
    "danger"
)

    return render_template(
        "staff_password.html"
    )

@app.route("/my_absences")
def my_absences():

    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if session["role"] != "teacher":

        return redirect(
            url_for(
                "home"
            )
        )

    absences = get_my_absences(
        session["teacher_id"]
    )

    return render_template(

        "my_absences.html",

        absences=absences
    )

@app.route("/my_substitutions")
def my_substitutions():

    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if session["role"] != "teacher":

        return redirect(
            url_for(
                "home"
            )
        )

    substitutions = get_my_substitutions(
        session["teacher_id"]
    )

    return render_template(

        "my_substitutions.html",

        substitutions=substitutions
    )

@app.route("/my_timetable")
def my_timetable():

    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if session["role"] != "teacher":

        return redirect(
            url_for(
                "home"
            )
        )

    timetable = get_teacher_full_timetable(
        session["teacher_id"]
    )

    return render_template(

        "my_timetable.html",

        timetable=timetable
    )

@app.route("/teacher_dashboard")
def teacher_dashboard():

    if "role" not in session:

        return redirect(
            url_for(
                "login_page"
            )
        )

    if session["role"] != "teacher":

        return redirect(
            url_for(
                "home"
            )
        )

    teacher = get_teacher_details(
        session["teacher_id"]
    )

    return render_template(

        "teacher_dashboard.html",

        teacher=teacher
    )

@app.route("/previous_substitutions")
def previous_substitutions():

    teacher_name = request.args.get(
        "teacher_name",
        ""
    )

    date = request.args.get(
        "date",
        ""
    )

    if teacher_name or date:

        substitutions = search_previous_substitutions(
            teacher_name,
            date
        )

    else:

        substitutions = fetch_substitutions()

    total_substitutions = len(
        substitutions
    )

    return render_template(
        "previous_substitutions.html",

        substitutions=substitutions,

        search_teacher=teacher_name,

        selected_date=date,

        total_substitutions=total_substitutions
    )

@app.route("/upcoming_substitutions")
def upcoming_substitutions():

    teacher_name = request.args.get(
        "teacher_name",
        ""
    )

    date = request.args.get(
        "date",
        ""
    )

    if teacher_name or date:

        substitutions = search_upcoming_substitutions(
            teacher_name,
            date
        )

    else:

        substitutions = fetch_upcoming_substitutions()

    total_substitutions = len(
        substitutions
    )

    return render_template(
        "upcoming_substitutions.html",

        substitutions=substitutions,

        search_teacher=teacher_name,

        selected_date=date,

        total_substitutions=total_substitutions,

        teachers=fetch_all_teachers()
    )

@app.route("/substitutions")
def substitutions_page():

    teacher_name = request.args.get(
        "teacher_name",
        ""
    )

    date = request.args.get(
        "date",
        ""
    )

    # If searching, search all records
    if teacher_name or date:

        substitutions = (
            search_today_substitutions_with_absent_teacher(
                teacher_name,
                date
            )
        )

    # Otherwise show today's substitutions
    else:

        today = datetime.today().strftime(
            "%Y-%m-%d"
        )

        substitutions = (
            search_today_substitutions_with_absent_teacher(
                "",
                today
            )
        )

    total_substitutions = len(
        substitutions
    )

    return render_template(

        "substitutions.html",

        substitutions=substitutions,

        search_teacher=teacher_name,

        selected_date=date,

        total_substitutions=total_substitutions,

        teachers=fetch_all_teachers()
    )

@app.route("/update_substitution_teacher/<int:substitution_id>", methods=["POST"])
def update_substitution_teacher_route(substitution_id):
    """Update only the substitute teacher for a current/upcoming row."""
    return_to = request.form.get("return_to", "today")
    return_teacher_name = request.form.get("return_teacher_name", "").strip()
    return_date = request.form.get("return_date", "").strip()

    target_endpoint = "upcoming_substitutions" if return_to == "upcoming" else "substitutions_page"
    filter_args = {}
    if return_teacher_name:
        filter_args["teacher_name"] = return_teacher_name
    if return_date:
        filter_args["date"] = return_date

    try:
        raw_teacher_id = request.form.get("teacher_id", "").strip()
        teacher_id = int(raw_teacher_id)
        from notifications import get_substitution_notification_context
        try:
            previous_assignment = get_substitution_notification_context(substitution_id)
        except Exception:
            app.logger.exception("Could not snapshot substitution %s before editing; continuing with Alpha's existing validator", substitution_id)
            previous_assignment = None
        status = save_substitution_teacher(substitution_id, teacher_id)
        if status == "updated":
            from notifications import notify_substitution_reassigned, safe_notification_call
            safe_notification_call(notify_substitution_reassigned, previous_assignment, teacher_id, session.get("user_id"))
    except (TypeError, ValueError):
        status = "invalid_input"
    except Exception:
        app.logger.exception("Failed to update substitute for substitution %s", substitution_id)
        status = "update_failed"

    messages = {
        "updated": ("Substitute teacher updated successfully!", "success"),
        "unchanged": ("That teacher is already assigned to this substitution.", "info"),
        "invalid_input": ("Please select a valid substitute teacher.", "danger"),
        "not_found": ("The substitution record could not be found.", "danger"),
        "invalid_period": ("The substitution has an invalid period.", "danger"),
        "no_linked_absence": ("This substitution has no linked absence record and cannot be edited.", "danger"),
        "inconsistent_absence_dates": ("The linked absences do not share one date and day. This substitution cannot be edited.", "danger"),
        "past_substitution": ("Previous substitutions cannot be edited.", "danger"),
        "teacher_not_found": ("The selected teacher could not be found.", "danger"),
        "special_unavailable": ("The selected teacher is unavailable on that day.", "danger"),
        "teacher_absent": ("The selected teacher is marked absent on that date and cannot be assigned.", "danger"),
        "teacher_busy": ("The selected teacher is busy or already has a class during this period.", "danger"),
        "already_assigned": ("The selected teacher is already assigned as a substitute for another class during this period.", "danger"),
        "update_failed": ("The substitute could not be updated because of a database error. Please try again.", "danger"),
    }
    message, category = messages.get(status, ("The substitute could not be updated.", "danger"))
    flash(message, category)
    return redirect(url_for(target_endpoint, **filter_args))

@app.route("/delete_absence/<int:absence_id>", methods=["POST"])
def delete_absence_page(absence_id):
    from notifications import get_absence_notification_context
    try:
        absence_context = get_absence_notification_context(absence_id)
    except Exception:
        app.logger.exception("Could not snapshot absence %s before deletion; continuing with Alpha's existing delete helper", absence_id)
        absence_context = None
    delete_absence(absence_id)
    from notifications import notify_absence_deleted, safe_notification_call
    safe_notification_call(notify_absence_deleted, absence_context, session.get("user_id"))

    flash(
        "Absence deleted successfully!",
        "danger"
    )

    return_to = request.form.get("return_to", "absences_page")
    return_name = request.form.get("return_name", "").strip()
    return_date = request.form.get("return_date", "").strip()

    # Preserve the search state and remain on the page that initiated deletion.
    filter_args = {}
    if return_name:
        filter_args["name"] = return_name
    if return_date:
        filter_args["date"] = return_date

    if return_to == "previous_absences":
        return redirect(url_for("previous_absences", **filter_args))

    if return_to == "upcoming_absences":
        return redirect(url_for("upcoming_absences", **filter_args))

    # Keep the existing default behaviour for Today's Absences and any
    # older forms that do not submit a return_to field.
    return redirect(url_for("absences_page"))

@app.route("/record_absence", methods=["GET", "POST"])
def record_absence_page():

    if request.method == "POST":
        post_started_at_epoch = time.time()
        post_start = time.perf_counter()
        trace_id = secrets.token_hex(4)

        teacher_lookup_seconds = 0.0
        duplicate_check_seconds = 0.0
        absence_insert_seconds = 0.0
        teacher_lookup_calls = 0
        duplicate_check_calls = 0
        absence_insert_calls = 0
        teacher_lookup_queries = 0
        duplicate_check_queries = 0
        absence_insert_queries = 0

        with track_database_queries() as post_db_stats:
            preparation_start = time.perf_counter()
            date = request.form["date"]
            day = datetime.strptime(
                date,
                "%Y-%m-%d"
            ).strftime(
                "%A"
            )
            teacher_names = request.form.getlist("teachers")
            input_preparation_seconds = time.perf_counter() - preparation_start

            if not teacher_names:
                flash(
                    "Please select at least one teacher!",
                    "danger"
                )
                return redirect(url_for("record_absence_page"))

            absence_ids = []
            absence_notification_rows = []
            duplicates = 0

            # Reuse one TiDB connection for this POST instead of opening three
            # separate connections for every selected teacher. The SQL, order
            # of checks/inserts, and per-insert commit behavior stay unchanged.
            post_connection = connect_db()
            try:
                for teacher_name in teacher_names:
                    query_count_before = post_db_stats["query_count"]
                    function_start = time.perf_counter()
                    teacher_id = get_teacher_id(teacher_name, conn=post_connection)
                    teacher_lookup_seconds += time.perf_counter() - function_start
                    teacher_lookup_calls += 1
                    teacher_lookup_queries += post_db_stats["query_count"] - query_count_before

                    if teacher_id is None:
                        flash(f"Teacher '{teacher_name}' not found in the system.", "danger")
                        continue

                    query_count_before = post_db_stats["query_count"]
                    function_start = time.perf_counter()
                    already_absent = absence_exists(teacher_id, date, conn=post_connection)
                    duplicate_check_seconds += time.perf_counter() - function_start
                    duplicate_check_calls += 1
                    duplicate_check_queries += post_db_stats["query_count"] - query_count_before

                    if already_absent:
                        duplicates += 1
                        continue

                    query_count_before = post_db_stats["query_count"]
                    function_start = time.perf_counter()
                    absence_id = record_absence(teacher_id, date, day, conn=post_connection)
                    absence_insert_seconds += time.perf_counter() - function_start
                    absence_insert_calls += 1
                    absence_insert_queries += post_db_stats["query_count"] - query_count_before
                    absence_ids.append(absence_id)
                    absence_notification_rows.append((teacher_id, absence_id, teacher_name))
            finally:
                # This route owns the shared connection; helper functions do not
                # close caller-owned connections.
                post_connection.close()

            bookkeeping_start = time.perf_counter()
            # Preserve the existing session hand-off to the suggestions page.
            session["pending_absence_ids"] = absence_ids

            if absence_ids:
                count = len(absence_ids)
                if count == 1:
                    flash("1 absence recorded successfully!", "success")
                else:
                    flash(f"{count} absences recorded successfully!", "success")

            if duplicates:
                if duplicates == 1:
                    flash("1 teacher was already marked absent.", "warning")
                else:
                    flash(f"{duplicates} teachers were already marked absent.", "warning")

            post_bookkeeping_seconds = time.perf_counter() - bookkeeping_start

        # Keep the original POST timing boundary before optional notifications.
        post_total_seconds = time.perf_counter() - post_start
        session["_substitution_perf_trace"] = {
            "trace_id": trace_id,
            "started_at_epoch": post_started_at_epoch,
            "selected_teacher_count": len(teacher_names),
            "inserted_absence_count": len(absence_ids),
            "duplicate_count": duplicates,
            "input_preparation_seconds": input_preparation_seconds,
            "teacher_lookup_seconds": teacher_lookup_seconds,
            "teacher_lookup_calls": teacher_lookup_calls,
            "teacher_lookup_queries": teacher_lookup_queries,
            "duplicate_check_seconds": duplicate_check_seconds,
            "duplicate_check_calls": duplicate_check_calls,
            "duplicate_check_queries": duplicate_check_queries,
            "absence_insert_seconds": absence_insert_seconds,
            "absence_insert_calls": absence_insert_calls,
            "absence_insert_queries": absence_insert_queries,
            "post_bookkeeping_seconds": post_bookkeeping_seconds,
            "post_total_seconds": post_total_seconds,
            "db_stats": dict(post_db_stats),
        }

        # Notify only after each absence helper has committed and after leaving
        # SQL instrumentation so notification reads/writes do not pollute the
        # existing Alpha substitution performance measurements.
        from notifications import notify_absence_created, safe_notification_call
        for teacher_id, absence_id, teacher_name in absence_notification_rows:
            safe_notification_call(notify_absence_created, teacher_id, absence_id, date, day,
                                   session.get("user_id"), teacher_name)

        return redirect(url_for("suggest_substitutions"))

    teachers = get_teacher_names()
    return render_template(
        "record_absence.html",
        teachers=teachers
    )

@app.route("/absences")
def absences_page():

    name = request.args.get(
        "name",
        ""
    )

    date = request.args.get(
        "date",
        ""
    )

    # If user searches by name or date
    if name or date:

        absences = search_absences(
            name,
            date
        )

    # Otherwise show today's absences
    else:

        today = datetime.today().strftime(
            "%Y-%m-%d"
        )

        absences = get_absences_by_date(
            today
        )

    return render_template(

        "absences.html",

        absences=absences,

        search_name=name,

        search_date=date
    )

@app.route("/add_teacher", methods=["GET", "POST"])
def add_teacher_page():

    classes = [
    "XII-A", "XII-B",
    "XI-A", "XI-B",
    "X-A", "X-B", "X-C",
    "IX-A", "IX-B", "IX-C",
    "VIII-A", "VIII-B", "VIII-C", "VIII-D",
    "VII-A", "VII-B", "VII-C", "VII-D",
    "VI-A", "VI-B", "VI-C", "VI-D",
    "V-A", "V-B", "V-C", "V-D",
    "IV-A", "IV-B", "IV-C", "IV-D",
    "III-A", "III-B", "III-C", "III-D",
    "II-A", "II-B", "II-C", "II-D",
    "I-A", "I-B", "I-C", "I-D",
    "UKG-A", "UKG-B", "UKG-C",
    "LKG-A", "LKG-B", "LKG-C",
    "Pre-KG"]

    if request.method == "POST":

        name = request.form["name"]

        subject = request.form["subject"]

        contact = request.form["contact"]

        classes_selected = request.form.getlist("classes")

        timetable = []

        days = [

            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday"

        ]

        for day in days:

            periods = []

            for i in range(1, 10):

                periods.append(

                    request.form[
                        f"{day}_period{i}"
                    ]

                )

            timetable.append([day] + periods)

        try:
            # Complete the count query before creating the account so a later
            # dashboard-count failure cannot hide the generated initial password.
            existing_teacher_count = count_teachers()
            initial_username, initial_password = add_teacher(
                name,
                subject,
                contact,
                timetable,
                classes_selected
            )
            from notifications import notify_account_created_by_name, safe_notification_call
            safe_notification_call(notify_account_created_by_name, name)

            # Render the one-time credentials directly in this HTTPS response.
            # Do not flash them: Flask's default session is a signed client-side
            # cookie, not an encrypted secret store.
            num_columns = 4
            rows_per_column = math.ceil(len(classes) / num_columns)
            class_columns = [
                classes[i:i + rows_per_column]
                for i in range(0, len(classes), rows_per_column)
            ]
            return render_template(
                "add_teacher.html",
                total_teachers=existing_teacher_count + 1,
                class_columns=class_columns,
                initial_credentials={
                    "username": initial_username,
                    "password": initial_password,
                },
            ), 200, {"Cache-Control": "no-store, private"}

        except ValueError as e:

            flash(str(e), "danger")

            return redirect(url_for("add_teacher_page"))
        
        except IntegrityError:

            flash(f"Teacher with name '{name}' already exists in the system.", "danger")

            return redirect(url_for("add_teacher_page"))

    num_columns = 4
    rows_per_column = math.ceil(len(classes) / num_columns)
    class_columns = [
    classes[i:i + rows_per_column]
    for i in range(0, len(classes), rows_per_column)]

    return render_template(

        "add_teacher.html",

        total_teachers=count_teachers(),

        class_columns=class_columns)

@app.route("/count_absent/<date>")
def count_absent(date):

    count = count_absent_teachers(date)

    return {
        "count": count
    }

@app.route("/export_timetable_pdf/<int:teacher_id>")
def export_timetable_pdf(teacher_id):

    teacher = get_teacher(teacher_id)

    timetable = get_teacher_timetable(
        teacher_id
    )

    if not teacher:

        flash(
            "Teacher not found!",
            "danger"
        )

        return redirect(
            url_for("teachers_page")
        )


    teacher_name = teacher[1]


    # Create PDF in memory

    buffer = BytesIO()


    document = SimpleDocTemplate(

        buffer,

        pagesize=landscape(A4),

        rightMargin=30,

        leftMargin=30,

        topMargin=30,

        bottomMargin=30

    )


    elements = []


    styles = getSampleStyleSheet()


    # School title

    school_title = Paragraph(

        "<b>ALPHA SCHOOL</b>",

        styles["Title"]

    )


    elements.append(
        school_title
    )


    elements.append(
        Spacer(1, 10)
    )


    # Timetable title

    timetable_title = Paragraph(

        "<b>TEACHER TIMETABLE</b>",

        styles["Heading2"]

    )


    elements.append(
        timetable_title
    )


    elements.append(
        Spacer(1, 10)
    )


    # Teacher name

    teacher_paragraph = Paragraph(

        f"<b>Teacher:</b> {html_escape(str(teacher_name))}",

        styles["Heading3"]

    )


    elements.append(
        teacher_paragraph
    )


    elements.append(
        Spacer(1, 20)
    )


    # Table headings

    table_data = [

        [
            "Day",
            "P1",
            "P2",
            "P3",
            "P4",
            "P5",
            "P6",
            "P7",
            "P8",
            "P9"
        ]

    ]


    # Add timetable rows

    for row in timetable:

        table_data.append(
            list(row)
        )


    table = Table(

        table_data,

        repeatRows=1

    )


    table.setStyle(

        TableStyle(

            [

                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.lightgrey
                ),

                (
                    "TEXTCOLOR",
                    (0, 0),
                    (-1, 0),
                    colors.black
                ),

                (
                    "FONTNAME",
                    (0, 0),
                    (-1, 0),
                    "Helvetica-Bold"
                ),

                (
                    "ALIGN",
                    (0, 0),
                    (-1, -1),
                    "CENTER"
                ),

                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "MIDDLE"
                ),

                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    1,
                    colors.black
                ),

                (
                    "BOTTOMPADDING",
                    (0, 0),
                    (-1, -1),
                    8
                ),

                (
                    "TOPPADDING",
                    (0, 0),
                    (-1, -1),
                    8
                )

            ]

        )

    )


    elements.append(
        table
    )


    document.build(
        elements
    )


    buffer.seek(0)


    # Safe filename

    safe_teacher_name = (
        teacher_name
        .replace(" ", "_")
        .replace("/", "_")
    )


    return send_file(

        buffer,

        as_attachment=True,

        download_name=
        f"{safe_teacher_name}_Timetable.pdf",

        mimetype="application/pdf"

    )

@app.route("/export_timetable_excel/<int:teacher_id>")
def export_timetable_excel(teacher_id):

    teacher = get_teacher(teacher_id)

    timetable = get_teacher_timetable(
        teacher_id
    )


    if not teacher:

        flash(
            "Teacher not found!",
            "danger"
        )

        return redirect(
            url_for("teachers_page")
        )


    teacher_name = teacher[1]


    # Create workbook

    workbook = Workbook()

    worksheet = workbook.active

    worksheet.title = "Timetable"


    # Main title

    worksheet.merge_cells(
        "A1:J1"
    )


    worksheet["A1"] = (
        "ALPHA SCHOOL"
    )


    worksheet["A1"].font = Font(

        bold=True,

        size=18

    )


    worksheet["A1"].alignment = Alignment(

        horizontal="center"

    )


    # Timetable heading

    worksheet.merge_cells(
        "A2:J2"
    )


    worksheet["A2"] = (
        "TEACHER TIMETABLE"
    )


    worksheet["A2"].font = Font(

        bold=True,

        size=14

    )


    worksheet["A2"].alignment = Alignment(

        horizontal="center"

    )


    # Teacher name

    worksheet.merge_cells(
        "A3:J3"
    )


    worksheet["A3"] = (
        f"Teacher: {teacher_name}"
    )


    worksheet["A3"].font = Font(

        bold=True

    )


    worksheet["A3"].alignment = Alignment(

        horizontal="center"

    )


    # Headers

    headers = [

        "Day",

        "P1",

        "P2",

        "P3",

        "P4",

        "P5",

        "P6",

        "P7",

        "P8",

        "P9"

    ]


    for column, heading in enumerate(

        headers,

        start=1

    ):

        cell = worksheet.cell(

            row=5,

            column=column,

            value=heading

        )


        cell.font = Font(

            bold=True

        )


        cell.alignment = Alignment(

            horizontal="center",

            vertical="center"

        )


    # Add timetable data

    for row_number, row in enumerate(

        timetable,

        start=6

    ):

        for column_number, value in enumerate(

            row,

            start=1

        ):

            cell = worksheet.cell(

                row=row_number,

                column=column_number,

                value=value

            )


            cell.alignment = Alignment(

                horizontal="center",

                vertical="center"

            )


    # Borders

    thin_border = Border(

        left=Side(style="thin"),

        right=Side(style="thin"),

        top=Side(style="thin"),

        bottom=Side(style="thin")

    )


    for row in worksheet.iter_rows(

        min_row=5,

        max_row=worksheet.max_row,

        min_col=1,

        max_col=10

    ):

        for cell in row:

            cell.border = thin_border


    # Automatic column widths

    for column in range(

        1,

        11

    ):

        max_length = 0


        column_letter = get_column_letter(

            column

        )


        for cell in worksheet[

            column_letter

        ]:

            if cell.value:

                max_length = max(

                    max_length,

                    len(str(cell.value))

                )


        worksheet.column_dimensions[

            column_letter

        ].width = (

            max_length + 4

        )


    # Save Excel in memory

    buffer = BytesIO()


    workbook.save(
        buffer
    )


    buffer.seek(0)


    safe_teacher_name = (
        teacher_name
        .replace(" ", "_")
        .replace("/", "_")
    )


    return send_file(

        buffer,

        as_attachment=True,

        download_name=
        f"{safe_teacher_name}_Timetable.xlsx",

        mimetype=
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    )

@app.route("/timetable/<int:teacher_id>")
def timetable_page(teacher_id):

    timetable = get_teacher_timetable(
        teacher_id
    )

    return render_template(
        "timetable.html",
        timetable=timetable,
        teacher_id=teacher_id
    )

@app.route("/edit_teacher/<int:teacher_id>", methods=["GET", "POST"])
def edit_teacher_page(teacher_id):

    if request.method == "POST":

        name = request.form["name"]
        subject = request.form["subject"]
        contact = request.form["contact"]

        selected_classes = request.form.getlist(
            "classes"
        )

        # Prepare timetable
        timetable = []

        days = [
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday"
        ]

        for day in days:

            periods = []

            for i in range(1, 10):

                periods.append(
                    request.form[
                        f"{day}_period{i}"
                    ]
                )

            timetable.append(
                [day] + periods
            )

        # Snapshot the old timetable and class capabilities for post-commit alerts.
        try:
            old_timetable = get_full_timetable(teacher_id)
            old_classes = get_teacher_classes(teacher_id)
        except Exception:
            app.logger.exception("Could not snapshot teacher timetable before saving; continuing with Alpha's existing update helper")
            old_timetable, old_classes = None, None

        # Update teacher information,
        # capable classes and timetable
        # using ONE database connection

        update_teacher_full(
            teacher_id,
            name,
            subject,
            contact,
            selected_classes,
            timetable
        )
        from notifications import notify_timetable_changes, safe_notification_call
        safe_notification_call(notify_timetable_changes, teacher_id, name, old_timetable,
                               timetable, old_classes, selected_classes, session.get("user_id"))

        flash(
            "Changes saved successfully!",
            "success"
        )

        return redirect(
            url_for(
                "teachers_page"
            )
        )


    # GET request

    teacher = get_teacher(
        teacher_id
    )

    timetable = get_full_timetable(
        teacher_id
    )

    teacher_classes = get_teacher_classes(
        teacher_id
    )

    classes = [
        "XII-A", "XII-B",
        "XI-A", "XI-B",
        "X-A", "X-B", "X-C",
        "IX-A", "IX-B", "IX-C",
        "VIII-A", "VIII-B", "VIII-C", "VIII-D",
        "VII-A", "VII-B", "VII-C", "VII-D",
        "VI-A", "VI-B", "VI-C", "VI-D",
        "V-A", "V-B", "V-C", "V-D",
        "IV-A", "IV-B", "IV-C", "IV-D",
        "III-A", "III-B", "III-C", "III-D",
        "II-A", "II-B", "II-C", "II-D",
        "I-A", "I-B", "I-C", "I-D",
        "UKG-A", "UKG-B", "UKG-C",
        "LKG-A", "LKG-B", "LKG-C",
        "Pre-KG"
    ]

    num_columns = 4

    rows_per_column = math.ceil(
        len(classes) / num_columns
    )

    class_columns = [

        classes[
            i:i + rows_per_column
        ]

        for i in range(
            0,
            len(classes),
            rows_per_column
        )
    ]

    return render_template(
        "edit_teacher.html",
        teacher=teacher,
        timetable=timetable,
        teacher_classes=teacher_classes,
        class_columns=class_columns
    )

@app.route("/delete_teacher/<int:teacher_id>", methods=["POST"])
def delete_teacher_page(teacher_id):

    delete_teacher(teacher_id)

    flash(
    "Teacher deleted successfully!",
    "danger"
)

    return redirect(url_for("teachers_page"))

@app.route("/teachers")
def teachers_page():

    name = request.args.get(
        "name",
        ""
    )

    if name:

        teachers = search_teachers(
            name
        )

    else:

        teachers = fetch_all_teachers()

    return render_template(
        "teachers.html",

        teachers=teachers,

        search_name=name
    )


if __name__ == "__main__":
    # Bind to the LAN interface so a phone on the same private Wi-Fi network
    # can reach the local development server. Production WSGI servers ignore
    # this block and use their configured bind address.
    app.run(
        host=os.environ.get("FLASK_HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
    
