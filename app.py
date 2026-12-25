import os
import json
import urllib.request
import urllib.error
import sqlite3
from database import connect as connect_database, DB_INTEGRITY_ERRORS
from datetime import datetime
import io
import base64
import qrcode
from urllib.parse import quote
import hashlib
import hmac
import secrets
import smtplib
import time
from email.message import EmailMessage
import threading
import traceback
from dotenv import load_dotenv
from flask import send_file

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    LongTable
)
from werkzeug.security import generate_password_hash,check_password_hash
from flask import (
    Flask, render_template, request,
    redirect, url_for, session, flash
)

from werkzeug.security import (
    generate_password_hash,
    check_password_hash
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# =====================================================
# ENVIRONMENT AND DATABASE CONFIGURATION
# =====================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Load .env file from the same folder as app.py
ENV_FILE = os.path.join(BASE_DIR, ".env")
load_dotenv(dotenv_path=ENV_FILE)

# Database location
DB_FILE = os.path.join(BASE_DIR, "parking.db")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip() or None
POSTGRES_SCHEMA_FILE = os.path.join(BASE_DIR, "postgres_schema.sql")


# =====================================================
# FLASK CONFIGURATION
# =====================================================

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates")
)

# Load secret key from environment
app.secret_key = os.environ.get("FLASK_SECRET_KEY")

if not app.secret_key:
    raise RuntimeError(
        "FLASK_SECRET_KEY is not set. Please check your .env file."
    )

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"


# =====================================================
# DATABASE CONFIGURATION
# =====================================================

def get_db():
    return connect_database(DB_FILE, DATABASE_URL)
# =====================================================
# AUTOMATIC DATABASE BACKUP
# =====================================================

BACKUP_DIR = os.path.join(BASE_DIR, "backups")

BACKUP_INTERVAL_SECONDS = 24 * 60 * 60

_backup_lock = threading.Lock()
_backup_thread = None


def create_database_backup():

    if not os.path.exists(DB_FILE):
        raise FileNotFoundError(
            f"Original database not found: {DB_FILE}"
        )

    os.makedirs(BACKUP_DIR, exist_ok=True)

    timestamp = datetime.now().strftime(
        "%Y-%m-%d_%H-%M-%S-%f"
    )

    backup_name = f"parking_backup_{timestamp}.db"

    backup_path = os.path.join(
        BACKUP_DIR,
        backup_name
    )

    temporary_path = backup_path + ".tmp"

    with _backup_lock:

        source_conn = None
        backup_conn = None

        try:

            source_conn = sqlite3.connect(
                DB_FILE,
                timeout=30
            )

            backup_conn = sqlite3.connect(
                temporary_path,
                timeout=30
            )

            # Safely copy the live SQLite database
            source_conn.backup(
                backup_conn,
                pages=100,
                sleep=0.1
            )

            # Check whether the backup database is valid
            check = backup_conn.execute(
                "PRAGMA integrity_check"
            ).fetchone()

            if not check or check[0] != "ok":
                raise sqlite3.DatabaseError(
                    "Backup integrity check failed."
                )

            backup_conn.close()
            backup_conn = None

            source_conn.close()
            source_conn = None

            # Rename completed backup file
            os.replace(
                temporary_path,
                backup_path
            )

            app.logger.info(
                "Database backup created: %s",
                backup_path
            )

            print(
                "\nDATABASE BACKUP SUCCESSFUL:"
            )
            print(backup_path)

            return backup_path

        except Exception:

            app.logger.exception(
                "Database backup failed"
            )

            raise

        finally:

            if backup_conn is not None:
                backup_conn.close()

            if source_conn is not None:
                source_conn.close()

            if os.path.exists(temporary_path):
                os.remove(temporary_path)


def automatic_backup_worker():

    while True:

        time.sleep(BACKUP_INTERVAL_SECONDS)

        try:

            create_database_backup()

        except Exception:

            app.logger.exception(
                "Automatic daily backup failed"
            )


def start_automatic_backup():

    global _backup_thread

    # SQLite file backups do not apply to Neon PostgreSQL.
    if DATABASE_URL:
        app.logger.info("SQLite automatic backup disabled in PostgreSQL mode.")
        return

    if (
        _backup_thread is not None
        and _backup_thread.is_alive()
    ):
        return

    # Create the first backup when the application starts
    try:

        create_database_backup()

    except Exception:

        app.logger.exception(
            "Initial database backup failed"
        )

    # Continue creating a backup every 24 hours
    _backup_thread = threading.Thread(
        target=automatic_backup_worker,
        daemon=True,
        name="SmartParkingBackup"
    )

    _backup_thread.start()


# =====================================================
# CREATE LOGIN HISTORY TABLE
# =====================================================

def create_login_history_table():

    if DATABASE_URL:
        # login_history is included in postgres_schema.sql.
        return

    conn = get_db()

    try:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS login_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                email TEXT NOT NULL,
                login_time TEXT DEFAULT CURRENT_TIMESTAMP,
                logout_time TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id)
            )
        """)

        conn.commit()

    finally:
        conn.close()


# =====================================================
# SEND PASSWORD RESET OTP EMAIL
# =====================================================


def send_reset_otp_email(receiver_email, otp):

    resend_api_key = os.environ.get("RESEND_API_KEY")

    if not resend_api_key:
        raise RuntimeError("RESEND_API_KEY is missing.")

    payload = {
        "from": "Smart Parking <onboarding@resend.dev>",
        "to": [receiver_email],
        "subject": "Smart Parking - Password Reset OTP",
        "text": f"""
Hello,

Your Smart Parking password reset OTP is:

{otp}

This OTP is valid for 5 minutes.
You have a maximum of 5 verification attempts.

If you did not request this, please ignore this email.

Smart Parking System
"""
    }

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {resend_api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SmartParking/1.0"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            if response.status not in (200, 201):
                raise RuntimeError("Resend email request failed.")

    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Resend API error: {e.code} - {error_body}")

    except Exception as e:
        raise RuntimeError(f"Email sending failed: {e}")



# =====================================================
# CREATE DATABASE TABLES
# =====================================================

def create_table():

    if DATABASE_URL:
        conn = get_db()
        try:
            with open(POSTGRES_SCHEMA_FILE, "r", encoding="utf-8") as schema_file:
                schema = schema_file.read()
            for statement in schema.split(";"):
                statement = statement.strip()
                if statement:
                    conn.execute(statement)
            conn.commit()
            app.logger.info("PostgreSQL schema checked successfully.")
        except Exception:
            conn.rollback()
            app.logger.exception("PostgreSQL schema initialization failed")
            raise
        finally:
            conn.close()
        return

    conn = get_db()

    try:

        # USERS
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL UNIQUE,
                password TEXT NOT NULL
            )
        """)

        columns = [
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(users)"
            ).fetchall()
        ]

        if "name" not in columns:
            conn.execute("""
                ALTER TABLE users
                ADD COLUMN name TEXT NOT NULL DEFAULT ''
            """)

        if "email" not in columns:
            conn.execute("""
                ALTER TABLE users
                ADD COLUMN email TEXT NOT NULL DEFAULT ''
            """)

        # VEHICLES
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vehicles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_number TEXT NOT NULL,
                owner_name TEXT NOT NULL,
                vehicle_type TEXT NOT NULL,
                slot_number TEXT NOT NULL,
                entry_time TEXT NOT NULL,
                exit_time TEXT,
                parking_fee REAL NOT NULL DEFAULT 0,
                payment_status TEXT NOT NULL DEFAULT 'NOT PAID',
                status TEXT NOT NULL DEFAULT 'Parked'
            )
        """)

        # PARKING SLOTS
        conn.execute("""
            CREATE TABLE IF NOT EXISTS parking_slots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slot_number TEXT NOT NULL UNIQUE,
                vehicle_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Available'
            )
        """)

        # FEEDBACK
        conn.execute("""
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                vehicle_number TEXT NOT NULL,
                rating INTEGER NOT NULL,
                comments TEXT,
                feedback_time TEXT
            )
        """)

        # ADMINS
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password TEXT NOT NULL
            )
        """)

        # SEARCH HISTORY
        conn.execute("""
            CREATE TABLE IF NOT EXISTS search_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                search_vehicle_number TEXT NOT NULL,
                search_time TEXT
            )
        """)

        # PAYMENTS
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_number TEXT NOT NULL,
                amount REAL NOT NULL,
                payment_mode TEXT NOT NULL,
                payment_status TEXT NOT NULL,
                payment_time TEXT
            )
        """)

        # ADD USER_ID TO VEHICLES
        vehicle_columns = [
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(vehicles)"
            ).fetchall()
        ]

        if "user_id" not in vehicle_columns:
            conn.execute("""
                ALTER TABLE vehicles
                ADD COLUMN user_id INTEGER
            """)

        # ADD USER_ID TO PAYMENTS
        payment_columns = [
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(payments)"
            ).fetchall()
        ]

        if "user_id" not in payment_columns:
            conn.execute("""
                ALTER TABLE payments
                ADD COLUMN user_id INTEGER
            """)
        # PAYMENT - VEHICLE MAPPING
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payment_vehicles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_id INTEGER NOT NULL,
                vehicle_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,

                FOREIGN KEY (payment_id)
                    REFERENCES payments(id)
                    ON DELETE CASCADE,

                FOREIGN KEY (vehicle_id)
                    REFERENCES vehicles(id),

                UNIQUE (payment_id, vehicle_id)
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_payment_vehicles_payment_id
            ON payment_vehicles(payment_id)
        """)

        # PASSWORD RESET OTP
        conn.execute("""
            CREATE TABLE IF NOT EXISTS password_reset_otps (
                user_id INTEGER PRIMARY KEY,
                otp_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                attempts INTEGER DEFAULT 0,
                verified_until INTEGER DEFAULT 0
            )
        """)
        # ADMIN NOTIFICATIONS
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                notification_type TEXT NOT NULL,
                message TEXT NOT NULL,
                related_id INTEGER,
                created_at TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0
            )
        """)

        # NOTIFICATION HISTORY INDEX
        conn.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_admin_notifications_created_at
            ON admin_notifications(created_at)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_admin_notifications_is_read
            ON admin_notifications(is_read)
        """)

        conn.commit()

        app.logger.info(
            "Database tables and user_id migration checked successfully."
        )

    except Exception:
        conn.rollback()
        app.logger.exception("Database migration failed")
        raise

    finally:
        conn.close()

# =====================================================
# DEFAULT PARKING SLOT INITIALIZATION
# =====================================================

def initialize_parking_slots():

    slots = {
        "EV": 2,
        "Bike": 4,
        "Car": 4,
        "Auto": 2,
        "Lorry": 2,
        "Scooter": 2
    }

    conn = get_db()

    try:
        existing = conn.execute(
            "SELECT COUNT(*) FROM parking_slots"
        ).fetchone()[0]

        if existing == 0:

            for vehicle, total in slots.items():

                for i in range(1, total + 1):

                    slot_number = f"{vehicle.upper()}-{i:02d}"

                    conn.execute("""
                        INSERT OR IGNORE INTO parking_slots
                        (slot_number, vehicle_type, status)
                        VALUES (?, ?, 'Available')
                    """, (slot_number, vehicle))

            conn.commit()

        app.logger.info(
            "Parking slot initialization checked. Total slots: %s",
            conn.execute(
                "SELECT COUNT(*) FROM parking_slots"
            ).fetchone()[0]
        )

    except Exception:
        conn.rollback()
        app.logger.exception("Parking slot initialization failed")
        raise

    finally:
        conn.close()


# =====================================================
# DEFAULT ADMIN INITIALIZATION
# =====================================================

def initialize_admin():

    username = os.environ.get("ADMIN_USERNAME", "").strip()
    password = os.environ.get("ADMIN_PASSWORD", "")

    if not username or not password:
        app.logger.warning(
            "Admin initialization skipped: credentials not configured."
        )
        return

    conn = get_db()

    try:

        existing = conn.execute("""
            SELECT id FROM admins
            WHERE username = ?
        """, (username,)).fetchone()

        if not existing:

            hashed_password = generate_password_hash(password)

            conn.execute("""
                INSERT INTO admins (username, password)
                VALUES (?, ?)
            """, (username, hashed_password))

            conn.commit()

            app.logger.info("Initial admin account created.")

        else:
            app.logger.info("Initial admin account already exists.")

    except Exception:
        conn.rollback()
        app.logger.exception("Admin initialization failed")
        raise

    finally:
        conn.close()

# =====================================================
# DATABASE STRUCTURE CHECK
# =====================================================

def check_database():

    conn = get_db()

    if DATABASE_URL:
        try:
            print("\nDATABASE MODE: PostgreSQL (Neon)")
            user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            print("\nUSER COUNT:", user_count)
            tables = conn.execute("""
                SELECT table_name AS name
                FROM information_schema.tables
                WHERE table_schema = current_schema()
                  AND table_type = 'BASE TABLE'
                ORDER BY table_name
            """).fetchall()
            for table in tables:
                table_name = table["name"]
                print("\nTABLE:", table_name)
                columns = conn.execute("""
                    SELECT column_name AS name, data_type AS type
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = ?
                    ORDER BY ordinal_position
                """, (table_name,)).fetchall()
                for column in columns:
                    print(column["name"], column["type"])
            print("\nDATABASE CHECK COMPLETED")
        finally:
            conn.close()
        return

    try:

        print("\nDATABASE LOCATION:")
        print(DB_FILE)

        # Check total registered users
        user_count = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        print("\nUSER COUNT:", user_count)

        # List all database tables
        tables = conn.execute("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
            ORDER BY name
        """).fetchall()

        for table in tables:

            table_name = table["name"]

            print("\nTABLE:", table_name)

            columns = conn.execute(
                f'PRAGMA table_info("{table_name}")'
            ).fetchall()

            for column in columns:

                print(
                    column["name"],
                    column["type"]
                )

        print("\nDATABASE CHECK COMPLETED")

    finally:

        conn.close()


# =====================================================
# HOME
# =====================================================

@app.route("/")
def home():

    return render_template("index.html")


# =====================================================
# REGISTER
# =====================================================

@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        name = request.form.get(
            "name", ""
        ).strip()

        username = request.form.get(
            "username", ""
        ).strip()

        email = request.form.get(
            "email", ""
        ).strip().lower()

        password = request.form.get(
            "password", ""
        )

        confirm_password = request.form.get(
            "confirm_password", ""
        )

        if not name or not username or not email or not password:
            flash("Please enter all fields.")
            return redirect(url_for("register"))

        if len(password) < 8:
            flash(
                "Password must contain at least 8 characters."
            )
            return redirect(url_for("register"))

        if password != confirm_password:
            flash("Passwords do not match.")
            return redirect(url_for("register"))

        hashed_password = generate_password_hash(password)

        conn = get_db()

        try:

            conn.execute("""
                INSERT INTO users (
                    name, username, email, password
                )
                VALUES (?, ?, ?, ?)
            """, (
                name,
                username,
                email,
                hashed_password
            ))

            conn.commit()

            flash(
                "Registration successful! Please login."
            )

            return redirect(url_for("login"))

        except DB_INTEGRITY_ERRORS:

            conn.rollback()
            flash("Username already exists.")

        except Exception as e:

            conn.rollback()
            app.logger.exception("Registration failed")
            flash(f"Registration error: {e}")

        finally:
            conn.close()

    return render_template("register.html")




@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():

    if request.method == "POST":

        username = request.form.get(
            "username", ""
        ).strip()

        email = request.form.get(
            "email", ""
        ).strip().lower()

        if not username or not email:
            flash("Please enter your username and registered email.")
            return redirect(url_for("forgot_password"))

        session.pop("reset_user_id", None)

        conn = get_db()

        try:

            # Step 1: Find user using the same username
            # lookup style used by the login route.
            user = conn.execute("""
                SELECT id, username, email
                FROM users
                WHERE username = ?
                LIMIT 1
            """, (username,)).fetchone()

            # Step 2: Check registered email separately.
            if not user:

                app.logger.warning(
                    "FORGOT PASSWORD: Username not found."
                )

                flash(
                    "Username or email does not match our records."
                )

                return redirect(url_for("forgot_password"))

            stored_email = (
                user["email"] or ""
            ).strip().lower()

            if stored_email != email:

                app.logger.warning(
                    "FORGOT PASSWORD: Username found, "
                    "registered email did not match."
                )

                flash(
                    "Username or email does not match our records."
                )

                return redirect(url_for("forgot_password"))

            app.logger.info(
                "FORGOT PASSWORD: Username and email matched."
            )

            # Step 3: Generate OTP
            otp = str(
                secrets.randbelow(900000) + 100000
            )

            otp_hash = hmac.new(
                app.secret_key.encode(),
                otp.encode(),
                hashlib.sha256
            ).hexdigest()

            try:

                send_reset_otp_email(
                    user["email"],
                    otp
                )

                conn.execute("""
                    INSERT OR REPLACE INTO password_reset_otps (
                        user_id,
                        otp_hash,
                        expires_at,
                        attempts,
                        verified_until
                    )
                    VALUES (?, ?, ?, 0, 0)
                """, (
                    user["id"],
                    otp_hash,
                    int(time.time()) + 300
                ))

                conn.commit()

                session["reset_user_id"] = user["id"]

                flash(
                    "OTP sent. Please check your registered email."
                )

                return redirect(url_for("verify_otp"))

            except Exception:

                conn.rollback()

                app.logger.exception(
                    "OTP email sending failed"
                )

                flash(
                    "Unable to send OTP. "
                    "Please check the email configuration."
                )

        finally:
            conn.close()

    return render_template("forgot_password.html")


# =====================================================
# VERIFY OTP
# =====================================================

@app.route("/verify-otp", methods=["GET", "POST"])
def verify_otp():

    user_id = session.get("reset_user_id")

    if not user_id:
        return redirect(url_for("forgot_password"))

    if request.method == "POST":

        otp = request.form.get(
            "otp", ""
        ).strip()

        if not (otp.isdigit() and len(otp) == 6):
            flash("Enter the 6-digit OTP.")
            return redirect(url_for("verify_otp"))

        conn = get_db()

        try:

            record = conn.execute("""
                SELECT *
                FROM password_reset_otps
                WHERE user_id = ?
            """, (user_id,)).fetchone()

            if not record:

                flash(
                    "OTP request not found. Please try again."
                )

                return redirect(url_for("forgot_password"))

            if int(time.time()) > record["expires_at"]:

                conn.execute("""
                    DELETE FROM password_reset_otps
                    WHERE user_id = ?
                """, (user_id,))

                conn.commit()

                session.pop("reset_user_id", None)

                flash(
                    "OTP expired. Please request a new OTP."
                )

                return redirect(url_for("forgot_password"))

            if record["attempts"] >= 5:

                flash(
                    "Maximum OTP attempts reached. "
                    "Request a new OTP."
                )

                return redirect(url_for("forgot_password"))

            entered_hash = hmac.new(
                app.secret_key.encode(),
                otp.encode(),
                hashlib.sha256
            ).hexdigest()

            if hmac.compare_digest(
                entered_hash,
                record["otp_hash"]
            ):

                conn.execute("""
                    UPDATE password_reset_otps
                    SET verified_until = ?
                    WHERE user_id = ?
                """, (
                    int(time.time()) + 600,
                    user_id
                ))

                conn.commit()

                flash("OTP verified successfully!")

                return redirect(url_for("reset_password"))

            else:

                conn.execute("""
                    UPDATE password_reset_otps
                    SET attempts = attempts + 1
                    WHERE user_id = ?
                """, (user_id,))

                conn.commit()

                flash("Invalid OTP. Please try again.")

        finally:
            conn.close()

    return render_template("verify_otp.html")


# =====================================================
# RESET PASSWORD
# =====================================================

@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():

    user_id = session.get("reset_user_id")
    app.logger.info("PASSWORD RESET: user_id=%s", user_id)

    if not user_id:
        return redirect(url_for("forgot_password"))

    conn = get_db()

    try:

        record = conn.execute("""
            SELECT verified_until
            FROM password_reset_otps
            WHERE user_id = ?
        """, (user_id,)).fetchone()

        if (
            not record
            or record["verified_until"] < int(time.time())
        ):
            session.pop("reset_user_id", None)

            flash("Please verify your OTP again.")

            return redirect(url_for("forgot_password"))

        if request.method == "POST":

            new_password = request.form.get(
                "new_password", ""
            )

            confirm_password = request.form.get(
                "confirm_password", ""
            )

            if len(new_password) < 8:

                flash(
                    "Password must contain at least 8 characters."
                )

            elif new_password != confirm_password:

                flash("Passwords do not match.")

            else:

                hashed_password = generate_password_hash(
                    new_password
                )

                conn.execute("""
                    UPDATE users
                    SET password = ?
                    WHERE id = ?
                """, (hashed_password, user_id))

                if conn.execute(
                    "SELECT changes()"
                ).fetchone()[0] != 1:

                    conn.rollback()

                    flash(
                        "Password could not be updated. "
                        "Please try again."
                    )

                    return redirect(
                        url_for("forgot_password")
                    )

                conn.execute("""
                    DELETE FROM password_reset_otps
                    WHERE user_id = ?
                """, (user_id,))

                conn.commit()

                session.pop("reset_user_id", None)

                flash(
                    "Password changed successfully. Please login."
                )

                return redirect(url_for("login"))

    finally:
        conn.close()

    return render_template("reset_password.html")


# =====================================================
# USER LOGIN
# =====================================================

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        username = request.form.get(
            "username", ""
        ).strip()

        password = request.form.get(
            "password", ""
        )

        conn = get_db()

        try:

            user = conn.execute("""
                SELECT *
                FROM users
                WHERE username = ?
            """, (username,)).fetchone()

        finally:
            conn.close()

        if user and check_password_hash(
            user["password"], password
        ):

            session.clear()

            session["user_id"] = user["id"]
            session["username"] = user["username"]

            conn = get_db()

            try:

                cursor = conn.execute("""
                    INSERT INTO login_history (
                        user_id,
                        username,
                        email
                    )
                    VALUES (?, ?, ?)
                """, (
                    user["id"],
                    user["username"],
                    user["email"]
                ))

                conn.commit()

                session["login_history_id"] = cursor.lastrowid

            finally:
                conn.close()

            flash("Login successful!")

            return redirect(url_for("dashboard"))

        flash("Invalid username or password.")

    return render_template("login.html")


# =====================================================
# USER DASHBOARD
# =====================================================

@app.route("/dashboard")
def dashboard():

    if "user_id" not in session:
        return redirect(url_for("login"))

    return render_template(
        "dashboard.html",
        username=session.get("username")
    )


# =====================================================
# USER REPORTS
# =====================================================

@app.route("/user-reports")
def user_reports():

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]

    conn = get_db()

    try:

        # Get only the logged-in user's vehicle records
        reports = conn.execute("""
            SELECT
                vehicles.vehicle_number,
                users.username,
                vehicles.entry_time,
                vehicles.exit_time,
                vehicles.parking_fee,
                vehicles.payment_status
            FROM vehicles
            LEFT JOIN users
                ON vehicles.user_id = users.id
            WHERE vehicles.user_id = ?
            ORDER BY vehicles.id DESC
        """, (user_id,)).fetchall()

        # Summary details
        total_vehicles = conn.execute("""
            SELECT COUNT(*)
            FROM vehicles
            WHERE user_id = ?
        """, (user_id,)).fetchone()[0]

        total_parking_cost = conn.execute("""
            SELECT COALESCE(SUM(parking_fee), 0)
            FROM vehicles
            WHERE user_id = ?
        """, (user_id,)).fetchone()[0]

        total_paid_amount = conn.execute("""
            SELECT COALESCE(SUM(parking_fee), 0)
            FROM vehicles
            WHERE user_id = ?
            AND payment_status = 'PAID'
        """, (user_id,)).fetchone()[0]

        pending_amount = conn.execute("""
            SELECT COALESCE(SUM(parking_fee), 0)
            FROM vehicles
            WHERE user_id = ?
            AND status = 'Exited'
            AND payment_status = 'NOT PAID'
        """, (user_id,)).fetchone()[0]

        return render_template(
            "user_reports.html",
            reports=reports,
            total_vehicles=total_vehicles,
            total_parking_cost=total_parking_cost,
            total_paid_amount=total_paid_amount,
            pending_amount=pending_amount
        )

    finally:
        conn.close()

# =====================================================
# VEHICLE ENTRY
# =====================================================

@app.route("/vehicle-entry", methods=["GET", "POST"])
def vehicle_entry():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":

        vehicle_number = request.form.get(
            "vehicle_number", ""
        ).strip().upper()

        owner_name = request.form.get(
            "owner_name", ""
        ).strip()

        vehicle_type = request.form.get(
            "vehicle_type", ""
        ).strip()

        if not vehicle_number or not owner_name or not vehicle_type:
            flash("Please fill all vehicle details.")
            return redirect(url_for("vehicle_entry"))

        normalized_number = vehicle_number.replace(" ", "")
        user_id = session["user_id"]

        conn = get_db()

        try:
            conn.execute("BEGIN IMMEDIATE")

            # Check previously registered vehicle type
            registered = conn.execute("""
                SELECT vehicle_type
                FROM vehicles
                WHERE UPPER(REPLACE(vehicle_number, ' ', '')) = ?
                ORDER BY id DESC
                LIMIT 1
            """, (normalized_number,)).fetchone()

            if registered and registered["vehicle_type"].strip().lower() != vehicle_type.lower():
                conn.rollback()
                flash(
                    f"This registration number is already registered as a {registered['vehicle_type']}. "
                    "Vehicle type cannot be changed."
                )
                return redirect(url_for("vehicle_entry"))

            # Check duplicate parked vehicle
            existing = conn.execute("""
                SELECT id
                FROM vehicles
                WHERE UPPER(REPLACE(vehicle_number, ' ', '')) = ?
                AND status = 'Parked'
                LIMIT 1
            """, (normalized_number,)).fetchone()

            if existing:
                conn.rollback()
                flash("This vehicle is already parked.")
                return redirect(url_for("vehicle_entry"))

            # Find available slot
            slot = conn.execute("""
                SELECT slot_number
                FROM parking_slots
                WHERE vehicle_type = ?
                AND status = 'Available'
                ORDER BY slot_number
                LIMIT 1
            """, (vehicle_type,)).fetchone()

            if not slot:
                conn.rollback()
                flash(
                    "No available parking slot for this vehicle type."
                )
                return redirect(url_for("vehicle_entry"))

            slot_number = slot["slot_number"]

            entry_time = datetime.now().strftime(
                "%d-%m-%Y %I:%M:%S %p"
            )

            # Save vehicle with customer user_id
            conn.execute("""
                INSERT INTO vehicles (
                    vehicle_number,
                    owner_name,
                    vehicle_type,
                    slot_number,
                    entry_time,
                    exit_time,
                    parking_fee,
                    payment_status,
                    status,
                    user_id
                )
                VALUES (
                    ?, ?, ?, ?, ?, NULL, 0,
                    'NOT PAID', 'Parked', ?
                )
            """, (
                vehicle_number,
                owner_name,
                vehicle_type,
                slot_number,
                entry_time,
                user_id
            ))

            # Occupy parking slot
            conn.execute("""
                UPDATE parking_slots
                SET status = 'Occupied'
                WHERE slot_number = ?
            """, (slot_number,))
            # ADMIN VEHICLE ENTRY NOTIFICATION
            conn.execute("""
                INSERT INTO admin_notifications (
                    notification_type,
                    message,
                    related_id,
                    created_at
                )
                VALUES (?, ?, ?, ?)
            """, (
                "VEHICLE ENTRY",
                f"New vehicle parked: {vehicle_number} | "
                f"Owner: {owner_name} | "
                f"Type: {vehicle_type} | "
                f"Slot: {slot_number}",
                None,
                datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")
            ))

            conn.commit()

            flash(
                f"Vehicle parked successfully! Slot: {slot_number}"
            )

            return redirect(url_for("dashboard"))

        except Exception as e:
            conn.rollback()
            app.logger.exception("Vehicle Entry Failed")
            flash(f"Vehicle entry error: {e}")

        finally:
            conn.close()

    return render_template("vehicle_entry.html")

@app.route("/vehicle-exit", methods=["GET", "POST"])
def vehicle_exit():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":

        vehicle_number = request.form.get(
            "vehicle_number", ""
        ).strip().upper()

        if not vehicle_number:
            flash("Please enter vehicle number.")
            return redirect(url_for("vehicle_exit"))

        normalized_number = vehicle_number.replace(" ", "")
        user_id = session["user_id"]

        conn = get_db()

        try:

            # Create charges table if it does not exist
            conn.execute("""
                CREATE TABLE IF NOT EXISTS parking_charges (
                    vehicle_type TEXT PRIMARY KEY,
                    hourly_rate REAL NOT NULL
                    CHECK(hourly_rate >= 0)
                )
            """)

            # Initial hourly charges
            initial_charges = [
                ("Car", 20),
                ("Bike", 10),
                ("EV", 30),
                ("Scooter", 10),
                ("Lorry", 40),
                ("Auto", 25)
            ]

            conn.executemany("""
                INSERT OR IGNORE INTO parking_charges
                (vehicle_type, hourly_rate)
                VALUES (?, ?)
            """, initial_charges)

            conn.commit()
            conn.execute("BEGIN IMMEDIATE")

            # Find this customer's parked vehicle only
            vehicle = conn.execute("""
                SELECT id, entry_time, slot_number, vehicle_type
                FROM vehicles
                WHERE UPPER(REPLACE(vehicle_number, ' ', '')) = ?
                AND user_id = ?
                AND status = 'Parked'
                ORDER BY id DESC
                LIMIT 1
            """, (normalized_number, user_id)).fetchone()

            if vehicle is None:
                conn.rollback()
                flash(
                    "Vehicle not found in your account "
                    "or already exited."
                )
                return redirect(url_for("vehicle_exit"))

            record_id = vehicle["id"]
            entry_time_value = vehicle["entry_time"]
            slot_number = vehicle["slot_number"]
            vehicle_type = vehicle["vehicle_type"]

            # Get hourly rate
            charge_result = conn.execute("""
                SELECT hourly_rate
                FROM parking_charges
                WHERE vehicle_type = ?
            """, (vehicle_type,)).fetchone()

            if charge_result is None:
                raise ValueError(
                    f"Charge not configured for {vehicle_type}"
                )

            hourly_rate = float(charge_result["hourly_rate"])

            # Convert entry time
            possible_formats = [
                "%d-%m-%Y %I:%M:%S %p",
                "%Y-%m-%d %H:%M:%S",
                "%d-%m-%Y %H:%M:%S"
            ]

            entry_time = None

            for time_format in possible_formats:
                try:
                    entry_time = datetime.strptime(
                        entry_time_value,
                        time_format
                    )
                    break
                except (ValueError, TypeError):
                    continue

            if entry_time is None:
                raise ValueError(
                    f"Invalid entry time: {entry_time_value}"
                )

            # Calculate actual parking duration
            exit_datetime = datetime.now()

            exit_time = exit_datetime.strftime(
                "%d-%m-%Y %I:%M:%S %p"
            )

            duration_seconds = max(
                0,
                (exit_datetime - entry_time).total_seconds()
            )

            duration_minutes = duration_seconds / 60

            # Duration-based parking fee
            parking_fee = round(
                (duration_seconds / 3600) * hourly_rate,
                2
            )

            # Previous unpaid amount for this customer only
            previous_result = conn.execute("""
                SELECT COALESCE(SUM(parking_fee), 0)
                FROM vehicles
                WHERE UPPER(REPLACE(vehicle_number, ' ', '')) = ?
                AND user_id = ?
                AND status = 'Exited'
                AND payment_status = 'NOT PAID'
            """, (normalized_number, user_id)).fetchone()

            previous_unpaid = float(previous_result[0] or 0)

            total_pending = round(
                previous_unpaid + parking_fee,
                2
            )

            # Update this vehicle's exit details
            conn.execute("""
                UPDATE vehicles
                SET exit_time = ?,
                    parking_fee = ?,
                    payment_status = 'NOT PAID',
                    status = 'Exited'
                WHERE id = ?
                AND user_id = ?
            """, (
                exit_time,
                parking_fee,
                record_id,
                user_id
            ))

            # Make slot available
            if slot_number:
                conn.execute("""
                    UPDATE parking_slots
                    SET status = 'Available'
                    WHERE slot_number = ?
                """, (slot_number,))

            conn.commit()

            flash(
                f"Vehicle exited successfully! "
                f"Parking Fee: Rs.{parking_fee:.2f} | "
                f"Total Pending: Rs.{total_pending:.2f}"
            )

            return redirect(url_for("dashboard"))

        except Exception as e:
            conn.rollback()
            app.logger.exception("Vehicle Exit Failed")
            flash(f"Vehicle Exit Error: {e}")

        finally:
            conn.close()

    return render_template("vehicle_exit.html")
# =====================================================
# CUSTOMER VEHICLE SEARCH
# =====================================================

@app.route("/search-vehicle", methods=["GET", "POST"])
def search_vehicle():

    if "user_id" not in session:
        return redirect(url_for("login"))

    result = None
    searched_number = ""

    if request.method == "POST":

        searched_number = request.form.get(
            "vehicle_number", ""
        ).strip().upper()

        normalized_number = searched_number.replace(" ", "")

        if not searched_number:

            flash("Please enter vehicle number.")

        else:

            conn = get_db()

            try:

                search_time = datetime.now().strftime(
                    "%d-%m-%Y %I:%M:%S %p"
                )

                conn.execute("""
                    INSERT INTO search_history (
                        customer_name,
                        search_vehicle_number,
                        search_time
                    )
                    VALUES (?, ?, ?)
                """, (
                    session.get("username"),
                    searched_number,
                    search_time
                ))

                result = conn.execute("""
                    SELECT
                        vehicle_number,
                        owner_name,
                        vehicle_type,
                        slot_number,
                        entry_time,
                        exit_time,
                        parking_fee,
                        payment_status,
                        status
                    FROM vehicles
                    WHERE UPPER(REPLACE(vehicle_number, ' ', '')) = ?
                    ORDER BY rowid DESC
                    LIMIT 1
                """, (normalized_number,)).fetchone()

                conn.commit()

            except Exception as e:

                conn.rollback()

                app.logger.exception("Vehicle Search Failed")

                flash(f"Search error: {e}")

            finally:
                conn.close()

    return render_template(
        "search_vehicle.html",
        result=result,
        searched_number=searched_number
    )


# =====================================================
# CUSTOMER FEEDBACK
# =====================================================

@app.route("/feedback", methods=["GET", "POST"])
def feedback():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":

        customer_name = request.form.get(
            "customer_name", ""
        ).strip()

        vehicle_number = request.form.get(
            "vehicle_number", ""
        ).strip().upper()

        rating = request.form.get("rating", "")

        comments = request.form.get(
            "comments", ""
        ).strip()

        if not customer_name or not vehicle_number:

            flash(
                "Please enter customer name and vehicle number."
            )

            return redirect(url_for("feedback"))

        try:
            rating = int(rating)
        except (ValueError, TypeError):
            rating = 0

        if rating < 1 or rating > 5:

            flash(
                "Please select a rating from 1 to 5 stars."
            )

            return redirect(url_for("feedback"))

        feedback_time = datetime.now().strftime(
            "%d-%m-%Y %H:%M:%S"
        )

        conn = get_db()

        try:

            conn.execute("""
                INSERT INTO feedback (
                    customer_name,
                    vehicle_number,
                    rating,
                    comments,
                    feedback_time
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                customer_name,
                vehicle_number,
                rating,
                comments,
                feedback_time
            ))
            # ADMIN FEEDBACK NOTIFICATION
            feedback_cursor = conn.execute("""
                SELECT last_insert_rowid()
            """)
            feedback_id = feedback_cursor.fetchone()[0]

            conn.execute("""
                INSERT INTO admin_notifications (
                    notification_type,
                    message,
                    related_id,
                    created_at
                )
                VALUES (?, ?, ?, ?)
            """, (
                "NEW FEEDBACK",
                f"New feedback received | "
                f"Customer: {customer_name} | "
                f"Vehicle: {vehicle_number} | "
                f"Rating: {rating}/5 | "
                f"Comments: {comments if comments else 'No comments'}",
                feedback_id,
                datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")
            ))
            conn.commit()

            flash(
                "Feedback submitted successfully! Thank you."
            )

            return redirect(url_for("dashboard"))

        except Exception as e:

            conn.rollback()

            app.logger.exception("Feedback Submission Failed")

            flash(f"Feedback error: {e}")

        finally:
            conn.close()

    return render_template("feedback.html")
# =====================================================
# CUSTOMER PAYMENT
# =====================================================

@app.route("/payment", methods=["GET", "POST"])
def payment():

    print("========= PAYMENT ROUTE STARTED =========", flush=True)

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]

    vehicle_number = ""
    amount = 0.0
    qr_image = None
    message = ""
    conn = None

    try:

        if request.method == "POST":

            vehicle_number = request.form.get(
                "vehicle_number", ""
            ).strip().upper()

            action = request.form.get("action", "")

            if not vehicle_number:

                message = "Please enter vehicle number."

            else:

                conn = get_db()

                if action == "search":

                    # Search only this customer's unpaid vehicles
                    result = conn.execute("""
                        SELECT COALESCE(SUM(parking_fee), 0) AS total
                        FROM vehicles
                        WHERE UPPER(REPLACE(vehicle_number, ' ', '')) =
                              UPPER(REPLACE(?, ' ', ''))
                          AND user_id = ?
                          AND status = 'Exited'
                          AND payment_status = 'NOT PAID'
                    """, (
                        vehicle_number,
                        user_id
                    )).fetchone()

                    amount = float(result["total"] or 0)

                    if amount <= 0:

                        message = (
                            "No pending payment found for this vehicle "
                            "in your account."
                        )

                    else:

                        upi_id = "navinaids2529@oksbi"

                        upi_uri = (
                            "upi://pay?pa=" + quote(upi_id)
                            + "&pn=" + quote("Smart Parking")
                            + "&am=" + quote(f"{amount:.2f}")
                            + "&cu=INR"
                        )

                        qr = qrcode.make(upi_uri)

                        buffer = io.BytesIO()

                        qr.save(buffer, format="PNG")

                        qr_image = base64.b64encode(
                            buffer.getvalue()
                        ).decode("utf-8")

                        message = (
                            "Vehicle found. Please proceed with payment."
                        )

                elif action == "submit":

                    payment_mode = request.form.get(
                        "payment_mode", ""
                    ).strip()

                    allowed_modes = [
                        "Cash",
                        "Credit Card",
                        "Debit Card",
                        "UPI QR"
                    ]

                    if payment_mode not in allowed_modes:

                        message = (
                            "Please select a valid payment mode."
                        )

                    else:

                        conn.execute("BEGIN IMMEDIATE")

                        # Check existing pending payment
                        # for this customer only
                        existing_payment = conn.execute("""
                            SELECT id
                            FROM payments
                            WHERE UPPER(REPLACE(vehicle_number, ' ', '')) =
                                  UPPER(REPLACE(?, ' ', ''))
                              AND user_id = ?
                              AND payment_status = 'PENDING VERIFICATION'
                            LIMIT 1
                        """, (
                            vehicle_number,
                            user_id
                        )).fetchone()

                        if existing_payment:

                            conn.rollback()

                            message = (
                                "Payment is already waiting "
                                "for admin verification."
                            )

                        else:

                           # Get exact unpaid vehicle records
                            vehicle_rows = conn.execute("""
                                SELECT id, parking_fee
                                FROM vehicles
                                WHERE UPPER(REPLACE(vehicle_number, ' ', '')) =
                                      UPPER(REPLACE(?, ' ', ''))
                                  AND user_id = ?
                                  AND status = 'Exited'
                                  AND payment_status = 'NOT PAID'
                                ORDER BY id
                            """, (
                                vehicle_number,
                                user_id
                            )).fetchall()

                            amount = round(
                                sum(
                                    float(row["parking_fee"] or 0)
                                    for row in vehicle_rows
                                ),
                                2
                            )

                            if not vehicle_rows or amount <= 0:

                                conn.rollback()

                                message = (
                                    "No pending payment found."
                                )

                            else:

                                # Create payment record
                                payment_cursor = conn.execute("""
                                    INSERT INTO payments (
                                        vehicle_number,
                                        amount,
                                        payment_mode,
                                        payment_status,
                                        payment_time,
                                        user_id
                                    )
                                    VALUES (?, ?, ?, ?, ?, ?)
                                """, (
                                    vehicle_number,
                                    amount,
                                    payment_mode,
                                    "PENDING VERIFICATION",
                                    datetime.now().strftime(
                                        "%Y-%m-%d %H:%M:%S"
                                    ),
                                    user_id
                                ))

                                # Get newly created payment ID
                                payment_id = payment_cursor.lastrowid

                                # Link exact vehicle records
                                conn.executemany("""
                                    INSERT INTO payment_vehicles (
                                        payment_id,
                                        vehicle_id,
                                        user_id
                                    )
                                    VALUES (?, ?, ?)
                                """, [
                                    (
                                        payment_id,
                                        row["id"],
                                        user_id
                                    )
                                    for row in vehicle_rows
                                ])
                                # ADMIN PAYMENT NOTIFICATION
                                customer = conn.execute("""
                                    SELECT name
                                    FROM users
                                    WHERE id = ?
                                """, (user_id,)).fetchone()

                                customer_name = (
                                    customer["name"]
                                    if customer else "Unknown Customer"
                                )

                                conn.execute("""
                                    INSERT INTO admin_notifications (
                                        notification_type,
                                        message,
                                        related_id,
                                        created_at
                                    )
                                    VALUES (?, ?, ?, ?)
                                """, (
                                    "PAYMENT VERIFICATION",
                                    f"New payment received | "
                                    f"Customer: {customer_name} | "
                                    f"Vehicle: {vehicle_number} | "
                                    f"Amount: Rs. {amount:.2f} | "
                                    f"Mode: {payment_mode} | "
                                    f"Status: PENDING VERIFICATION",
                                    payment_id,
                                    datetime.now().strftime(
                                        "%d-%m-%Y %I:%M:%S %p"
                                    )
                                ))

                                conn.commit()

                                message = (
                                    "Payment submitted successfully. "
                                    "Awaiting admin verification."
                                )

                                amount = 0.0
                                qr_image = None
                                message = (
                                    "Payment submitted successfully. "
                                    "Awaiting admin verification."
                                )

                else:

                    message = "Invalid payment action."

    except Exception:

        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass

        app.logger.exception("CUSTOMER PAYMENT ERROR")

        error_path = os.path.join(
            BASE_DIR,
            "payment_error.log"
        )

        try:

            with open(
                error_path,
                "a",
                encoding="utf-8"
            ) as file:

                file.write(
                    "\n\n========== CUSTOMER PAYMENT ERROR ==========\n"
                )

                file.write(traceback.format_exc())

        except Exception:

            app.logger.exception(
                "PAYMENT ERROR LOG FILE CREATION FAILED"
            )

        amount = 0.0
        qr_image = None

        message = (
            "Payment could not be completed. "
            "Please check payment_error.log."
        )

    finally:

        if conn is not None:

            try:
                conn.close()

            except Exception:

                app.logger.exception(
                    "CUSTOMER PAYMENT DATABASE CLOSE ERROR"
                )

    try:

        return render_template(
            "payment.html",
            vehicle_number=vehicle_number,
            amount=amount,
            qr_image=qr_image,
            message=message
        )

    except Exception:

        app.logger.exception(
            "CUSTOMER PAYMENT TEMPLATE ERROR"
        )

        error_path = os.path.join(
            BASE_DIR,
            "payment_error.log"
        )

        try:

            with open(
                error_path,
                "a",
                encoding="utf-8"
            ) as file:

                file.write(
                    "\n\n========== PAYMENT TEMPLATE ERROR ==========\n"
                )

                file.write(traceback.format_exc())

        except Exception:

            app.logger.exception(
                "PAYMENT TEMPLATE ERROR LOG FAILED"
            )

        return "Payment page error. Check payment_error.log", 500
# =====================================================
# ADMIN LOGIN
# =====================================================

@app.route("/admin-login", methods=["GET", "POST"])
def admin_login():

    if request.method == "POST":

        username = request.form.get(
            "username", ""
        ).strip()

        password = request.form.get(
            "password", ""
        )

        conn = get_db()

        try:

            admin = conn.execute("""
                SELECT *
                FROM admins
                WHERE username = ?
            """, (username,)).fetchone()

        finally:
            conn.close()

        if admin and check_password_hash(
            admin["password"],
            password
        ):

            session.clear()

            session["admin_id"] = admin["id"]
            session["admin_username"] = admin["username"]

            flash("Admin login successful!")

            return redirect(url_for("admin_dashboard"))

        flash("Invalid admin username or password.")

    return render_template("admin_login.html")


@app.route("/admin-dashboard")
def admin_dashboard():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:
        unread_count = conn.execute("""
            SELECT COUNT(*) AS total
            FROM admin_notifications
            WHERE is_read = 0
        """).fetchone()["total"]

        return render_template(
            "admin_dashboard.html",
            username=session.get("admin_username"),
            unread_count=unread_count
        )

    finally:
        conn.close()
# =====================================================
# ADMIN NOTIFICATION CENTER
# =====================================================

@app.route("/admin-notifications")
def admin_notifications():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:
        notifications = conn.execute("""
            SELECT *
            FROM admin_notifications
            ORDER BY id DESC
        """).fetchall()

        unread_count = conn.execute("""
            SELECT COUNT(*) AS total
            FROM admin_notifications
            WHERE is_read = 0
        """).fetchone()["total"]

        return render_template(
            "admin_notifications.html",
            notifications=notifications,
            unread_count=unread_count
        )

    finally:
        conn.close()


# =====================================================
# MARK NOTIFICATION AS READ
# =====================================================

@app.route(
    "/admin-notifications/read/<int:notification_id>",
    methods=["POST"]
)
def mark_notification_read(notification_id):

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))


    conn = get_db()

    try:
        conn.execute("""
            UPDATE admin_notifications
            SET is_read = 1
            WHERE id = ?
        """, (notification_id,))

        conn.commit()

        flash("Notification marked as read.")

    except Exception:
        conn.rollback()
        app.logger.exception("Mark Notification Read Failed")
        flash("Unable to update notification.")

    finally:
        conn.close()

    return redirect(url_for("admin_notifications"))
# =====================================================
# OPEN ADMIN NOTIFICATION
# =====================================================

@app.route("/admin-notifications/open/<int:notification_id>")
def open_admin_notification(notification_id):

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:
        notification = conn.execute("""
            SELECT notification_type
            FROM admin_notifications
            WHERE id = ?
        """, (notification_id,)).fetchone()

        if notification is None:
            flash("Notification not found.")
            return redirect(url_for("admin_notifications"))

        # Mark notification as read
        conn.execute("""
            UPDATE admin_notifications
            SET is_read = 1
            WHERE id = ?
        """, (notification_id,))

        conn.commit()

        # Redirect according to notification type
        target_pages = {
    "VEHICLE ENTRY": "admin_parking_map",
    "PAYMENT VERIFICATION": "admin_payment_verification",
    "NEW FEEDBACK": "admin_feedback"
}
        target = target_pages.get(
            notification["notification_type"],
            "admin_notifications"
        )

        return redirect(url_for(target))

    except Exception:
        conn.rollback()
        app.logger.exception("Open Notification Failed")
        flash("Unable to open notification.")
        return redirect(url_for("admin_notifications"))

    finally:
        conn.close()
# =====================================================
# ADMIN VIEW CUSTOMER FEEDBACK
# =====================================================

@app.route("/admin-feedback")
def admin_feedback():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        feedbacks = conn.execute("""
            SELECT
                customer_name,
                vehicle_number,
                rating,
                comments,
                feedback_time
            FROM feedback
            ORDER BY id DESC
        """).fetchall()

    finally:
        conn.close()

    return render_template(
        "feedback_list.html",
        feedbacks=feedbacks
    )


# =====================================================
# ADMIN SEARCH HISTORY
# =====================================================

@app.route("/admin-search-history")
def admin_search_history():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        history = conn.execute("""
            SELECT *
            FROM search_history
            ORDER BY id DESC
        """).fetchall()

    finally:
        conn.close()

    return render_template(
        "search_history.html",
        history=history
    )


# =====================================================
# ADMIN LOGIN HISTORY
# =====================================================

@app.route("/admin-login-history")
def admin_login_history():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        history = conn.execute("""
            SELECT
                id,
                username,
                email,
                login_time,
                logout_time
            FROM login_history
            ORDER BY id DESC
        """).fetchall()

    finally:
        conn.close()

    return render_template(
        "login_history.html",
        history=history
    )

# =====================================================
# ADMIN PAYMENT VERIFICATION
# =====================================================

@app.route(
    "/admin-payment-verification",
    methods=["GET", "POST"]
)
def admin_payment_verification():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()
    message = ""

    try:

        if request.method == "POST":

            payment_id = request.form.get(
                "payment_id", ""
            ).strip()

            try:
                payment_id = int(payment_id)
            except (ValueError, TypeError):
                payment_id = None

            if payment_id is None:

                message = "Invalid payment record."

            else:

                conn.execute("BEGIN IMMEDIATE")

                payment = conn.execute("""
                    SELECT *
                    FROM payments
                    WHERE id = ?
                    AND payment_status = 'PENDING VERIFICATION'
                """, (payment_id,)).fetchone()

                if payment is None:

                    conn.rollback()

                    message = (
                        "Payment record not found or already verified."
                    )

                else:

                    vehicle_number = payment["vehicle_number"]
                    user_id = payment["user_id"]

                    if user_id is None:

                        conn.rollback()

                        message = (
                            "Legacy payment cannot be verified automatically. "
                            "Customer ownership must be checked first."
                        )

                    else:

                        # Get exact vehicle mappings
                        mapping_rows = conn.execute("""
                            SELECT vehicle_id, user_id
                            FROM payment_vehicles
                            WHERE payment_id = ?
                        """, (payment_id,)).fetchall()

                        if not mapping_rows or any(
                            row["user_id"] != user_id
                            for row in mapping_rows
                        ):

                            conn.rollback()

                            message = (
                                "No valid vehicle mapping found. "
                                "Payment was not verified."
                            )

                        else:

                            # Validate mapped vehicle records
                            vehicle_rows = conn.execute("""
                                SELECT v.id, v.parking_fee
                                FROM payment_vehicles pv
                                JOIN vehicles v
                                    ON v.id = pv.vehicle_id
                                WHERE pv.payment_id = ?
                                  AND pv.user_id = ?
                                  AND v.user_id = ?
                                  AND UPPER(REPLACE(v.vehicle_number, ' ', '')) =
                                      UPPER(REPLACE(?, ' ', ''))
                                  AND v.status = 'Exited'
                                  AND v.payment_status = 'NOT PAID'
                            """, (
                                payment_id,
                                user_id,
                                user_id,
                                vehicle_number
                            )).fetchall()

                            mapped_amount = round(
                                sum(
                                    float(row["parking_fee"] or 0)
                                    for row in vehicle_rows
                                ),
                                2
                            )

                            if (
                                len(vehicle_rows) != len(mapping_rows)
                                or mapped_amount != round(
                                    float(payment["amount"]), 2
                                )
                            ):

                                conn.rollback()

                                message = (
                                    "Vehicle records or payment amount "
                                    "do not match. Payment was not verified."
                                )

                            else:

                                # Update only mapped vehicle records
                                conn.executemany("""
                                    UPDATE vehicles
                                    SET payment_status = 'PAID'
                                    WHERE id = ?
                                      AND user_id = ?
                                      AND status = 'Exited'
                                      AND payment_status = 'NOT PAID'
                                """, [
                                    (row["id"], user_id)
                                    for row in vehicle_rows
                                ])

                                # Verify payment
                                payment_update = conn.execute("""
                                    UPDATE payments
                                    SET payment_status = 'PAID'
                                    WHERE id = ?
                                      AND user_id = ?
                                      AND payment_status = 'PENDING VERIFICATION'
                                """, (
                                    payment_id,
                                    user_id
                                ))

                                if payment_update.rowcount != 1:

                                    conn.rollback()

                                    message = (
                                        "Payment verification failed."
                                    )

                                else:

                                    conn.commit()

                                    message = (
                                        "Payment verified successfully!"
                                    )

        pending_payments = conn.execute("""
            SELECT *
            FROM payments
            WHERE payment_status = 'PENDING VERIFICATION'
            ORDER BY id DESC
        """).fetchall()

        return render_template(
            "admin_payment_verification.html",
            payments=pending_payments,
            message=message
        )

    finally:
        conn.close()
# =====================================================
# ADMIN COLLECT PENDING PAYMENTS
# =====================================================

@app.route(
    "/admin-collect-pending",
    methods=["GET", "POST"]
)
def admin_collect_pending():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()
    message = ""

    try:

        if request.method == "POST":

            vehicle_number = request.form.get(
                "vehicle_number", ""
            ).strip().upper()

            user_id_value = request.form.get(
                "user_id", ""
            ).strip()

            if not vehicle_number or not user_id_value:
                message = "Invalid vehicle or customer details."

            else:
                try:
                    user_id = int(user_id_value)
                except (ValueError, TypeError):
                    user_id = None

                if user_id is None:
                    message = "Invalid customer ID."

                else:
                    conn.execute("BEGIN IMMEDIATE")

                    result = conn.execute("""
                        SELECT COALESCE(SUM(parking_fee), 0) AS total
                        FROM vehicles
                        WHERE UPPER(REPLACE(vehicle_number, ' ', '')) =
                              UPPER(REPLACE(?, ' ', ''))
                        AND user_id = ?
                        AND status = 'Exited'
                        AND payment_status = 'NOT PAID'
                    """, (
                        vehicle_number,
                        user_id
                    )).fetchone()

                    amount = float(result["total"] or 0)

                    pending = conn.execute("""
                        SELECT id
                        FROM payments
                        WHERE UPPER(REPLACE(vehicle_number, ' ', '')) =
                              UPPER(REPLACE(?, ' ', ''))
                        AND user_id = ?
                        AND payment_status = 'PENDING VERIFICATION'
                        LIMIT 1
                    """, (
                        vehicle_number,
                        user_id
                    )).fetchone()

                    if amount <= 0:

                        conn.rollback()
                        message = "No pending amount found."

                    elif pending:

                        conn.rollback()
                        message = (
                            "This customer already has a payment "
                            "awaiting verification."
                        )

                    else:

                        conn.execute("""
                            INSERT INTO payments (
                                vehicle_number,
                                amount,
                                payment_mode,
                                payment_status,
                                payment_time,
                                user_id
                            )
                            VALUES (?, ?, ?, ?, ?, ?)
                        """, (
                            vehicle_number,
                            amount,
                            "Cash",
                            "PAID",
                            datetime.now().strftime(
                                "%Y-%m-%d %H:%M:%S"
                            ),
                            user_id
                        ))

                        conn.execute("""
                            UPDATE vehicles
                            SET payment_status = 'PAID'
                            WHERE UPPER(REPLACE(vehicle_number, ' ', '')) =
                                  UPPER(REPLACE(?, ' ', ''))
                            AND user_id = ?
                            AND status = 'Exited'
                            AND payment_status = 'NOT PAID'
                        """, (
                            vehicle_number,
                            user_id
                        ))

                        conn.commit()

                        message = (
                            "Cash collected and payment marked as PAID!"
                        )

        pending_vehicles = conn.execute("""
            SELECT
                user_id,
                MIN(vehicle_number) AS vehicle_number,
                MIN(owner_name) AS owner_name,
                SUM(parking_fee) AS total_amount
            FROM vehicles
            WHERE status = 'Exited'
            AND payment_status = 'NOT PAID'
            AND NOT EXISTS (
                SELECT 1
                FROM payments p
                WHERE UPPER(REPLACE(p.vehicle_number, ' ', '')) =
                      UPPER(REPLACE(vehicles.vehicle_number, ' ', ''))
                AND p.user_id = vehicles.user_id
                AND p.payment_status = 'PENDING VERIFICATION'
            )
            GROUP BY
                user_id,
                UPPER(REPLACE(vehicle_number, ' ', ''))
            ORDER BY vehicle_number
        """).fetchall()

        return render_template(
            "admin_collect_pending.html",
            pending_vehicles=pending_vehicles,
            message=message
        )

    except Exception as e:
        conn.rollback()
        app.logger.exception("Admin Collect Pending Failed")
        message = f"Payment collection error: {e}"

        return render_template(
            "admin_collect_pending.html",
            pending_vehicles=[],
            message=message
        )

    finally:
        conn.close()
# =====================================================
# ADMIN PAYMENT HISTORY
# =====================================================

@app.route("/admin-payment-history")
def admin_payment_history():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        payments = conn.execute("""
            SELECT *
            FROM payments
            ORDER BY id DESC
        """).fetchall()

        total_payments = conn.execute("""
            SELECT COUNT(*) AS total
            FROM payments
        """).fetchone()["total"]

        total_paid = conn.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM payments
            WHERE payment_status = 'PAID'
        """).fetchone()["total"]

        pending_count = conn.execute("""
            SELECT COUNT(*) AS total
            FROM payments
            WHERE payment_status = 'PENDING VERIFICATION'
        """).fetchone()["total"]

        return render_template(
            "admin_payment_history.html",
            payments=payments,
            total_payments=total_payments,
            total_paid=total_paid,
            pending_count=pending_count
        )

    finally:
        conn.close()

# =====================================================
# ADMIN REPORTS
# =====================================================

@app.route("/admin-reports")
def admin_reports():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        # Total vehicle records
        total_vehicles = conn.execute("""
            SELECT COUNT(*) FROM vehicles
        """).fetchone()[0]

        # Currently parked vehicles
        currently_parked = conn.execute("""
            SELECT COUNT(*)
            FROM vehicles
            WHERE status = 'Parked'
        """).fetchone()[0]

        # Exited vehicles
        exited_vehicles = conn.execute("""
            SELECT COUNT(*)
            FROM vehicles
            WHERE status = 'Exited'
        """).fetchone()[0]

        # Total paid revenue
        total_revenue = conn.execute("""
            SELECT COALESCE(SUM(amount), 0)
            FROM payments
            WHERE payment_status = 'PAID'
        """).fetchone()[0]

        # Pending parking amount
        pending_amount = conn.execute("""
            SELECT COALESCE(SUM(parking_fee), 0)
            FROM vehicles
            WHERE status = 'Exited'
            AND payment_status = 'NOT PAID'
        """).fetchone()[0]

        # Vehicle records
        vehicle_reports = conn.execute("""
            SELECT
                id,
                vehicle_number,
                owner_name,
                vehicle_type,
                slot_number,
                entry_time,
                exit_time,
                parking_fee,
                payment_status,
                status
            FROM vehicles
            ORDER BY id DESC
        """).fetchall()

        # Payment records
        payment_reports = conn.execute("""
            SELECT
                id,
                vehicle_number,
                amount,
                payment_mode,
                payment_status,
                payment_time
            FROM payments
            ORDER BY id DESC
        """).fetchall()

        return render_template(
            "admin_reports.html",
            total_vehicles=total_vehicles,
            currently_parked=currently_parked,
            exited_vehicles=exited_vehicles,
            total_revenue=total_revenue,
            pending_amount=pending_amount,
            vehicle_reports=vehicle_reports,
            payment_reports=payment_reports
        )

    finally:
        conn.close()

# =====================================================
# ADMIN ANALYTICS
# =====================================================

@app.route("/admin-analytics")
def admin_analytics():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        # Total vehicles
        total_vehicles = conn.execute("""
            SELECT COUNT(*)
            FROM vehicles
        """).fetchone()[0]

        # Currently parked vehicles
        currently_parked = conn.execute("""
            SELECT COUNT(*)
            FROM vehicles
            WHERE status = 'Parked'
        """).fetchone()[0]

        # Total paid revenue
        total_revenue = conn.execute("""
            SELECT COALESCE(SUM(amount), 0)
            FROM payments
            WHERE payment_status = 'PAID'
        """).fetchone()[0]

        # Pending payments
        pending_data = conn.execute("""
            SELECT
                COALESCE(SUM(parking_fee), 0) AS amount,
                COUNT(*) AS total
            FROM vehicles
            WHERE status = 'Exited'
            AND payment_status = 'NOT PAID'
        """).fetchone()

        pending_amount = pending_data["amount"]
        pending_count = pending_data["total"]

        # Vehicle type statistics
        vehicle_stats = conn.execute("""
            SELECT
                vehicle_type,
                COUNT(*) AS total
            FROM vehicles
            GROUP BY vehicle_type
            ORDER BY vehicle_type
        """).fetchall()

        # Daily parking revenue
        daily_revenue = conn.execute("""
            SELECT
                DATE(payment_time) AS day,
                SUM(amount) AS revenue
            FROM payments
            WHERE payment_status = 'PAID'
            GROUP BY DATE(payment_time)
            ORDER BY DATE(payment_time)
        """).fetchall()

        # Monthly parking revenue
        monthly_revenue = conn.execute("""
            SELECT
                STRFTIME('%Y-%m', payment_time) AS month,
                SUM(amount) AS revenue
            FROM payments
            WHERE payment_status = 'PAID'
            GROUP BY STRFTIME('%Y-%m', payment_time)
            ORDER BY month
        """).fetchall()

        # Parking slot statistics
        slot_stats = conn.execute("""
            SELECT
                status,
                COUNT(*) AS total
            FROM parking_slots
            GROUP BY status
            ORDER BY status
        """).fetchall()

        return render_template(
            "admin_analytics.html",
            total_vehicles=total_vehicles,
            currently_parked=currently_parked,
            total_revenue=total_revenue,
            pending_amount=pending_amount,
            pending_count=pending_count,
            vehicle_stats=vehicle_stats,
            daily_revenue=daily_revenue,
            monthly_revenue=monthly_revenue,
            slot_stats=slot_stats
        )

    finally:
        conn.close()


# =====================================================
# ADMIN EXPORT REPORTS PDF
# =====================================================


@app.route("/admin-export-reports-pdf")
def admin_export_reports_pdf():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:
        total_vehicles = conn.execute(
            "SELECT COUNT(*) FROM vehicles"
        ).fetchone()[0]

        currently_parked = conn.execute("""
            SELECT COUNT(*) FROM vehicles
            WHERE status = 'Parked'
        """).fetchone()[0]

        exited_vehicles = conn.execute("""
            SELECT COUNT(*) FROM vehicles
            WHERE status = 'Exited'
        """).fetchone()[0]

        total_revenue = conn.execute("""
            SELECT COALESCE(SUM(amount), 0)
            FROM payments
            WHERE payment_status = 'PAID'
        """).fetchone()[0]

        pending_amount = conn.execute("""
            SELECT COALESCE(SUM(parking_fee), 0)
            FROM vehicles
            WHERE status = 'Exited'
            AND payment_status = 'NOT PAID'
        """).fetchone()[0]

        vehicle_reports = conn.execute("""
            SELECT id, vehicle_number, owner_name,
                   vehicle_type, slot_number, entry_time,
                   exit_time, parking_fee,
                   payment_status, status
            FROM vehicles
            ORDER BY id DESC
        """).fetchall()

        payment_reports = conn.execute("""
            SELECT id, vehicle_number, amount,
                   payment_mode, payment_status, payment_time
            FROM payments
            ORDER BY id DESC
        """).fetchall()

    finally:
        conn.close()

    # REPORTLAB IMPORTS
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import (
        getSampleStyleSheet,
        ParagraphStyle
    )
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        SimpleDocTemplate,
        Paragraph,
        Spacer,
        Table,
        LongTable,
        TableStyle
    )
    from xml.sax.saxutils import escape

    # PROFESSIONAL THEME
    navy = colors.HexColor("#081426")
    blue = colors.HexColor("#075985")
    sky_blue = colors.HexColor("#38BDF8")
    light_blue = colors.HexColor("#E0F2FE")
    light_bg = colors.HexColor("#F1F5F9")
    dark_text = colors.HexColor("#1E293B")
    muted = colors.HexColor("#64748B")
    border = colors.HexColor("#CBD5E1")
    green = colors.HexColor("#15803D")
    red = colors.HexColor("#B91C1C")

    # PDF BUFFER
    pdf_buffer = io.BytesIO()

    document = SimpleDocTemplate(
        pdf_buffer,
        pagesize=landscape(A4),
        rightMargin=12 * mm,
        leftMargin=12 * mm,
        topMargin=15 * mm,
        bottomMargin=20 * mm,
        title="Smart Parking Admin Reports",
        author="Smart Parking Management System"
    )

    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        "AdminTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=21,
        leading=25,
        textColor=colors.white,
        alignment=1
    )

    subtitle_style = ParagraphStyle(
        "AdminSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=13,
        textColor=colors.HexColor("#BAE6FD"),
        alignment=1
    )

    section_style = ParagraphStyle(
        "AdminSection",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=13,
        leading=17,
        textColor=blue,
        spaceAfter=8
    )

    cell_style = ParagraphStyle(
        "AdminCell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=6.5,
        leading=8.5,
        textColor=dark_text,
        wordWrap="CJK"
    )

    header_cell_style = ParagraphStyle(
        "AdminHeaderCell",
        parent=cell_style,
        fontName="Helvetica-Bold",
        fontSize=7,
        leading=9,
        textColor=colors.white,
        alignment=1
    )

    summary_label_style = ParagraphStyle(
        "SummaryLabel",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=11,
        textColor=muted,
        alignment=1
    )

    summary_value_style = ParagraphStyle(
        "SummaryValue",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=15,
        leading=19,
        textColor=navy,
        alignment=1
    )

    def cell(value):
        return Paragraph(
            escape(str(value if value is not None else "-")),
            cell_style
        )

    story = []

    # REPORT HEADER
    header_table = Table(
        [
            [
                Paragraph(
                    "SMART PARKING MANAGEMENT SYSTEM",
                    title_style
                )
            ],
            [
                Paragraph(
                    "ADMINISTRATION | PARKING & PAYMENT REPORTS",
                    subtitle_style
                )
            ],
            [
                Paragraph(
                    "COMPLETE SYSTEM REPORT",
                    subtitle_style
                )
            ]
        ],
        colWidths=[273 * mm]
    )

    header_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), navy),
        ("LINEBELOW", (0, -1), (-1, -1), 3, sky_blue),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, 0), 17),
        ("BOTTOMPADDING", (0, -1), (-1, -1), 15)
    ]))

    story.append(header_table)
    story.append(Spacer(1, 16))

    # SUMMARY SECTION
    story.append(Paragraph(
        "SYSTEM OVERVIEW",
        section_style
    ))

    summary_items = [
        ("TOTAL VEHICLES", str(total_vehicles)),
        ("CURRENTLY PARKED", str(currently_parked)),
        ("EXITED VEHICLES", str(exited_vehicles)),
        ("TOTAL PAID REVENUE",
         "Rs. {:.2f}".format(total_revenue or 0)),
        ("PENDING AMOUNT",
         "Rs. {:.2f}".format(pending_amount or 0))
    ]

    summary_data = []

    for label, value in summary_items:
        summary_data.append([
            Paragraph(escape(label), summary_label_style),
            Paragraph(escape(value), summary_value_style)
        ])

    summary_table = Table(
        [summary_data],
        colWidths=[54.6 * mm] * 5
    )

    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), light_blue),
        ("BOX", (0, 0), (-1, -1), 0.8, border),
        ("INNERGRID", (0, 0), (-1, -1), 0.6, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 11),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 11)
    ]))

    story.append(summary_table)
    story.append(Spacer(1, 20))

    # VEHICLE REPORTS
    story.append(Paragraph(
        "VEHICLE REPORTS",
        section_style
    ))

    vehicle_data = [[
        "ID",
        "Vehicle Number",
        "Owner",
        "Type",
        "Slot",
        "Entry Time",
        "Exit Time",
        "Fee (Rs.)",
        "Payment",
        "Status"
    ]]

    for v in vehicle_reports:

        vehicle_data.append([
            cell(v["id"]),
            cell(v["vehicle_number"]),
            cell(v["owner_name"]),
            cell(v["vehicle_type"]),
            cell(v["slot_number"]),
            cell(v["entry_time"]),
            cell(v["exit_time"]),
            cell("{:.2f}".format(v["parking_fee"] or 0)),
            cell(v["payment_status"]),
            cell(v["status"])
        ])

    vehicle_table = LongTable(
        vehicle_data,
        colWidths=[
            9 * mm,
            25 * mm,
            29 * mm,
            18 * mm,
            13 * mm,
            34 * mm,
            34 * mm,
            19 * mm,
            30 * mm,
            22 * mm
        ],
        repeatRows=1
    )

    vehicle_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), blue),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, light_bg]),
        ("GRID", (0, 0), (-1, -1), 0.4, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (4, 1), (4, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7)
    ]))

    story.append(vehicle_table)
    story.append(Spacer(1, 20))

    # PAYMENT REPORTS
    story.append(Paragraph(
        "PAYMENT REPORTS",
        section_style
    ))

    payment_data = [[
        "Payment ID",
        "Vehicle Number",
        "Amount",
        "Payment Mode",
        "Payment Status",
        "Payment Time"
    ]]

    for p in payment_reports:

        payment_data.append([
            cell(p["id"]),
            cell(p["vehicle_number"]),
            cell("Rs. {:.2f}".format(p["amount"] or 0)),
            cell(p["payment_mode"]),
            cell(p["payment_status"]),
            cell(p["payment_time"])
        ])

    payment_table = LongTable(
        payment_data,
        colWidths=[
            25 * mm,
            40 * mm,
            30 * mm,
            40 * mm,
            48 * mm,
            50 * mm
        ],
        repeatRows=1
    )

    payment_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), blue),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, light_bg]),
        ("GRID", (0, 0), (-1, -1), 0.4, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8)
    ]))

    story.append(payment_table)

    # FOOTER
    def add_page_footer(canvas, doc):

        canvas.saveState()

        page_width, page_height = landscape(A4)

        canvas.setStrokeColor(border)
        canvas.setLineWidth(0.6)

        canvas.line(
            12 * mm,
            14 * mm,
            page_width - 12 * mm,
            14 * mm
        )

        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(muted)

        canvas.drawString(
            12 * mm,
            9 * mm,
            "Smart Parking Management System | Admin Report"
        )

        canvas.drawRightString(
            page_width - 12 * mm,
            9 * mm,
            f"Page {doc.page}"
        )

        canvas.restoreState()

    # GENERATE PDF
    document.build(
        story,
        onFirstPage=add_page_footer,
        onLaterPages=add_page_footer
    )

    pdf_buffer.seek(0)

    return send_file(
        pdf_buffer,
        as_attachment=True,
        download_name="Smart_Parking_Reports.pdf",
        mimetype="application/pdf"
    )

# =====================================================
# CUSTOMER - MY PAYMENT RECEIPTS
# =====================================================

@app.route("/my-payment-receipts")
def my_payment_receipts():

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]
    conn = get_db()

    try:
        receipts = conn.execute("""
            SELECT p.*
            FROM payments p
            WHERE p.user_id = ?
              AND p.payment_status = 'PAID'
              AND EXISTS (
                  SELECT 1
                  FROM payment_vehicles pv
                  WHERE pv.payment_id = p.id
                    AND pv.user_id = p.user_id
              )
            ORDER BY p.id DESC
        """, (user_id,)).fetchall()

        return render_template(
            "my_payment_receipts.html",
            receipts=receipts
        )

    finally:
        conn.close()

# =====================================================
# CUSTOMER - DOWNLOAD PAYMENT RECEIPT PDF
# =====================================================


@app.route("/download-payment-receipt/<int:payment_id>")
def download_payment_receipt(payment_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]
    conn = get_db()

    try:
        payment = conn.execute("""
            SELECT
                p.*,
                u.name AS customer_name,
                u.username
            FROM payments p
            JOIN users u ON u.id = p.user_id
            WHERE p.id = ?
              AND p.user_id = ?
              AND p.payment_status = 'PAID'
        """, (payment_id, user_id)).fetchone()

        if payment is None:
            flash("Receipt not found or payment is not verified.")
            return redirect(url_for("my_payment_receipts"))

        vehicles = conn.execute("""
            SELECT v.*
            FROM payment_vehicles pv
            JOIN vehicles v ON v.id = pv.vehicle_id
            WHERE pv.payment_id = ?
              AND pv.user_id = ?
              AND v.user_id = ?
              AND v.status = 'Exited'
              AND v.payment_status = 'PAID'
            ORDER BY v.id
        """, (payment_id, user_id, user_id)).fetchall()

        mapping_count = conn.execute("""
            SELECT COUNT(*)
            FROM payment_vehicles
            WHERE payment_id = ?
              AND user_id = ?
        """, (payment_id, user_id)).fetchone()[0]

        if not vehicles or len(vehicles) != mapping_count:
            flash("No valid parking records found for this receipt.")
            return redirect(url_for("my_payment_receipts"))
        total = round(
            sum(float(v["parking_fee"] or 0) for v in vehicles),
            2
        )

        payment_amount = round(float(payment["amount"] or 0), 2)

        if total != payment_amount:
            flash("Receipt amount verification failed.")
            return redirect(url_for("my_payment_receipts"))

        # REPORTLAB IMPORTS
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import (
            getSampleStyleSheet,
            ParagraphStyle
        )
        from reportlab.lib.units import mm
        from reportlab.platypus import (
            SimpleDocTemplate,
            Paragraph,
            Spacer,
            Table,
            TableStyle,
            KeepTogether
        )
        from xml.sax.saxutils import escape

        # PROFESSIONAL COLOUR THEME
        navy = colors.HexColor("#081426")
        blue = colors.HexColor("#075985")
        sky_blue = colors.HexColor("#38BDF8")
        light_blue = colors.HexColor("#E0F2FE")
        light_bg = colors.HexColor("#F1F5F9")
        dark_text = colors.HexColor("#1E293B")
        muted = colors.HexColor("#64748B")
        green = colors.HexColor("#15803D")
        border = colors.HexColor("#CBD5E1")

        # DURATION CALCULATION
        def calculate_duration(entry_value, exit_value):

            formats = [
                "%d-%m-%Y %I:%M:%S %p",
                "%Y-%m-%d %H:%M:%S",
                "%d-%m-%Y %H:%M:%S"
            ]

            entry = None
            exit_time = None

            for fmt in formats:
                try:
                    entry = datetime.strptime(entry_value, fmt)
                    break
                except (ValueError, TypeError):
                    continue

            for fmt in formats:
                try:
                    exit_time = datetime.strptime(exit_value, fmt)
                    break
                except (ValueError, TypeError):
                    continue

            if entry is None or exit_time is None:
                return "Unavailable"

            seconds = max(
                0,
                int((exit_time - entry).total_seconds())
            )

            hours, remainder = divmod(seconds, 3600)
            minutes, secs = divmod(remainder, 60)

            return f"{hours}h {minutes}m {secs}s"

        # PDF BUFFER
        pdf_buffer = io.BytesIO()

        document = SimpleDocTemplate(
            pdf_buffer,
            pagesize=A4,
            rightMargin=20 * mm,
            leftMargin=20 * mm,
            topMargin=18 * mm,
            bottomMargin=22 * mm,
            title="Smart Parking Payment Receipt",
            author="Smart Parking Management System"
        )

        styles = getSampleStyleSheet()

        title_style = ParagraphStyle(
            "ProfessionalTitle",
            parent=styles["Title"],
            fontName="Helvetica-Bold",
            fontSize=21,
            leading=25,
            textColor=colors.white,
            alignment=1
        )

        subtitle_style = ParagraphStyle(
            "ProfessionalSubtitle",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=10,
            leading=14,
            textColor=colors.HexColor("#BAE6FD"),
            alignment=1
        )

        section_style = ParagraphStyle(
            "SectionHeading",
            parent=styles["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=12,
            leading=16,
            textColor=blue,
            spaceAfter=9
        )

        label_style = ParagraphStyle(
            "DetailLabel",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=13,
            textColor=muted
        )

        value_style = ParagraphStyle(
            "DetailValue",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=13,
            textColor=dark_text
        )

        cell_style = ParagraphStyle(
            "TableCell",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=7.5,
            leading=10,
            textColor=dark_text,
            wordWrap="CJK"
        )

        header_cell_style = ParagraphStyle(
            "TableHeader",
            parent=cell_style,
            fontName="Helvetica-Bold",
            textColor=colors.white,
            alignment=1
        )

        story = []

        # RECEIPT HEADER
        header_table = Table(
            [
                [
                    Paragraph(
                        "SMART PARKING SYSTEM",
                        title_style
                    )
                ],
                [
                    Paragraph(
                        "SMART  |  SECURE  |  EFFICIENT",
                        subtitle_style
                    )
                ],
                [
                    Paragraph(
                        "<b>OFFICIAL PAYMENT RECEIPT</b>",
                        subtitle_style
                    )
                ]
            ],
            colWidths=[170 * mm]
        )

        header_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), navy),
            ("TOPPADDING", (0, 0), (-1, 0), 19),
            ("BOTTOMPADDING", (0, -1), (-1, -1), 17),
            ("LEFTPADDING", (0, 0), (-1, -1), 12),
            ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ("LINEBELOW", (0, -1), (-1, -1), 3, sky_blue)
        ]))

        story.append(header_table)
        story.append(Spacer(1, 15))

        # RECEIPT ID AND PAYMENT STATUS
        receipt_id = f"SP-{payment['id']:06d}"

        status_style = ParagraphStyle(
            "PaidStatus",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=10,
            textColor=green,
            alignment=2
        )

        summary_table = Table(
            [[
                Paragraph(
                    f"<b>RECEIPT NO.</b><br/>{receipt_id}",
                    value_style
                ),
                Paragraph(
                    "<b>PAYMENT STATUS</b><br/>PAID",
                    status_style
                )
            ]],
            colWidths=[85 * mm, 85 * mm]
        )

        summary_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), light_blue),
            ("BOX", (0, 0), (-1, -1), 0.8, border),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 12),
            ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ("TOPPADDING", (0, 0), (-1, -1), 12),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 12)
        ]))

        story.append(summary_table)
        story.append(Spacer(1, 17))

        # CUSTOMER DETAILS
        customer_name = (
            payment["customer_name"]
            or payment["username"]
            or "-"
        )

        story.append(Paragraph(
            "CUSTOMER & PAYMENT INFORMATION",
            section_style
        ))

        receipt_details = [
            [
                Paragraph("Customer ID", label_style),
                Paragraph(escape(str(user_id)), value_style)
            ],
            [
                Paragraph("Customer Name", label_style),
                Paragraph(escape(str(customer_name)), value_style)
            ],
            [
                Paragraph("Vehicle Number", label_style),
                Paragraph(
                    escape(str(payment["vehicle_number"] or "-")),
                    value_style
                )
            ],
            [
                Paragraph("Payment Date", label_style),
                Paragraph(
                    escape(str(payment["payment_time"] or "-")),
                    value_style
                )
            ],
            [
                Paragraph("Payment Mode", label_style),
                Paragraph(
                    escape(str(payment["payment_mode"] or "-")),
                    value_style
                )
            ]
        ]

        details_table = Table(
            receipt_details,
            colWidths=[42 * mm, 128 * mm]
        )

        details_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, -1), light_bg),
            ("BACKGROUND", (1, 0), (1, -1), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.5, border),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 9),
            ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ("TOPPADDING", (0, 0), (-1, -1), 9),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 9)
        ]))

        story.append(details_table)
        story.append(Spacer(1, 19))

        # PARKING DETAILS
        story.append(Paragraph(
            "PARKING DETAILS",
            section_style
        ))

        vehicle_data = [[
            Paragraph("Vehicle Type", header_cell_style),
            Paragraph("Entry Time", header_cell_style),
            Paragraph("Exit Time", header_cell_style),
            Paragraph("Duration", header_cell_style),
            Paragraph("Fee (Rs.)", header_cell_style)
        ]]

        for vehicle in vehicles:

            duration = calculate_duration(
                vehicle["entry_time"],
                vehicle["exit_time"]
            )

            vehicle_data.append([
                Paragraph(
                    escape(str(vehicle["vehicle_type"] or "-")),
                    cell_style
                ),
                Paragraph(
                    escape(str(vehicle["entry_time"] or "-")),
                    cell_style
                ),
                Paragraph(
                    escape(str(vehicle["exit_time"] or "-")),
                    cell_style
                ),
                Paragraph(
                    escape(str(duration)),
                    cell_style
                ),
                Paragraph(
                    f"{float(vehicle['parking_fee'] or 0):.2f}",
                    cell_style
                )
            ])

        vehicle_table = Table(
            vehicle_data,
            colWidths=[
                24 * mm,
                39 * mm,
                39 * mm,
                38 * mm,
                30 * mm
            ],
            repeatRows=1
        )

        vehicle_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), blue),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1),
             [colors.white, light_bg]),
            ("GRID", (0, 0), (-1, -1), 0.5, border),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (4, 1), (4, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 9),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 9)
        ]))

        story.append(vehicle_table)
        story.append(Spacer(1, 18))

        # TOTAL AMOUNT HIGHLIGHT
        amount_style = ParagraphStyle(
            "AmountStyle",
            parent=styles["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=17,
            leading=22,
            textColor=colors.white,
            alignment=2
        )

        amount_table = Table(
            [[
                Paragraph("TOTAL PAID AMOUNT", subtitle_style),
                Paragraph(f"Rs. {total:.2f}", amount_style)
            ]],
            colWidths=[85 * mm, 85 * mm]
        )

        amount_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), navy),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 12),
            ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ("TOPPADDING", (0, 0), (-1, -1), 15),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 15)
        ]))

        story.append(amount_table)
        story.append(Spacer(1, 22))

        # THANK YOU MESSAGE
        thank_style = ParagraphStyle(
            "ThankYou",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=16,
            alignment=1,
            textColor=blue
        )

        story.append(Paragraph(
            "Thank you for using Smart Parking System!",
            thank_style
        ))

        story.append(Spacer(1, 5))

        story.append(Paragraph(
            "This is a computer-generated payment receipt.",
            ParagraphStyle(
                "SmallNote",
                parent=styles["Normal"],
                fontSize=8,
                alignment=1,
                textColor=muted
            )
        ))

        # PAGE FOOTER
        def add_page_footer(canvas, doc):

            canvas.saveState()

            page_width, page_height = A4

            canvas.setStrokeColor(border)
            canvas.setLineWidth(0.6)

            canvas.line(
                20 * mm,
                15 * mm,
                page_width - 20 * mm,
                15 * mm
            )

            canvas.setFont("Helvetica", 8)
            canvas.setFillColor(muted)

            canvas.drawString(
                20 * mm,
                10 * mm,
                "Smart Parking Management System"
            )

            canvas.drawRightString(
                page_width - 20 * mm,
                10 * mm,
                f"Page {doc.page}"
            )

            canvas.restoreState()

        # GENERATE PDF
        document.build(
            story,
            onFirstPage=add_page_footer,
            onLaterPages=add_page_footer
        )

        pdf_buffer.seek(0)

        return send_file(
            pdf_buffer,
            as_attachment=True,
            download_name=f"Parking_Receipt_{receipt_id}.pdf",
            mimetype="application/pdf"
        )

    finally:
        conn.close()

# =====================================================
# ADMIN PARKING MAP
# =====================================================

@app.route("/admin-parking-map")
def admin_parking_map():

    if "admin_id" not in session:
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:
        parking_map = conn.execute("""
            SELECT
                ps.slot_number,
                ps.vehicle_type,

                CASE
                    WHEN EXISTS (
                        SELECT 1
                        FROM vehicles v
                        WHERE v.slot_number = ps.slot_number
                        AND v.status = 'Parked'
                    )
                    THEN 'Occupied'
                    ELSE 'Available'
                END AS current_status,

                (
                    SELECT v.vehicle_number
                    FROM vehicles v
                    WHERE v.slot_number = ps.slot_number
                    AND v.status = 'Parked'
                    ORDER BY v.id DESC
                    LIMIT 1
                ) AS vehicle_number

            FROM parking_slots ps
            ORDER BY ps.slot_number
        """).fetchall()

        total_slots = len(parking_map)

        occupied_slots = sum(
            1 for slot in parking_map
            if slot["current_status"] == "Occupied"
        )

        available_slots = total_slots - occupied_slots

        return render_template(
            "admin_parking_map.html",
            parking_map=parking_map,
            total_slots=total_slots,
            occupied_slots=occupied_slots,
            available_slots=available_slots
        )

    finally:
        conn.close()
# =====================================================
# ADMIN LOGOUT
# =====================================================

@app.route("/admin-logout")
def admin_logout():

    session.clear()

    flash("Admin logged out successfully.")

    return redirect("/")


# =====================================================
# USER LOGOUT
# =====================================================

@app.route("/logout")
def logout():

    history_id = session.get("login_history_id")
    user_id = session.get("user_id")

    if history_id and user_id:

        conn = get_db()

        try:

            conn.execute("""
                UPDATE login_history
                SET logout_time = CURRENT_TIMESTAMP
                WHERE id = ?
                AND user_id = ?
            """, (
                history_id,
                user_id
            ))

            conn.commit()

        finally:
            conn.close()

    session.clear()

    flash("Logged out successfully.")

    return redirect("/")

# INTERNAL SERVER ERROR HANDLER

@app.errorhandler(500)
def internal_server_error(error):

    error_path = os.path.join(BASE_DIR, "payment_error.log")
    original_error = getattr(error, "original_exception", None)

    if original_error is not None:
        error_details = "".join(
            traceback.format_exception(
                type(original_error),
                original_error,
                original_error.__traceback__
            )
        )
        app.logger.error(
            "Unhandled server error on %s:\n%s",
            request.path,
            error_details
        )
    else:
        error_details = f"{type(error).__name__}: {error}"
        app.logger.error(
            "HTTP 500 on %s: %s",
            request.path,
            error_details
        )

    try:
        with open(error_path, "a", encoding="utf-8") as file:
            file.write(
                f"\n\n========== SERVER ERROR: {request.path} ==========\n"
            )
            file.write(error_details)

    except Exception:
        app.logger.exception("Unable to write error log")

    return (
        "Internal Server Error. See smart_parking_web/payment_error.log "
        "and the server terminal for details.",
        500
    )


# =====================================================
# RUN APPLICATION
# =====================================================

try:

    create_table()

    create_login_history_table()

    initialize_parking_slots()

    initialize_admin()

    check_database()

    app.logger.info(
        "SMART PARKING DATABASE INITIALIZED SUCCESSFULLY"
    )

except Exception:

    app.logger.exception(
        "SMART PARKING DATABASE INITIALIZATION FAILED"
    )

    raise


# =====================================================
# RUN APPLICATION
# =====================================================

if __name__ == "__main__":

    # Start automatic database backup locally
    start_automatic_backup()

    print("\nSMART PARKING SERVER STARTING...")

    app.run(
        debug=False,
        host="127.0.0.1",
        port=5000
    )
