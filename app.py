import os, json, time, hashlib, secrets, threading, uuid, smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlencode, urlparse
from functools import wraps

from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_from_directory
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
from flask_socketio import SocketIO, emit, join_room
from authlib.integrations.flask_client import OAuth
from db import get_db, init_db

load_dotenv()
BASE_DIR = Path(__file__).resolve().parent

# ===== SINGLE APP - ithu orennam mathi =====
app = Flask(__name__, static_url_path="/static", static_folder="static")

secret_key = os.environ.get("SECRET_KEY") or "local-development-only-change-this"
app.config.update(
    SECRET_KEY=secret_key,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0").lower() in ("1", "true", "yes"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    MAX_CONTENT_LENGTH=17 * 1024 * 1024
)
app.config['UPLOAD_FOLDER'] = os.environ.get('UPLOAD_FOLDER', str(BASE_DIR / 'static' / 'uploads'))
app.config['MAX_IMAGE_BYTES'] = 5 * 1024 * 1024
app.config['MAX_VIDEO_BYTES'] = 16 * 1024 * 1024
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

socketio = SocketIO(app, cors_allowed_origins=None, async_mode="threading", logger=False, engineio_logger=False)
online_users = {}
presence_lock = threading.Lock()

# ===== GOOGLE OAUTH =====
oauth = OAuth(app)
google = oauth.register(
    name='google',
    client_id=os.environ.get("GOOGLE_CLIENT_ID"),
    client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile'}
)

POSTS_FILE = str(BASE_DIR / 'posts.json')
ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'avif'}
ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'mov', 'webm', 'mkv', 'avi'}

def load_posts():
    try:
        with open(POSTS_FILE, encoding="utf-8") as file:
            data = json.load(file)
            return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []

def save_posts(posts):
    temporary = POSTS_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(posts, file, ensure_ascii=False)
    os.replace(temporary, POSTS_FILE)

# ===== HELPERS =====
def initialize_database():
    init_db()
    with get_db() as db:
        user_columns = {row[1] for row in db.execute("PRAGMA table_info(users)").fetchall()}
        optional_user_columns = {
            "full_name": "TEXT NOT NULL DEFAULT ''", "name": "TEXT NOT NULL DEFAULT ''",
            "phone": "TEXT NOT NULL DEFAULT ''", "profile_pic": "TEXT NOT NULL DEFAULT ''",
            "photo": "TEXT NOT NULL DEFAULT ''", "picture": "TEXT NOT NULL DEFAULT ''",
            "bio": "TEXT NOT NULL DEFAULT ''", "youtube_link": "TEXT NOT NULL DEFAULT ''",
            "followers_count": "INTEGER NOT NULL DEFAULT 0"
        }
        for column, definition in optional_user_columns.items():
            if column not in user_columns:
                db.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
        db.execute("""CREATE TABLE IF NOT EXISTS contents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            category TEXT,
            description TEXT,
            link TEXT,
            photo TEXT,
            video TEXT,
            author_name TEXT,
            author_email TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS subscription_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            price REAL,
            duration TEXT NOT NULL DEFAULT 'month',
            description TEXT,
            features TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        plan_columns = {row[1] for row in db.execute("PRAGMA table_info(subscription_plans)").fetchall()}
        if "duration" not in plan_columns:
            db.execute("ALTER TABLE subscription_plans ADD COLUMN duration TEXT NOT NULL DEFAULT 'month'")
        if "active" not in plan_columns:
            db.execute("ALTER TABLE subscription_plans ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        content_columns = {row[1] for row in db.execute("PRAGMA table_info(contents)").fetchall()}
        if "user_id" not in content_columns:
            db.execute("ALTER TABLE contents ADD COLUMN user_id INTEGER")
        db.execute("CREATE INDEX IF NOT EXISTS idx_contents_user ON contents(user_id, id)")

def current_user():
    user_id = session.get("user_id")
    if user_id:
        with get_db() as db:
            row = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row:
                return dict(row)
            session.clear()
            return None
    user_name = session.get("user_name")
    if not user_name:
        return None
    with get_db() as db:
        row = db.execute("SELECT * FROM users WHERE username = ? OR email = ?", (user_name, user_name)).fetchone()
        if not row:
            session.clear()
            return None
        session["user_id"] = row["id"]
        return dict(row)

def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            flash("Please log in to continue.", "info")
            return redirect(url_for("login", next=request.path))
        if not user.get("is_active"):
            session.clear()
            flash("Your account is inactive.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped

def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user or not user.get("is_active"):
            session.clear()
            return redirect(url_for("login"))
        if user.get("role") not in ("admin", "superadmin"):
            flash("Administrator access is required.", "error")
            return redirect(url_for("home"))
        return view(*args, **kwargs)
    return wrapped

def superadmin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user or not user.get("is_active"):
            session.clear()
            return redirect(url_for("login"))
        if user.get("role") != "superadmin":
            flash("Only the Super Admin can perform this action.", "error")
            return redirect(url_for("admin_dashboard"))
        return view(*args, **kwargs)
    return wrapped

def is_superadmin_user():
    user = current_user()
    return bool(user and user.get("role") == "superadmin")

@app.context_processor
def inject_current_user():
    if 'user_id' in session:
        full_name = session.get('user_name', 'User')
        parts = full_name.split(' ', 1)
        return {'current_user': {'first_name': parts[0], 'last_name': parts[1] if len(parts)>1 else '', 'name': full_name, 'picture': session.get('user_pic','')},
                'user_name': full_name, 'user_pic': session.get('user_pic',''), 'logged_in': True}
    return {'current_user': {'first_name': 'Guest', 'last_name': '', 'name': 'Guest', 'picture': ''},
            'user_name': 'Guest', 'user_pic': '', 'logged_in': False}

# ===== GENERAL PAGES =====
@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200

@app.route("/")
def index():
    return redirect(url_for("home"))

@app.route('/home')
def home():
    return render_template("prismlive_home_page.html", logged_in='user_name' in session, user_name=session.get('user_name'), user_pic=session.get('user_pic'))

@app.route("/about")
def about():
    return render_template("prismlive_about_page.html", logged_in='user_name' in session, user_name=session.get('user_name'), user_pic=session.get('user_pic'))

@app.route("/media")
def media():
    return render_template("prismlive_media_page.html")

@app.route('/profile')
@app.route('/prismlive_profile_page.html')
@login_required
def profile():
    user = current_user()
    if not user:
        return redirect(url_for("login"))
    user_id = user["id"]
    email = (user.get("email") or "").lower()
    full_name = (user.get("full_name") or user.get("name") or
                 (str(user.get("first_name") or "") + " " + str(user.get("last_name") or "")).strip() or
                 email.split("@")[0] or "User")
    user.update({"name": full_name, "full_name": full_name,
                 "first_name": user.get("first_name") or full_name.split()[0],
                 "last_name": user.get("last_name") or "",
                 "profile_pic": user.get("profile_pic") or user.get("picture") or user.get("avatar") or "",
                 "bio": user.get("bio") or "Creative Member | PrismLive Creator",
                 "phone": user.get("phone") or "Not added",
                 "initial": full_name[0].upper()})
    with get_db() as db:
        rows = db.execute("""SELECT * FROM contents
            WHERE user_id = ? OR (user_id IS NULL AND lower(coalesce(author_email,'')) = ?)
            ORDER BY id DESC""", (user_id, email)).fetchall()
        contents = [dict(row) for row in rows]
        def get_all(table):
            try:
                return [dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE user_id=?", (user_id,)).fetchall()]
            except Exception:
                return []
        programs, enrollments = get_all("programs"), get_all("enrollments")
        payments, certificates = get_all("payments"), get_all("certificates")
        gallery = get_all("gallery_images")
    posts = load_posts()
    legacy_posts = [p for p in posts if isinstance(p, dict) and (p.get("user_id") is None or str(p.get("user_id")) == str(user_id))]
    photos, videos, user_links = [], [], []
    for item in contents:
        media_path = item.get("photo") or item.get("video") or ""
        if item.get("photo"):
            photos.append({**item, "photo": media_path})
        if item.get("video"):
            videos.append({**item, "video": item["video"]})
        if item.get("link"):
            user_links.append({"title": item.get("title") or "Shared link", "url": item.get("link")})
    for item in legacy_posts:
        kind = (item.get("type") or "image").lower()
        media_path = item.get("photo") or item.get("filename") or item.get("file") or item.get("image") or item.get("image_url") or ""
        if kind == "video":
            videos.append({**item, "video": media_path})
        elif media_path:
            photos.append({**item, "photo": media_path})
        legacy_link = item.get("link") or item.get("url") or ""
        if legacy_link and _valid_external_url(legacy_link):
            user_links.append({"title": item.get("title") or "Shared link", "url": legacy_link})
    for item in gallery:
        media_path = item.get("image_url") or item.get("url") or ""
        if media_path:
            photos.append({"photo": media_path, "title": "Gallery photo"})
    user["gallery_images"] = [p["photo"] for p in photos]
    return render_template("prismlive_profile_page.html", user=user, posts=contents + legacy_posts,
                           videos=videos, photos=photos, user_photos=photos, user_links=user_links,
                           programs=programs, enrollments=enrollments, payments=payments, certificates=certificates)

@app.route('/edit-profile', methods=['GET', 'POST'])
@app.route('/profile/edit', methods=['GET', 'POST'])
@app.route('/prismlive_profile_edit_page.html', methods=['GET', 'POST'])
@login_required
def edit_profile():
    user = current_user()
    if request.method == 'POST':
        supplied_name = request.form.get('name', '').strip()[:160]
        first_name = request.form.get('first_name', '').strip()[:80]
        last_name = request.form.get('last_name', '').strip()[:80]
        if supplied_name:
            parts = supplied_name.split(' ', 1)
            first_name = parts[0]
            last_name = parts[1] if len(parts) > 1 else ''
        full_name = (first_name + ' ' + last_name).strip()
        phone = request.form.get('phone', '').strip()[:40]
        bio = request.form.get('bio', '').strip()[:500]
        profile_pic = user.get('profile_pic') or ''
        file = request.files.get('profile_pic')
        if file and file.filename:
            try:
                saved_path, media_type = _save_uploaded_media(file)
                if media_type != 'image':
                    raise ValueError('Profile photo must be an image.')
                profile_pic = saved_path
            except ValueError as exc:
                flash(str(exc), 'error')
                return redirect(url_for('edit_profile'))
        if not full_name:
            flash('Please enter your name.', 'error')
            return redirect(url_for('edit_profile'))
        with get_db() as db:
            db.execute("""UPDATE users SET first_name=?, last_name=?, full_name=?, name=?, phone=?, bio=?, profile_pic=?
                         WHERE id=?""",
                       (first_name, last_name, full_name, full_name, phone, bio, profile_pic, user['id']))
        session['user_name'] = full_name
        session['user_pic'] = profile_pic
        flash('Profile updated successfully.', 'success')
        return redirect(url_for('profile'))
    user['name'] = user.get('full_name') or user.get('name') or ' '.join(filter(None, [user.get('first_name'), user.get('last_name')]))
    user['bio'] = user.get('bio') or ''
    user['phone'] = user.get('phone') or ''
    return render_template('prismlive_profile_edit_page.html', user=user)

def _save_uploaded_media(upload):
    if not upload or not upload.filename:
        return "", ""
    safe_name = secure_filename(upload.filename)
    if not safe_name or "." not in safe_name:
        raise ValueError("Choose a valid image or video file.")
    extension = safe_name.rsplit(".", 1)[1].lower()
    if extension in ALLOWED_IMAGE_EXTENSIONS:
        media_type, limit = "image", app.config["MAX_IMAGE_BYTES"]
    elif extension in ALLOWED_VIDEO_EXTENSIONS:
        media_type, limit = "video", app.config["MAX_VIDEO_BYTES"]
    else:
        raise ValueError("Unsupported file type. Use JPG, PNG, WEBP, GIF, AVIF or MP4, MOV, WEBM, MKV, AVI.")
    upload.stream.seek(0, os.SEEK_END)
    size = upload.stream.tell()
    upload.stream.seek(0)
    if size <= 0 or size > limit:
        raise ValueError(f"File is empty or too large (maximum {limit // (1024 * 1024)} MB).")
    filename = f"{int(time.time())}_{uuid.uuid4().hex[:12]}_{safe_name}"
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)
    upload.save(Path(app.config["UPLOAD_FOLDER"]) / filename)
    return f"/uploads/{filename}", media_type

def _valid_external_url(value):
    if not value:
        return True
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)

@app.route("/add-content", methods=["GET", "POST"])
@login_required
def add_content():
    if request.method == "POST":
        title = request.form.get("title", "").strip()[:180]
        description = request.form.get("description", "").strip()[:10000]
        link = request.form.get("link", "").strip()[:2048]
        image_url = request.form.get("image_url", "").strip()[:2048]
        category = request.form.get("category", "Other").strip()[:80] or "Other"
        media_file = request.files.get("media") or request.files.get("photo") or request.files.get("file")
        quick_photo = bool(media_file and media_file.filename and not title and not description and not link and not image_url)
        if not quick_photo and not title:
            flash("Please enter a content title.", "error")
            return redirect(url_for("add_content"))
        if link and not _valid_external_url(link):
            flash("Please enter a valid link beginning with https:// or http://.", "error")
            return redirect(url_for("add_content"))
        if image_url and not _valid_external_url(image_url):
            flash("Please enter a valid image URL beginning with https:// or http://.", "error")
            return redirect(url_for("add_content"))
        photo_path, video_path = image_url, ""
        try:
            if media_file and media_file.filename:
                uploaded_path, media_type = _save_uploaded_media(media_file)
                if media_type == "image":
                    photo_path, video_path = uploaded_path, ""
                else:
                    video_path, photo_path = uploaded_path, ""
            if not (title or description or link or photo_path or video_path):
                flash("Add a photo, video, link, or content details before publishing.", "error")
                return redirect(url_for("add_content"))
            user = current_user()
            author_name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or session.get("user_name", "User")
            with get_db() as db:
                db.execute("""INSERT INTO contents
                    (title, category, description, link, photo, video, author_name, author_email, user_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (title or "Photo", category, description, link, photo_path, video_path,
                     author_name, user.get("email", ""), user["id"]))
            flash("Your content has been published successfully.", "success")
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("add_content"))
        return redirect(url_for("profile"))
    return render_template("prismlive_edit_add_content_page.html")

@app.route('/upload', methods=['POST'])
@login_required
def upload():
    upload_file = request.files.get('file') or request.files.get('photo') or request.files.get('media')
    if not upload_file or not upload_file.filename:
        return jsonify({"error": "Choose a file to upload."}), 400
    try:
        media_url, media_type = _save_uploaded_media(upload_file)
        user = current_user()
        with get_db() as db:
            db.execute("""INSERT INTO contents
                (title, category, description, link, photo, video, author_name, author_email, user_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("Photo" if media_type == "image" else "Video", "Other", "", "",
                 media_url if media_type == "image" else "", media_url if media_type == "video" else "",
                 session.get("user_name", "User"), user.get("email", ""), user["id"]))
        return jsonify({"success": True, "url": media_url, "type": media_type}), 201
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

# ===== MERGED API - 2nd file il ninnu eduthathu, DB + posts.json use cheyyunnu =====
@app.get("/api/photos")
@login_required
def api_get_photos():
    user = current_user()
    with get_db() as db:
        rows = db.execute("SELECT id, title, photo FROM contents WHERE user_id=? AND photo!='' AND photo IS NOT NULL ORDER BY id DESC", (user["id"],)).fetchall()
    photos = [{"id": r["id"], "photo": r["photo"], "url": r["photo"], "title": r["title"]} for r in rows]
    for p in load_posts():
        if isinstance(p, dict) and str(p.get("user_id")) == str(user["id"]) and p.get("photo"):
            photos.append({"id": p.get("id"), "photo": p["photo"], "url": p["photo"], "title": p.get("title")})
    return jsonify(photos)

@app.post("/api/photos")
@login_required
def api_upload_photo():
    upload_file = request.files.get('photo') or request.files.get('file') or request.files.get('media')
    if not upload_file or not upload_file.filename:
        return jsonify({"error": "No file"}), 400
    try:
        media_url, media_type = _save_uploaded_media(upload_file)
        user = current_user()
        with get_db() as db:
            cur = db.execute("""INSERT INTO contents (title, category, description, link, photo, video, author_name, author_email, user_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("Photo", "Other", "", "", media_url if media_type=="image" else "", media_url if media_type=="video" else "",
                 session.get("user_name","User"), user.get("email",""), user["id"]))
            new_id = cur.lastrowid
        return jsonify({"id": new_id, "photo": media_url, "url": media_url, "success": True}), 201
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

@app.delete("/api/photos/<photo_id>")
@login_required
def api_delete_photo_by_id(photo_id):
    user = current_user()
    with get_db() as db:
        db.execute("DELETE FROM contents WHERE id=? AND user_id=?", (photo_id, user["id"]))
    posts = [p for p in load_posts() if str(p.get("id")) != str(photo_id)]
    save_posts(posts)
    return jsonify({"success": True})

@app.get("/api/links")
@login_required
def api_get_links():
    user = current_user()
    with get_db() as db:
        rows = db.execute("SELECT id, title, link FROM contents WHERE user_id=? AND link!='' AND link IS NOT NULL ORDER BY id DESC", (user["id"],)).fetchall()
    return jsonify([{"id": r["id"], "title": r["title"] or "Shared link", "url": r["link"]} for r in rows])

@app.post("/api/links")
@login_required
def api_add_link():
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()[:180]
    url = (body.get("url") or body.get("link") or "").strip()[:2048]
    if not url or not _valid_external_url(url):
        return jsonify({"error": "Enter a valid link beginning with https://"}), 400
    user = current_user()
    with get_db() as db:
        cur = db.execute("""INSERT INTO contents (title, category, description, link, photo, video, author_name, author_email, user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (title or "Shared link", "Other", "", url, "", "",
             session.get("user_name","User"), user.get("email",""), user["id"]))
        new_id = cur.lastrowid
    return jsonify({"id": new_id, "title": title or "Shared link", "url": url, "success": True}), 201

@app.delete("/api/links/<link_id>")
@login_required
def api_delete_link_by_id(link_id):
    user = current_user()
    with get_db() as db:
        db.execute("DELETE FROM contents WHERE id=? AND user_id=?", (link_id, user["id"]))
    return jsonify({"success": True})

# ===== GOOGLE LOGIN =====
@app.route('/login/google')
def login_google():
    if not os.environ.get("GOOGLE_CLIENT_ID") or not os.environ.get("GOOGLE_CLIENT_SECRET"):
        flash("Google sign-in is not configured yet. Please use email and password.", "info")
        return redirect(url_for("login"))
    redirect_uri = url_for('google_callback', _external=True)
    return google.authorize_redirect(redirect_uri)

@app.route('/login/google/callback')
def google_callback():
    token = google.authorize_access_token()
    google_user = token.get('userinfo') or {}
    google_email = google_user.get('email')
    google_photo = google_user.get('picture', '')
    google_name = google_user.get('name', '')
    parts = google_name.split(' ', 1)
    google_first = parts[0] if parts else ''
    google_last = parts[1] if len(parts)>1 else ''
    with get_db() as db:
        row = db.execute('SELECT * FROM users WHERE email = ?', (google_email,)).fetchone()
        if not row:
            cur = db.execute('INSERT INTO users (first_name, last_name, email, password_hash, profile_pic, interest) VALUES (?,?,?,?,?,?)',
                (google_first, google_last, google_email, '', google_photo, 'Creative Member'))
            db.commit()
            user_id = cur.lastrowid
            user_pic = google_photo
        else:
            user_id = row['id']
            user_pic = row['profile_pic']
            if not user_pic:
                db.execute('UPDATE users SET profile_pic = ? WHERE id = ?', (google_photo, user_id))
                db.commit()
                user_pic = google_photo
    session['user_id'] = user_id
    session['user_name'] = f"{google_first} {google_last}".strip()
    session['user_email'] = google_email
    session['user_pic'] = user_pic
    session.permanent = True
    return redirect(url_for('home'))

# ===== REGISTER / LOGIN / LOGOUT / FORGOT =====
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        first_name = request.form.get("first_name", "").strip()[:80]
        last_name = request.form.get("last_name", "").strip()[:80]
        email = request.form.get("email", "").strip().lower()[:254]
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        interest = request.form.get("interest", "").strip()[:100]
        terms = request.form.get("terms")
        if not all([first_name, last_name, email, password]):
            flash("Please fill in all required fields.", "error"); return redirect(url_for("register"))
        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "error"); return redirect(url_for("register"))
        if password != confirm_password:
            flash("Passwords do not match.", "error"); return redirect(url_for("register"))
        if not interest:
            flash("Please select your interest.", "error"); return redirect(url_for("register"))
        if "@" not in email or "." not in email.rsplit("@",1)[-1]:
            flash("Enter a valid email address.", "error"); return redirect(url_for("register"))
        if not terms:
            flash("Please accept the terms.", "error"); return redirect(url_for("register"))
        try:
            with get_db() as db:
                db.execute("INSERT INTO users (first_name, last_name, email, interest, password_hash) VALUES (?, ?, ?, ?, ?)",
                    (first_name, last_name, email, interest, generate_password_hash(password)))
            flash("Registration successful. Please log in.", "success")
            return redirect(url_for("login"))
        except Exception:
            flash("An account with this email already exists.", "error"); return redirect(url_for("register"))
    return render_template("prismlive_register_page.html")

@app.context_processor
def inject_super_admin():
    db = get_db()
    admin = db.execute(
        "SELECT username, profile_pic FROM users WHERE role='superadmin' LIMIT 1"
    ).fetchone()
    return dict(super_admin=admin)

@app.route('/admin/profile', methods=['GET', 'POST'])
def admin_profile():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    db = get_db()
    admin = db.execute("SELECT * FROM users WHERE id=?", (session['user_id'],)).fetchone()
    
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        file = request.files.get('profile_pic')
        profile_pic = admin['profile_pic']
        
        if file and file.filename:
            saved_path, media_type = _save_uploaded_media(file)
            # saved_path il uploads/ undenkil athu kalayu, filename mathram edukku
            profile_pic = saved_path.split('/')[-1]
        
        db.execute("UPDATE users SET username=?, profile_pic=? WHERE id=?",
                   (username, profile_pic, session['user_id']))
        db.commit()
        session['username'] = username
        session['user_pic'] = profile_pic
        flash('Super Admin profile updated!', 'success')
        return redirect(url_for('admin_profile'))
    
    return render_template('admin_dashboard.html', admin=admin)

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with get_db() as db:
            user = db.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
        if user and user["is_active"] and check_password_hash(user["password_hash"], password):
            session.clear(); session.permanent = True; session["user_id"] = user["id"]
            u = dict(user)
            full_name = ((u.get('first_name') or '').strip() + " " + (u.get('last_name') or '').strip()).strip()
            if not full_name:
                full_name = u.get('full_name') or u.get('name') or email.split('@')[0]
            session['user_name'] = full_name
            session['user_pic'] = u.get('profile_pic') or u.get('photo') or ''
            # Save user role in session for admin access check
            session['role'] = user['role']
            if user["role"] in ("admin", "superadmin"):
                return redirect(url_for("admin_dashboard"))
            target = request.args.get("next", "")
            if target.startswith("/") and not target.startswith("//"):
                parsed = urlparse(target)
                if not parsed.scheme and not parsed.netloc:
                    return redirect(target)
            return redirect(url_for("home"))
        flash("Invalid email or password.", "error")
        return redirect(url_for("login"))
    return render_template("prismlive_login_page.html")

@app.route("/logout", methods=["POST", "GET"])
def logout():
    session.clear()
    flash("You have been logged out successfully.", "info")
    return redirect(url_for("home"))

@app.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:120]
        email = request.form.get("email", "").strip().lower()[:254]
        subject = request.form.get("subject", "").strip()[:200]
        message = request.form.get("message", "").strip()[:5000]
        if not all([name, email, subject, message]):
            flash("Please complete all required fields.", "error"); return redirect(url_for("contact"))
        if "@" not in email:
            flash("Enter a valid email address.", "error"); return redirect(url_for("contact"))
        with get_db() as db:
            db.execute("INSERT INTO contact_messages (name, email, subject, message) VALUES (?, ?, ?, ?)", (name, email, subject, message))
        flash("Your message has been submitted.", "success"); return redirect(url_for("contact"))
    return render_template("prismlive_contact_page.html")

def _send_password_reset_email(recipient, reset_url):
    host = os.environ.get("MAIL_SERVER", "").strip()
    username = os.environ.get("MAIL_USERNAME", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "")
    sender = os.environ.get("MAIL_DEFAULT_SENDER", username).strip()
    if not all((host, username, password, sender)):
        raise RuntimeError("Password reset email is not configured. Set MAIL_SERVER, MAIL_USERNAME, MAIL_PASSWORD and MAIL_DEFAULT_SENDER.")
    message = EmailMessage()
    message["Subject"] = "Reset your PrismLive password"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(f"Use this secure link to reset your PrismLive password. It expires in 30 minutes:\n\n{reset_url}\n\nIf you did not request this, ignore this email.")
    port = int(os.environ.get("MAIL_PORT", "587"))
    use_ssl = os.environ.get("MAIL_USE_SSL", "0").lower() in ("1", "true", "yes")
    use_tls = os.environ.get("MAIL_USE_TLS", "1").lower() in ("1", "true", "yes")
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=20) as server:
            server.login(username, password)
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=20) as server:
            if use_tls:
                server.starttls()
            server.login(username, password)
            server.send_message(message)

@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()[:254]
        if not email or "@" not in email:
            flash("Enter a valid email address.", "error")
            return redirect(url_for("forgot_password"))
        with get_db() as db:
            user = db.execute("SELECT id, email FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
            if user:
                token = secrets.token_urlsafe(32)
                token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
                expires_at = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
                db.execute("DELETE FROM password_reset_tokens WHERE user_id = ?", (user["id"],))
                db.execute("INSERT INTO password_reset_tokens (user_id, token_hash, expires_at) VALUES (?, ?, ?)",
                           (user["id"], token_hash, expires_at))
                reset_url = url_for("reset_password", token=token, _external=True)
            else:
                reset_url = None
        if reset_url:
            try:
                _send_password_reset_email(email, reset_url)
            except Exception:
                app.logger.exception("Password reset email could not be sent")
                flash("We could not send the reset email. Please check the mail settings and try again.", "error")
                return redirect(url_for("forgot_password"))
        flash("If that email is registered, a password reset link has been sent.", "success")
        return redirect(url_for("login"))
    return render_template("prismlive_forgot_password_page.html")

@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with get_db() as db:
        record = db.execute("""SELECT id, user_id, expires_at FROM password_reset_tokens
            WHERE token_hash = ?""", (token_hash,)).fetchone()
    if not record:
        flash("This password reset link is invalid or has already been used.", "error")
        return redirect(url_for("forgot_password"))
    try:
        expires = datetime.fromisoformat(record["expires_at"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        expires = datetime.min.replace(tzinfo=timezone.utc)
    if expires <= datetime.now(timezone.utc):
        with get_db() as db:
            db.execute("DELETE FROM password_reset_tokens WHERE id = ?", (record["id"],))
        flash("This password reset link has expired. Request a new one.", "error")
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        else:
            with get_db() as db:
                db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                           (generate_password_hash(password), record["user_id"]))
                db.execute("DELETE FROM password_reset_tokens WHERE user_id = ?", (record["user_id"],))
            flash("Your password has been reset. Please sign in.", "success")
            return redirect(url_for("login"))
    return render_template("prismlive_reset_password_page.html", token=token)

# ===== SUBSCRIPTION / PAYMENT =====
@app.get("/subscription")
@login_required
def subscription():
    with get_db() as db:
        plans = db.execute("SELECT id, name, price, duration, description, features FROM subscription_plans WHERE active = 1 ORDER BY id").fetchall()
    return render_template("prismlive_subscription_page.html", plans=plans, is_admin=is_superadmin_user())

@app.get("/admin/subscriptions")
@superadmin_required
def admin_subscriptions():
    with get_db() as db:
        plans = db.execute("SELECT id, name, price, duration, description, features, active FROM subscription_plans ORDER BY id").fetchall()
    return render_template("prismlive_admin_subscription_page.html", plans=plans)

@app.post("/admin/subscriptions/edit/<int:plan_id>")
@superadmin_required
def edit_subscription(plan_id):
    name = request.form.get("name", "").strip()[:80]
    description = request.form.get("description", "").strip()[:500]
    features = request.form.get("features", "").strip()[:3000]
    duration = request.form.get("duration", "").strip()
    active = request.form.get("active", "1").strip()
    try:
        price = float(request.form.get("price", ""))
        if not (0.01 <= price <= 1000000): raise ValueError
    except (ValueError, TypeError):
        flash("Enter a valid subscription price.", "error"); return redirect(url_for("admin_subscriptions"))
    if not name or not description or not features:
        flash("Complete all subscription fields.", "error"); return redirect(url_for("admin_subscriptions"))
    if duration not in ("month", "year") or active not in ("0", "1"):
        flash("Invalid subscription duration or status.", "error"); return redirect(url_for("admin_subscriptions"))
    with get_db() as db:
        cursor = db.execute("UPDATE subscription_plans SET name=?, price=?, duration=?, description=?, features=?, active=? WHERE id=?", (name, price, duration, description, features, int(active), plan_id))
    if cursor.rowcount == 0:
        flash("Subscription plan not found.", "error")
    else:
        flash("Subscription updated successfully.", "success")
    return redirect(url_for("admin_subscriptions"))

@app.post("/subscription/select/<int:plan_id>")
@login_required
def select_subscription(plan_id):
    with get_db() as db:
        plan = db.execute("SELECT id, name, price, duration FROM subscription_plans WHERE id = ? AND active = 1", (plan_id,)).fetchone()
    if not plan:
        flash("Subscription plan is unavailable.", "error"); return redirect(url_for("subscription"))
    session["selected_plan_id"] = plan["id"]
    return redirect(url_for("payment", plan_id=plan["id"]))

@app.route("/payment", methods=["GET", "POST"])
@login_required
def payment():
    upi_id = os.environ.get("UPI_ID", "").strip()
    payee = os.environ.get("UPI_PAYEE_NAME", "PrismLive").strip()
    upi_link = ""
    plan_id = request.form.get("plan_id") if request.method == "POST" else request.args.get("plan_id")
    try:
        plan_id = int(plan_id)
    except (TypeError, ValueError):
        flash("Please select a valid subscription.", "error"); return redirect(url_for("subscription"))
    with get_db() as db:
        plan = db.execute("SELECT id, name, price FROM subscription_plans WHERE id = ? AND active = 1", (plan_id,)).fetchone()
    if not plan:
        flash("Subscription plan is unavailable.", "error"); return redirect(url_for("subscription"))
    amount = f"{float(plan['price']):.2f}"
    if request.method == "POST":
        if not upi_id or "@" not in upi_id:
            flash("UPI payment is not configured.", "error")
        else:
            upi_link = "upi://pay?" + urlencode({"pa": upi_id, "pn": payee, "am": amount, "cu": "INR", "tn": f"PrismLive {plan['name']} subscription"})
    return render_template("prismlive_payment_page.html", upi_id=upi_id, payee=payee, amount=amount, upi_link=upi_link, plan=plan)

# ===== CHAT + ADMIN + SOCKET =====
@app.route("/chat")
@login_required
def chat():
    user_id = session["user_id"]
    with get_db() as db:
        users = db.execute("SELECT id, first_name, last_name, email FROM users WHERE id != ? AND is_active = 1 ORDER BY first_name, last_name", (user_id,)).fetchall()
    return render_template("prismlive_chat_page.html", users=[dict(u) for u in users], my_user_id=user_id)

@app.get("/api/users")
@login_required
def api_users():
    user_id = session["user_id"]
    with get_db() as db:
        users = db.execute("SELECT id, first_name, last_name, email FROM users WHERE id != ? AND is_active = 1 ORDER BY first_name, last_name", (user_id,)).fetchall()
    with presence_lock:
        online_ids = set(online_users.keys())
    return jsonify([dict(u, online=(u["id"] in online_ids)) for u in users])

@app.get("/api/messages/<int:recipient_id>")
@login_required
def api_messages(recipient_id):
    user_id = session["user_id"]
    with get_db() as db:
        recipient = db.execute("SELECT id FROM users WHERE id = ? AND is_active = 1", (recipient_id,)).fetchone()
        if not recipient or recipient_id == user_id:
            return jsonify({"error": "User not found"}), 404
        rows = db.execute("""SELECT m.id, m.sender_id, m.recipient_id, m.message, m.created_at,
            u.first_name || ' ' || u.last_name AS sender_name FROM chat_messages m JOIN users u ON u.id = m.sender_id
            WHERE (m.sender_id = ? AND m.recipient_id = ?) OR (m.sender_id = ? AND m.recipient_id = ?) ORDER BY m.id ASC LIMIT 500""",
            (user_id, recipient_id, recipient_id, user_id)).fetchall()
    return jsonify([dict(r) for r in rows])

@app.get("/admin")
@admin_required
def admin_dashboard():
    user = current_user()
    with get_db() as db:
        stats = {"users": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                 "admins": db.execute("SELECT COUNT(*) FROM users WHERE role IN ('admin','superadmin')").fetchone()[0],
                 "messages": db.execute("SELECT COUNT(*) FROM contact_messages").fetchone()[0],
                 "pending": db.execute("SELECT COUNT(*) FROM admin_change_requests WHERE status = 'pending'").fetchone()[0]}
        requests_rows = db.execute("""SELECT r.*, u.first_name || ' ' || u.last_name AS requester_name,
            reviewer.first_name || ' ' || reviewer.last_name AS reviewer_name FROM admin_change_requests r
            JOIN users u ON u.id = r.requested_by LEFT JOIN users reviewer ON reviewer.id = r.reviewed_by
            ORDER BY CASE r.status WHEN 'pending' THEN 0 ELSE 1 END, r.id DESC LIMIT 100""").fetchall()
        if user["role"] == "superadmin":
            users_rows = db.execute("SELECT id, first_name, last_name, email, role, is_active, created_at FROM users ORDER BY id DESC LIMIT 200").fetchall()
            contact_rows = db.execute("SELECT id, name, email, subject, message, created_at FROM contact_messages ORDER BY id DESC LIMIT 100").fetchall()
        else:
            users_rows = []; contact_rows = []
    return render_template("admin_dashboard.html", user=user, stats=stats,
        change_requests=[dict(r) for r in requests_rows], users=[dict(r) for r in users_rows], contacts=[dict(r) for r in contact_rows])

@app.post("/admin/request-change")
@admin_required
def admin_request_change():
    title = request.form.get("title", "").strip()[:160]
    details = request.form.get("details", "").strip()[:5000]
    if not title or not details:
        flash("Enter a title and details.", "error"); return redirect(url_for("admin_dashboard"))
    with get_db() as db:
        db.execute("INSERT INTO admin_change_requests (requested_by, title, details) VALUES (?, ?, ?)", (session["user_id"], title, details))
    flash("Change request submitted for Super Admin review.", "success"); return redirect(url_for("admin_dashboard"))

@app.post("/admin/requests/<int:request_id>/decision")
@superadmin_required
def admin_decide_request(request_id):
    decision = request.form.get("decision", "").strip().lower()
    note = request.form.get("reviewer_note", "").strip()[:1000]
    if decision not in ("approved", "rejected"):
        flash("Invalid decision.", "error"); return redirect(url_for("admin_dashboard"))
    with get_db() as db:
        row = db.execute("SELECT id, status FROM admin_change_requests WHERE id = ?", (request_id,)).fetchone()
        if not row: flash("Request not found.", "error")
        elif row["status"] != "pending": flash("This request has already been reviewed.", "info")
        else:
            db.execute("UPDATE admin_change_requests SET status = ?, reviewed_by = ?, reviewer_note = ?, reviewed_at = CURRENT_TIMESTAMP WHERE id = ?", (decision, session["user_id"], note, request_id))
            flash(f"Request marked {decision}.", "success")
    return redirect(url_for("admin_dashboard"))

@app.post("/admin/users/<int:target_id>/role")
@superadmin_required
def admin_set_user_role(target_id):
    role = request.form.get("role", "user").strip().lower()
    if role not in ("user", "admin"):
        flash("Invalid role.", "error"); return redirect(url_for("admin_dashboard"))
    if target_id == session.get("user_id"):
        flash("You cannot change your own role.", "error"); return redirect(url_for("admin_dashboard"))
    with get_db() as db:
        target = db.execute("SELECT id, role FROM users WHERE id = ?", (target_id,)).fetchone()
        if not target: flash("User not found.", "error")
        elif target["role"] == "superadmin": flash("Super Admin role cannot be changed here.", "error")
        else:
            db.execute("UPDATE users SET role = ? WHERE id = ?", (role, target_id)); flash("User role updated.", "success")
    return redirect(url_for("admin_dashboard"))

@app.post("/admin/users/<int:target_id>/active")
@superadmin_required
def admin_set_user_active(target_id):
    active = 1 if request.form.get("active") == "1" else 0
    if target_id == session.get("user_id"):
        flash("You cannot deactivate your own account.", "error"); return redirect(url_for("admin_dashboard"))
    with get_db() as db:
        target = db.execute("SELECT id, role FROM users WHERE id = ?", (target_id,)).fetchone()
        if not target: flash("User not found.", "error")
        elif target["role"] == "superadmin": flash("Super Admin cannot be deactivated here.", "error")
        else:
            db.execute("UPDATE users SET is_active = ? WHERE id = ?", (active, target_id)); flash("Account status updated.", "success")
    return redirect(url_for("admin_dashboard"))

@app.get("/uploads/<path:filename>")
def uploaded_media(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)

@app.get("/images/<path:filename>")
def legacy_images(filename):
    return send_from_directory(BASE_DIR / "static" / "images", filename)

PAGE_MAP = {"index.html": "home", "prismlive_home_page.html": "home", "prismlive_login_page.html": "login",
    "prismlive_register_page.html": "register", "prismlive_chat_page.html": "chat",
    "prismlive_forgot_password_page.html": "forgot_password",
    "prismlive_contact_page.html": "contact", "prismlive_payment_page.html": "payment"}

@app.get("/<path:page>.html")
def legacy_page(page):
    filename = page + ".html"
    endpoint = PAGE_MAP.get(filename)
    if endpoint:
        return redirect(url_for(endpoint))
    candidate = BASE_DIR / "templates" / filename
    if candidate.is_file() and filename.startswith("prismlive_"):
        return render_template(filename)
    return render_template("404.html"), 404

# ===== MERGED DELETE - orennam mathi, randu version um support cheyyum =====
@app.route('/delete-photo', methods=['POST'])
@login_required
def delete_photo():
    req = request.get_json(silent=True) or {}
    photo_to_delete = req.get('photo') or req.get('url')
    photo_id = req.get('id')
    user = current_user()
    with get_db() as db:
        if photo_id:
            try:
                db.execute("DELETE FROM contents WHERE id=? AND user_id=?", (photo_id, user["id"]))
            except Exception:
                pass
        elif photo_to_delete:
            db.execute("DELETE FROM contents WHERE photo=? AND user_id=?", (photo_to_delete, user["id"]))
    posts = load_posts()
    posts = [p for p in posts if p.get('photo') != photo_to_delete and str(p.get('id')) != str(photo_id)]
    save_posts(posts)
    if photo_to_delete:
        try:
            file_path = Path('static') / str(photo_to_delete).lstrip('/')
            if file_path.exists():
                file_path.unlink()
        except Exception:
            pass
    return jsonify({'success': True})

@app.route('/delete-link', methods=['POST'])
@login_required
def delete_link():
    req = request.get_json(silent=True) or {}
    url_to_delete = req.get('url') or req.get('link')
    link_id = req.get('id')
    user = current_user()
    with get_db() as db:
        if link_id:
            db.execute("DELETE FROM contents WHERE id=? AND user_id=?", (link_id, user["id"]))
        elif url_to_delete:
            db.execute("DELETE FROM contents WHERE link=? AND user_id=?", (url_to_delete, user["id"]))
    return jsonify({'success': True})

@socketio.on("connect")
def socket_connect(auth=None):
    user = current_user()
    if not user or not user.get("is_active"):
        return False
    user_id = user["id"]
    sid = request.sid
    with presence_lock:
        first = user_id not in online_users
        online_users.setdefault(user_id, set()).add(sid)
    join_room(f"user_{user_id}")
    if first:
        socketio.emit("presence_update", {"user_id": user_id, "online": True})

@socketio.on("disconnect")
def socket_disconnect(reason=None):
    user_id = session.get("user_id")
    if not user_id: return
    sid = request.sid
    with presence_lock:
        conns = online_users.get(user_id)
        if conns:
            conns.discard(sid)
            if not conns:
                online_users.pop(user_id, None)
                socketio.emit("presence_update", {"user_id": user_id, "online": False})

@socketio.on("send_message")
def socket_send_message(data):
    user = current_user()
    if not user or not user.get("is_active"):
        emit("chat_error", {"message": "Please log in again."}); return
    if not isinstance(data, dict):
        emit("chat_error", {"message": "Invalid message."}); return
    user_id = user["id"]
    try: recipient_id = int(data.get("recipient_id", 0))
    except: recipient_id = 0
    message = str(data.get("message", "")).strip()
    if not message or len(message) > 2000 or recipient_id == user_id:
        emit("chat_error", {"message": "Select a user and enter a message under 2,000 characters."}); return
    with get_db() as db:
        recipient = db.execute("SELECT id FROM users WHERE id = ? AND is_active = 1", (recipient_id,)).fetchone()
        if not recipient:
            emit("chat_error", {"message": "Recipient not found."}); return
        cursor = db.execute("INSERT INTO chat_messages (sender_id, recipient_id, message) VALUES (?, ?, ?)", (user_id, recipient_id, message))
        message_id = cursor.lastrowid
        saved = db.execute("SELECT created_at FROM chat_messages WHERE id = ?", (message_id,)).fetchone()
    payload = {"id": message_id, "sender_id": user_id, "recipient_id": recipient_id, "message": message,
               "created_at": saved["created_at"], "sender_name": f"{user['first_name']} {user['last_name']}"}
    socketio.emit("new_message", payload, room=f"user_{recipient_id}")
    emit("new_message", payload)

# ===== AI CHAT =====
@app.post("/api/ai-chat")
def ai_chat_api():
    import requests
    payload = request.get_json(silent=True) or {}
    message = str(payload.get("message", "")).strip()
    if not message:
        return jsonify({"error": "Enter a message."}), 400
    if len(message) > 4000:
        return jsonify({"error": "Message is too long (maximum 4,000 characters)."}), 400
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    try:
        if gemini_key:
            model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
            response = requests.post(endpoint, json={"system_instruction": {"parts": [{"text": "You are Prism AI, a helpful and friendly assistant on PrismLive."}]},
                "contents": [{"role": "user", "parts": [{"text": message}]}],
                "generationConfig": {"temperature": 0.7, "maxOutputTokens": 1000}}, timeout=30)
            data = response.json()
            if response.status_code != 200:
                app.logger.warning("Gemini API returned HTTP %s", response.status_code)
                return jsonify({"error": "AI failed. Please try again."}), 502
            reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        elif groq_key:
            response = requests.post("https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                json={"model": os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant"),
                      "messages": [{"role": "system", "content": "You are Prism AI, a friendly assistant on PrismLive."},
                                   {"role": "user", "content": message}],
                      "temperature": 0.7, "max_tokens": 1000}, timeout=30)
            data = response.json()
            if response.status_code != 200:
                app.logger.warning("Groq API returned HTTP %s", response.status_code)
                return jsonify({"error": "AI failed. Please try again."}), 502
            reply = data["choices"][0]["message"]["content"].strip()
        else:
            return jsonify({"error": "AI assistant is not configured."}), 503
        return jsonify({"reply": reply})
    except (KeyError, IndexError, TypeError, ValueError, requests.RequestException):
        app.logger.exception("AI chat request failed")
        return jsonify({"error": "AI failed. Please try again."}), 502
 
initialize_database()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    socketio.run(app, host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1", allow_unsafe_werkzeug=True)