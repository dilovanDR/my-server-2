# Team Tasks — Cloud-ready Flask App (multi-user)
# -------------------------------------------------------------
# This version is ready to deploy to a cloud host so *anyone* can use it  
# without tunnels or being on the same Wi‑Fi. It supports:
#   • Public read access
#   • Optional write protection via ADMIN_KEY (a simple PIN)
#   • SQLite locally, PostgreSQL in the cloud (DATABASE_URL)
#   • One-file app with a built-in web UI
#
# Files to create (copy from this header):
# -------------------------------------------------------------
# requirements.txt
#   Flask==3.0.3
#   Flask-SQLAlchemy==3.1.1
#   SQLAlchemy==2.0.31
#   gunicorn==22.0.0
#   psycopg2-binary==2.9.9
#
# render.yaml  (OPTION: for Render.com one-click deploy)
#   services:
#     - type: web
#       name: team-tasks
#       env: python
#       buildCommand: pip install -r requirements.txt
#       startCommand: gunicorn app:app --workers=2 --bind=0.0.0.0:$PORT
#       plan: free
#       envVars:
#         - key: ADMIN_KEY
#           sync: false  # set this securely in Render dashboard
#         - key: DATABASE_URL
#           sync: false  # Render sets this automatically when you add a Postgres add-on
#
# (Railway/Fly/Heroku work similarly; use DATABASE_URL and PORT.)
# -------------------------------------------------------------
# Local quick start (Windows)
#   pip install -r requirements.txt
#   python app.py
#   → open http://127.0.0.1:5000
#
# Cloud quick start (Render.com)
#   1) Put app.py and requirements.txt in a GitHub repo
#   2) Add render.yaml (above) to the repo (optional, but nice)
#   3) On render.com → New → Web Service → Connect your repo
#   4) Build command: pip install -r requirements.txt
#      Start command: gunicorn app:app --workers=2 --bind=0.0.0.0:$PORT
#   5) Add a Postgres add-on → Render sets DATABASE_URL
#   6) Set ENV var ADMIN_KEY to a PIN you choose (e.g., 2468)
#   7) Deploy → Share the public URL with your team
#
# In the UI, click the 🔑 icon to enter your ADMIN_KEY once. Without it, users
# can read but cannot add/complete/delete tasks.
# -------------------------------------------------------------

from __future__ import annotations

import argparse
import os
import sys
import socket
import threading
import webbrowser
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, request, render_template_string
from flask_sqlalchemy import SQLAlchemy

# ---------------------- App & DB setup ----------------------

def _compute_base_dir() -> Path:
    if getattr(sys, "frozen", False):  # PyInstaller / cx_Freeze
        return Path(sys.executable).resolve().parent
    this_file = globals().get("__file__")
    if this_file:
        return Path(this_file).resolve().parent
    return Path.cwd()

BASE_DIR = _compute_base_dir()
DB_PATH = (BASE_DIR / "tasks.db").resolve()

ADMIN_KEY = os.getenv("ADMIN_KEY")  # if set, write operations require this key via header X-API-Key

app = Flask(__name__)


def _get_db_uri() -> str:
    # Prefer DATABASE_URL (Postgres in cloud), else local SQLite
    url = os.getenv("DATABASE_URL")
    if url:
        # Heroku-style fix
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql+psycopg2://", 1)
        # Render/Railway often already have postgresql scheme
        return url
    return f"sqlite:///{DB_PATH.as_posix()}"

app.config["SQLALCHEMY_DATABASE_URI"] = _get_db_uri()
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["JSON_AS_ASCII"] = False

# For some managed Postgres providers, SSL is required; user can add '?sslmode=require' to DATABASE_URL

db = SQLAlchemy(app)

# ---------------------- Models ----------------------

class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)

    def to_dict(self):
        return {"id": self.id, "name": self.name}


class Task(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)

    category_id = db.Column(db.Integer, db.ForeignKey("category.id"), nullable=True)
    category = db.relationship("Category", backref=db.backref("tasks", lazy=True))

    is_recurring_daily = db.Column(db.Boolean, default=False, nullable=False)

    description = db.Column(db.Text, nullable=True)
    due_date = db.Column(db.Date, nullable=True)

    created_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    is_completed = db.Column(db.Boolean, default=False, nullable=False)

    def to_dict(self, for_day: Optional[date] = None):
        completed_today = False
        if self.is_recurring_daily and for_day is not None:
            completed_today = any(c.date == for_day for c in self.completions)
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category.name if self.category else None,
            "category_id": self.category_id,
            "is_recurring_daily": self.is_recurring_daily,
            "description": self.description,
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat(),
            "is_completed": self.is_completed,
            "completed_today": completed_today,
        }


class Completion(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.Integer, db.ForeignKey("task.id"), nullable=False)
    date = db.Column(db.Date, nullable=False)
    completed_by = db.Column(db.String(80), nullable=True)

    task = db.relationship(
        "Task",
        backref=db.backref("completions", lazy=True, cascade="all, delete-orphan"),
    )


with app.app_context():
    db.create_all()
    # Seed defaults if empty DB
    if Category.query.count() == 0:
        db.session.add_all([
            Category(name="General"),
            Category(name="Site"),
            Category(name="Office"),
        ])
        db.session.commit()

# ---------------------- Simple write-guard ----------------------

def _require_write_auth():
    if not ADMIN_KEY:
        return None  # open write if no key set
    key = request.headers.get("X-API-Key")
    if key == ADMIN_KEY:
        return None
    return ("Unauthorized: set the correct X-API-Key", 401)

# ---------------------- HTML UI ----------------------
INDEX_HTML = """
<!doctype html>
<html lang=\"en\">
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>Team Tasks</title>
  <style>
    :root { --bg:#0f172a; --panel:#111827; --card:#0b1220; --muted:#94a3b8; --fg:#e2e8f0; --acc:#22d3ee; --ok:#10b981; --warn:#f59e0b; --del:#ef4444; }
    html, body { margin:0; padding:0; background:var(--bg); color:var(--fg); font-family: system-ui, -apple-system, Segoe UI, Roboto, Ubuntu, Cantarell, \"Helvetica Neue\", Arial, \"Noto Sans\"; }
    .wrap { max-width: 1100px; margin: 24px auto; padding: 0 16px; }
    .row { display:flex; gap:16px; flex-wrap: wrap; }
    .col { flex:1; min-width: 320px; }
    .panel { background: var(--panel); border-radius: 18px; padding:16px; box-shadow: 0 8px 24px rgba(0,0,0,.35); }
    h1 { font-size: 24px; margin: 0 0 8px; }
    h2 { font-size: 18px; margin: 16px 0 8px; }
    .muted { color: var(--muted); font-size: 14px; }
    .controls { display:flex; gap:8px; align-items: center; flex-wrap: wrap; }
    input, select, button, textarea { background: var(--card); color: var(--fg); border: 1px solid #223; border-radius: 10px; padding: 10px 12px; }
    input[type=date] { padding: 8px 10px; }
    button { cursor: pointer; border: 1px solid #334; font-weight: 600; }
    button.primary { background: linear-gradient(135deg, #06b6d4, #22d3ee); color: #071018; }
    button.ok { background: linear-gradient(135deg, #10b981, #34d399); color: #03140d; }
    button.warn { background: linear-gradient(135deg, #f59e0b, #fbbf24); color: #1a1203; }
    button.del { background: linear-gradient(135deg, #ef4444, #f87171); color: #1a0303; }
    .card { background: var(--card); border-radius: 16px; padding: 12px; margin: 8px 0; border: 1px solid #1e293b; }
    .card h3 { margin: 0 0 6px; font-size: 16px; }
    .tag { font-size: 12px; padding: 4px 8px; border-radius: 999px; background:#0a0f1a; border:1px solid #28344a; color:#9fb3c8; }
    .small { font-size: 12px; opacity: .8; }
    .grid2 { display:grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    .full { grid-column: 1 / -1; }
    .pre { white-space: pre-wrap; }
    .vcenter { display:flex; align-items:center; gap:8px; }
    .spacer { flex:1; }
    .sep { height:1px; background:#1f2937; margin:10px 0; }
    .done { text-decoration: line-through; opacity: .6; }
    .key { width: 180px; }
  </style>
</head>
<body>
  <div class=\"wrap\">
    <div class=\"panel\">
      <div class=\"row\" style=\"align-items:center;\">
        <div class=\"col\">
          <h1>Team Tasks</h1>
          <div class=\"muted\">Daily recurring tasks + one‑off tasks, organized by category. Public read; edits need a key if set.</div>
        </div>
        <div class=\"col controls\" style=\"justify-content:flex-end;\">
          <label class=\"muted small\">Date</label>
          <input type=\"date\" id=\"dayPicker\" />
          <select id=\"categoryFilter\"></select>
          <button onclick=\"refresh()\">Refresh</button>
          <input id=\"apiKey\" class=\"key\" type=\"password\" placeholder=\"Write key\" />
          <button onclick=\"saveKey()\">🔑</button>
        </div>
      </div>
    </div>

    <div class=\"row\" style=\"margin-top:16px;\">
      <div class=\"col\">
        <div class=\"panel\">
          <h2>Daily (recurring) — <span id=\"dailyCount\" class=\"muted\"></span></h2>
          <div id=\"dailyList\"></div>
        </div>
      </div>
      <div class=\"col\">
        <div class=\"panel\">
          <h2>One‑off (today & upcoming) — <span id=\"oneoffCount\" class=\"muted\"></span></h2>
          <div id=\"oneoffList\"></div>
        </div>
      </div>
    </div>

    <div class=\"row\" style=\"margin-top:16px;\">
      <div class=\"col\">
        <div class=\"panel\">
          <h2>Add Task</h2>
          <div class=\"grid2\">
            <input id=\"newTitle\" placeholder=\"Task title\" />
            <select id=\"newCategory\"></select>
            <textarea id=\"newDesc\" class=\"full\" rows=\"2\" placeholder=\"Description (optional)\"></textarea>
            <div class=\"vcenter\">
              <input type=\"checkbox\" id=\"newDaily\" />
              <label for=\"newDaily\" class=\"muted\">Recurring daily</label>
            </div>
            <input type=\"date\" id=\"newDue\" />
          </div>
          <div class=\"sep\"></div>
          <div class=\"vcenter\">
            <input id=\"newCreatedBy\" placeholder=\"Your name (optional)\" />
            <span class=\"spacer\"></span>
            <button class=\"primary\" onclick=\"addTask()\">Add</button>
          </div>
        </div>
      </div>
      <div class=\"col\">
        <div class=\"panel\">
          <h2>Categories</h2>
          <div id=\"cats\"></div>
          <div class=\"sep\"></div>
          <div class=\"vcenter\">
            <input id=\"catName\" placeholder=\"New category name\" />
            <span class=\"spacer\"></span>
            <button class=\"ok\" onclick=\"addCategory()\">Add category</button>
          </div>
        </div>
      </div>
    </div>

    <div class=\"panel\" style=\"margin-top:16px;\">
      <div class=\"small muted\">
        Tip: If the owner set a write key, enter it with the 🔑 button to add or edit.
      </div>
    </div>
  </div>

<script>
const $ = (id) => document.getElementById(id);

function isoToday() {
  const d = new Date();
  const tz = new Date(d.getTime() - d.getTimezoneOffset()*60000);
  return tz.toISOString().slice(0,10);
}

function getApiKey(){ return localStorage.getItem('apiKey') || ''; }
function saveKey(){ localStorage.setItem('apiKey', $('apiKey').value.trim()); alert('Key saved'); }

async function fetchJSON(url, opts={}) {
  const headers = { 'Content-Type': 'application/json' };
  const k = getApiKey(); if (k) headers['X-API-Key'] = k;
  const res = await fetch(url, { headers, ...opts });
  if (!res.ok) throw new Error(await res.text());
  return await res.json();
}

async function loadCategories() {
  const cats = await fetchJSON('/api/categories');
  const sel1 = $('categoryFilter');
  const sel2 = $('newCategory');
  sel1.innerHTML = '<option value="">All categories</option>' + cats.map(c => `<option value="${c.name}">${c.name}</option>`).join('');
  sel2.innerHTML = cats.map(c => `<option value="${c.name}">${c.name}</option>`).join('');
  $('cats').innerHTML = cats.map(c => `<span class="tag" style="margin:4px; display:inline-block;">${c.name}</span>`).join('');
}

async function loadTasks() {
  const day = $('dayPicker').value || isoToday();
  const cat = $('categoryFilter').value;
  const q = new URLSearchParams({ date: day });
  if (cat) q.append('category', cat);
  const data = await fetchJSON('/api/tasks?' + q.toString());

  const daily = data.daily;
  $('dailyCount').textContent = `${daily.length}`;
  $('dailyList').innerHTML = daily.map(t => `
    <div class="card">
      <div class="vcenter">
        <h3 class="${t.completed_today ? 'done' : ''}">${t.title}</h3>
        ${t.description ? `<div class=\"small pre muted\">${t.description}</div>` : ''}
        ${t.category ? `<span class=\"tag\">${t.category}</span>` : ''}
        <span class="spacer"></span>
        ${t.completed_today ? `<span class="small" style="color:var(--ok)">Done today</span>` : `<button class="ok" onclick="completeTask(${t.id})">Mark done</button>`}
        <button class="del" onclick="deleteTask(${t.id})">Delete</button>
      </div>
    </div>
  `).join('');

  const one = data.one_off;
  $('oneoffCount').textContent = `${one.length}`;
  $('oneoffList').innerHTML = one.map(t => `
    <div class="card">
      <div class="vcenter">
        <h3 class="${t.is_completed ? 'done' : ''}">${t.title}</h3>
        ${t.description ? `<div class=\"small pre muted\">${t.description}</div>` : ''}
        ${t.category ? `<span class=\"tag\">${t.category}</span>` : ''}
        ${t.due_date ? `<span class=\"small muted\">Due ${t.due_date}</span>` : ''}
        <span class="spacer"></span>
        ${t.is_completed ? `<span class="small" style="color:var(--ok)">Completed</span>` : `<button class="ok" onclick="completeTask(${t.id})">Complete</button>`}
        <button class="del" onclick="deleteTask(${t.id})">Delete</button>
      </div>
    </div>
  `).join('');
}

async function addTask() {
  const title = $('newTitle').value.trim();
  const category = $('newCategory').value || null;
  const description = $('newDesc').value.trim() || null;
  const isDaily = $('newDaily').checked;
  const viewDay = $('dayPicker').value || isoToday();
  let due = $('newDue').value; if (!due) due = viewDay; // defaults to current view day
  const created_by = $('newCreatedBy').value.trim() || null;
  if (!title) return alert('Enter a title');

  await fetchJSON('/api/tasks', { method: 'POST', body: JSON.stringify({ title, description, category, is_recurring_daily: isDaily, due_date: due, created_by }) });
  $('newTitle').value = '';
  $('newDesc').value = '';
  $('newDaily').checked = false;
  $('newDue').value = viewDay;
  loadTasks();
}

async function addCategory() {
  const name = $('catName').value.trim();
  if (!name) return alert('Enter a category name');
  await fetchJSON('/api/categories', { method: 'POST', body: JSON.stringify({ name }) });
  $('catName').value='';
  loadCategories();
}

async function completeTask(id) {
  const day = $('dayPicker').value || isoToday();
  try {
    await fetchJSON(`/api/tasks/${id}/complete`, { method: 'PATCH', body: JSON.stringify({ date: day })});
    loadTasks();
  } catch (e) { alert('Edit blocked. Did you set the write key (🔑)?'); }
}

async function deleteTask(id) {
  if (!confirm('Delete this task?')) return;
  try {
    await fetchJSON(`/api/tasks/${id}`, { method: 'DELETE' });
    loadTasks();
  } catch (e) { alert('Delete blocked. Did you set the write key (🔑)?'); }
}

function refresh(){ loadTasks(); }

$('dayPicker').value = isoToday();
$('newDue').value = $('dayPicker').value;
$('apiKey').value = getApiKey();
$('dayPicker').addEventListener('change', () => {
  $('newDue').value = $('dayPicker').value; loadTasks();
});

loadCategories().then(loadTasks);
</script>

</body>
</html>
"""

# ---------------------- Routes ----------------------

@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


@app.get("/api/categories")
def get_categories():
    cats = Category.query.order_by(Category.name.asc()).all()
    return jsonify([c.to_dict() for c in cats])


@app.post("/api/categories")
def create_category():
    guard = _require_write_auth()
    if guard: return guard
    data = request.get_json(force=True)
    name = (data.get("name") or "").strip()
    if not name:
        return ("Missing name", 400)
    existing = Category.query.filter(db.func.lower(Category.name) == name.lower()).first()
    if existing:
        return jsonify(existing.to_dict())
    cat = Category(name=name)
    db.session.add(cat)
    db.session.commit()
    return jsonify(cat.to_dict())


def _get_or_create_category(name: Optional[str]) -> Optional[Category]:
    if not name:
        return None
    cat = Category.query.filter(db.func.lower(Category.name) == name.lower()).first()
    if not cat:
        cat = Category(name=name)
        db.session.add(cat)
        db.session.commit()
    return cat


@app.get("/api/tasks")
def list_tasks():
    day_str = request.args.get("date")
    try:
        day = datetime.strptime(day_str, "%Y-%m-%d").date() if day_str else date.today()
    except Exception:
        return ("Invalid date format. Use YYYY-MM-DD.", 400)

    cat_name = request.args.get("category")

    q = Task.query
    if cat_name:
        q = q.join(Category, isouter=True).filter(db.func.lower(Category.name) == cat_name.lower())

    tasks = q.order_by(Task.is_recurring_daily.desc(), Task.created_at.desc()).all()

    daily = [t for t in tasks if t.is_recurring_daily]

    one_off = [t for t in tasks if not t.is_recurring_daily and not t.is_completed]
    filtered_one = []
    for t in one_off:
        if t.due_date is None:
            filtered_one.append(t)
        else:
            if (t.due_date - day).days >= -7:
                filtered_one.append(t)

    def sort_key(t: Task):
        return (t.due_date or date.max, t.created_at)

    filtered_one.sort(key=sort_key)

    return jsonify({
        "date": day.isoformat(),
        "daily": [t.to_dict(for_day=day) for t in daily],
        "one_off": [t.to_dict(for_day=day) for t in filtered_one],
    })


@app.post("/api/tasks")
def create_task():
    guard = _require_write_auth()
    if guard: return guard
    data = request.get_json(force=True)
    title = (data.get("title") or "").strip()
    if not title:
        return ("Missing title", 400)

    is_daily = bool(data.get("is_recurring_daily"))
    description = (data.get("description") or None)
    due_date_str = data.get("due_date")
    due = None
    if due_date_str:
        try:
            due = datetime.strptime(due_date_str, "%Y-%m-%d").date()
        except Exception:
            return ("Invalid due_date format. Use YYYY-MM-DD.", 400)

    cat = _get_or_create_category((data.get("category") or None))

    t = Task(
        title=title,
        is_recurring_daily=is_daily,
        description=description,
        due_date=due,
        category=cat,
        created_by=(data.get("created_by") or None),
    )
    db.session.add(t)
    db.session.commit()

    return jsonify(t.to_dict())


@app.patch("/api/tasks/<int:task_id>/complete")
def complete_task(task_id: int):
    guard = _require_write_auth()
    if guard: return guard
    t = Task.query.get_or_404(task_id)
    data = request.get_json(force=True)
    day_str = data.get("date")
    day = date.today()
    if day_str:
        try:
            day = datetime.strptime(day_str, "%Y-%m-%d").date()
        except Exception:
            return ("Invalid date format. Use YYYY-MM-DD.", 400)

    if t.is_recurring_daily:
        exists = Completion.query.filter_by(task_id=t.id, date=day).first()
        if not exists:
            c = Completion(task_id=t.id, date=day, completed_by=(data.get("completed_by") or None))
            db.session.add(c)
            db.session.commit()
        return jsonify(t.to_dict(for_day=day))
    else:
        t.is_completed = True
        db.session.commit()
        return jsonify(t.to_dict(for_day=day))


@app.delete("/api/tasks/<int:task_id>")
def delete_task(task_id: int):
    guard = _require_write_auth()
    if guard: return guard
    t = Task.query.get_or_404(task_id)
    db.session.delete(t)
    db.session.commit()
    return ("", 204)


# ---------------------- Helpers & Entrypoint ----------------------

def _get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _open_browser_soon(url: str, delay: float = 1.0) -> None:
    def _open():
        try:
            webbrowser.open(url)
        except Exception:
            pass
    threading.Timer(delay, _open).start()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "5000")))
    args = parser.parse_args()

    lan_ip = _get_lan_ip()
    local_url = f"http://127.0.0.1:{args.port}"
    lan_url = f"http://{lan_ip}:{args.port}"
    print("\n=== Team Tasks ===============================")
    print(f" Local:  {local_url}")
    if args.host in ("0.0.0.0", lan_ip, "::"):
        print(f"  LAN :  {lan_url}")
    print(" DB:     ", app.config["SQLALCHEMY_DATABASE_URI"])  # helpful when deploying
    if ADMIN_KEY:
        print(" Write protection: ON (set via ADMIN_KEY)")
    else:
        print(" Write protection: OFF (anyone can edit)")
    print("============================================\n")

    # Only auto-open browser when running locally
    if args.host.startswith("127.") or args.host == "localhost":
        _open_browser_soon(local_url)

    app.run(host=args.host, port=args.port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
