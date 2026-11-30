"""
EduCloud - Cloud-Based E-Learning Resource Management Platform
==============================================================
A small Flask (SaaS-style) web application where

  * teachers upload study materials, organised by Subject -> Topic
  * students browse, search and download those materials

Storage
-------
  * If the environment variable S3_BUCKET is set (and boto3 is installed),
    files are stored in an Amazon S3 bucket  -> cloud object storage.
  * Otherwise files are stored on the local disk (./uploads) so the project
    also runs inside a plain Ubuntu VirtualBox VM with no AWS account.

Run:  python3 app.py        (see README.md for the full setup)
"""
import mimetypes
import os
import secrets
import sqlite3
import uuid
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import (
    Flask, abort, flash, g, redirect, render_template, request,
    send_from_directory, session, url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

try:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:  # boto3 not installed -> local disk storage only
    boto3 = None
    BotoCoreError = ClientError = Exception

# --------------------------------------------------------------------------
# Configuration (all overridable with environment variables)
# --------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", BASE_DIR / "elearning.db"))
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", BASE_DIR / "uploads"))

S3_BUCKET = os.environ.get("S3_BUCKET", "").strip()
AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1")
TEACHER_CODE = os.environ.get("TEACHER_CODE", "").strip()  # optional sign-up code
USE_S3 = bool(S3_BUCKET and boto3)

MAX_UPLOAD_MB = 25
ALLOWED_EXTENSIONS = {
    "pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "txt", "md", "csv",
    "png", "jpg", "jpeg", "zip", "mp4",
}
DEFAULT_SUBJECTS = [
    "Computer Science", "Mathematics", "Physics", "Chemistry", "English",
]

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-this-secret-before-deploying")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

if S3_BUCKET and not boto3:
    print("WARNING: S3_BUCKET is set but boto3 is not installed - using local disk instead.")


# --------------------------------------------------------------------------
# Storage layer: S3 or local disk behind the same four functions
# --------------------------------------------------------------------------
_s3_client = None


def s3():
    global _s3_client
    if _s3_client is None:
        # Credentials come from the EC2 IAM role, `aws configure`, or env vars.
        _s3_client = boto3.client("s3", region_name=AWS_REGION)
    return _s3_client


def storage_label():
    return f"AWS S3 bucket: {S3_BUCKET}" if USE_S3 else "Local disk storage"


def storage_save(file_storage, key, content_type):
    if USE_S3:
        s3().upload_fileobj(
            file_storage.stream, S3_BUCKET, key,
            ExtraArgs={"ContentType": content_type},
        )
    else:
        path = UPLOAD_DIR / key
        path.parent.mkdir(parents=True, exist_ok=True)
        file_storage.save(path)


def storage_delete(key):
    try:
        if USE_S3:
            s3().delete_object(Bucket=S3_BUCKET, Key=key)
        else:
            (UPLOAD_DIR / key).unlink(missing_ok=True)
    except (BotoCoreError, ClientError, OSError) as exc:
        app.logger.warning("Could not delete %s: %s", key, exc)


def storage_send(material):
    """Return a Flask response that downloads the stored file."""
    if USE_S3:
        url = s3().generate_presigned_url(
            "get_object",
            Params={
                "Bucket": S3_BUCKET,
                "Key": material["storage_key"],
                "ResponseContentDisposition": f'attachment; filename="{material["original_name"]}"',
            },
            ExpiresIn=300,  # link valid for 5 minutes
        )
        return redirect(url)
    return send_from_directory(
        UPLOAD_DIR, material["storage_key"],
        as_attachment=True, download_name=material["original_name"],
    )


# --------------------------------------------------------------------------
# Database (SQLite)
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('teacher', 'student')),
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subjects (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS materials (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    description   TEXT,
    subject_id    INTEGER NOT NULL REFERENCES subjects(id),
    topic         TEXT NOT NULL,
    original_name TEXT NOT NULL,
    storage_key   TEXT NOT NULL,
    content_type  TEXT,
    size_bytes    INTEGER NOT NULL,
    uploaded_by   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    uploaded_at   TEXT NOT NULL,
    downloads     INTEGER NOT NULL DEFAULT 0
);
"""


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    if db.execute("SELECT COUNT(*) FROM subjects").fetchone()[0] == 0:
        db.executemany("INSERT INTO subjects(name) VALUES (?)", [(n,) for n in DEFAULT_SUBJECTS])
    db.commit()
    db.close()


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


init_db()


# --------------------------------------------------------------------------
# Request hooks, helpers, template filters
# --------------------------------------------------------------------------
@app.before_request
def csrf_protect():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    if request.method == "POST":
        sent = request.form.get("_csrf", "")
        if not secrets.compare_digest(sent, session["_csrf"]):
            abort(400)


@app.before_request
def load_user():
    g.user = None
    user_id = session.get("user_id")
    if user_id:
        g.user = get_db().execute(
            "SELECT id, name, email, role FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if g.user is None:
            session.pop("user_id", None)


@app.context_processor
def inject_globals():
    return {
        "csrf_token": session.get("_csrf", ""),
        "storage_label": storage_label(),
        "using_s3": USE_S3,
        "max_mb": MAX_UPLOAD_MB,
        "allowed_ext": ", ".join(sorted(ALLOWED_EXTENSIONS)),
        "teacher_code_required": bool(TEACHER_CODE),
    }


@app.template_filter("filesize")
def filesize_filter(num):
    num = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024


@app.template_filter("pretty_date")
def pretty_date_filter(value):
    try:
        return datetime.fromisoformat(value).strftime("%d %b %Y")
    except (TypeError, ValueError):
        return value or ""


@app.template_filter("ext")
def ext_filter(filename):
    return filename.rsplit(".", 1)[-1].upper()[:4] if "." in filename else "FILE"


def login_required(role=None):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.user is None:
                flash("Please log in to continue.", "info")
                return redirect(url_for("login", next=request.path))
            if role and g.user["role"] != role:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def safe_name(filename):
    """secure_filename() but never empty (e.g. for non-English file names)."""
    cleaned = secure_filename(filename)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if not cleaned or cleaned.lower() == ext:
        cleaned = f"file.{ext}" if ext else "file"
    return cleaned


# --------------------------------------------------------------------------
# Public pages and authentication
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/health")
def health():
    return {"status": "ok", "storage": storage_label()}


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role = request.form.get("role", "student")

        error = None
        if not name or not email or not password:
            error = "Please fill in all the fields."
        elif "@" not in email:
            error = "Please enter a valid email address."
        elif len(password) < 6:
            error = "Password must be at least 6 characters."
        elif role not in ("teacher", "student"):
            error = "Please choose a valid role."
        elif role == "teacher" and TEACHER_CODE and request.form.get("teacher_code", "") != TEACHER_CODE:
            error = "Invalid teacher access code."

        if error:
            flash(error, "error")
        else:
            try:
                db = get_db()
                cur = db.execute(
                    "INSERT INTO users(name, email, password_hash, role, created_at) VALUES (?,?,?,?,?)",
                    (name, email, generate_password_hash(password), role,
                     datetime.now().isoformat(timespec="seconds")),
                )
                db.commit()
            except sqlite3.IntegrityError:
                flash("An account with this email already exists.", "error")
            else:
                session.clear()
                session["user_id"] = cur.lastrowid
                flash(f"Welcome, {name}! Your {role} account is ready.", "success")
                return redirect(url_for("dashboard"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            nxt = request.args.get("next", "")
            if nxt.startswith("/") and not nxt.startswith("//"):
                return redirect(nxt)
            return redirect(url_for("dashboard"))
        flash("Incorrect email or password.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))


@app.route("/dashboard")
@login_required()
def dashboard():
    if g.user["role"] == "teacher":
        return redirect(url_for("teacher_dashboard"))
    return redirect(url_for("student_dashboard"))


# --------------------------------------------------------------------------
# Teacher interface
# --------------------------------------------------------------------------
@app.route("/teacher")
@login_required("teacher")
def teacher_dashboard():
    db = get_db()
    subjects = db.execute("SELECT * FROM subjects ORDER BY name").fetchall()
    materials = db.execute(
        """SELECT m.*, s.name AS subject_name
           FROM materials m JOIN subjects s ON s.id = m.subject_id
           WHERE m.uploaded_by = ?
           ORDER BY m.uploaded_at DESC""",
        (g.user["id"],),
    ).fetchall()
    stats = {
        "files": len(materials),
        "downloads": sum(m["downloads"] for m in materials),
        "subjects": len({m["subject_id"] for m in materials}),
    }
    return render_template("teacher.html", subjects=subjects, materials=materials, stats=stats)


@app.post("/subjects")
@login_required("teacher")
def add_subject():
    name = " ".join(request.form.get("name", "").split())
    if not name:
        flash("Subject name cannot be empty.", "error")
    else:
        try:
            db = get_db()
            db.execute("INSERT INTO subjects(name) VALUES (?)", (name,))
            db.commit()
            flash(f'Subject "{name}" added.', "success")
        except sqlite3.IntegrityError:
            flash("That subject already exists.", "error")
    return redirect(url_for("teacher_dashboard"))


@app.post("/upload")
@login_required("teacher")
def upload():
    title = request.form.get("title", "").strip()
    topic = request.form.get("topic", "").strip()
    description = request.form.get("description", "").strip()
    subject_id = request.form.get("subject_id", type=int)
    file = request.files.get("file")

    db = get_db()
    if not title or not topic or not subject_id:
        flash("Title, subject and topic are required.", "error")
    elif db.execute("SELECT 1 FROM subjects WHERE id = ?", (subject_id,)).fetchone() is None:
        flash("Please choose a valid subject.", "error")
    elif file is None or not file.filename:
        flash("Please choose a file to upload.", "error")
    elif not allowed_file(file.filename):
        flash("This file type is not allowed. Allowed: " + ", ".join(sorted(ALLOWED_EXTENSIONS)), "error")
    else:
        name = safe_name(file.filename)
        key = f"materials/{uuid.uuid4().hex}_{name}"
        content_type = file.mimetype or mimetypes.guess_type(name)[0] or "application/octet-stream"

        file.stream.seek(0, os.SEEK_END)
        size = file.stream.tell()
        file.stream.seek(0)

        try:
            storage_save(file, key, content_type)
        except (BotoCoreError, ClientError, OSError) as exc:
            app.logger.error("Upload failed: %s", exc)
            flash("Upload failed while saving the file to storage. Please try again.", "error")
            return redirect(url_for("teacher_dashboard"))

        db.execute(
            """INSERT INTO materials
               (title, description, subject_id, topic, original_name, storage_key,
                content_type, size_bytes, uploaded_by, uploaded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (title, description, subject_id, topic, name, key, content_type, size,
             g.user["id"], datetime.now().isoformat(timespec="seconds")),
        )
        db.commit()
        flash(f'"{title}" uploaded successfully.', "success")
    return redirect(url_for("teacher_dashboard"))


@app.post("/delete/<int:material_id>")
@login_required("teacher")
def delete_material(material_id):
    db = get_db()
    material = db.execute(
        "SELECT * FROM materials WHERE id = ? AND uploaded_by = ?",
        (material_id, g.user["id"]),
    ).fetchone()
    if material is None:
        abort(404)
    storage_delete(material["storage_key"])
    db.execute("DELETE FROM materials WHERE id = ?", (material_id,))
    db.commit()
    flash("Material deleted.", "success")
    return redirect(url_for("teacher_dashboard"))


# --------------------------------------------------------------------------
# Student interface
# --------------------------------------------------------------------------
@app.route("/student")
@login_required("student")
def student_dashboard():
    db = get_db()
    q = request.args.get("q", "").strip()
    subject_id = request.args.get("subject", type=int)

    sql = """SELECT m.*, s.name AS subject_name, u.name AS teacher_name
             FROM materials m
             JOIN subjects s ON s.id = m.subject_id
             JOIN users u ON u.id = m.uploaded_by
             WHERE 1 = 1"""
    params = []
    if subject_id:
        sql += " AND m.subject_id = ?"
        params.append(subject_id)
    if q:
        sql += " AND (m.title LIKE ? OR m.topic LIKE ? OR m.description LIKE ? OR m.original_name LIKE ?)"
        params += [f"%{q}%"] * 4
    sql += " ORDER BY s.name, m.topic, m.title"

    grouped = {}  # {subject: {topic: [materials]}}
    total = 0
    for row in db.execute(sql, params).fetchall():
        grouped.setdefault(row["subject_name"], {}).setdefault(row["topic"], []).append(row)
        total += 1

    subjects = db.execute(
        """SELECT s.id, s.name, COUNT(m.id) AS cnt
           FROM subjects s LEFT JOIN materials m ON m.subject_id = s.id
           GROUP BY s.id ORDER BY s.name"""
    ).fetchall()

    return render_template(
        "student.html", grouped=grouped, subjects=subjects,
        q=q, subject_id=subject_id, total=total,
    )


@app.route("/download/<int:material_id>")
@login_required()
def download(material_id):
    db = get_db()
    material = db.execute("SELECT * FROM materials WHERE id = ?", (material_id,)).fetchone()
    if material is None:
        abort(404)
    try:
        response = storage_send(material)
    except (BotoCoreError, ClientError) as exc:
        app.logger.error("Download failed: %s", exc)
        flash("Could not fetch the file from storage. Please try again.", "error")
        return redirect(url_for("dashboard"))
    db.execute("UPDATE materials SET downloads = downloads + 1 WHERE id = ?", (material_id,))
    db.commit()
    return response


# --------------------------------------------------------------------------
# Error pages
# --------------------------------------------------------------------------
@app.errorhandler(400)
def bad_request(_e):
    return render_template("errors.html", code=400,
                           message="Bad request. Your session may have expired - go back, refresh and try again."), 400


@app.errorhandler(403)
def forbidden(_e):
    return render_template("errors.html", code=403,
                           message="You do not have permission to open this page."), 403


@app.errorhandler(404)
def not_found(_e):
    return render_template("errors.html", code=404, message="That page or file was not found."), 404


@app.errorhandler(413)
def too_large(_e):
    flash(f"File too large. The maximum upload size is {MAX_UPLOAD_MB} MB.", "error")
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
