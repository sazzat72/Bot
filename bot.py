import os
import sys
import json
import time
import html
import shutil
import signal
import sqlite3
import logging
import zipfile
import tempfile
import uuid
import requests
import threading
import subprocess
import telebot
from telebot import types
from datetime import datetime, timedelta, timezone

# ================= লগিং সেটআপ =================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("HostBot")

# ================= কনফিগারেশন =================
# Railway Variables থেকে BOT_TOKEN অথবা HOST_BOT_TOKEN যেকোনোটি অটো নেবে
HOST_BOT_TOKEN = (
    os.getenv("HOST_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or "9083928456:AAF6gTA6QNZ-bziEsR9ZeeXG2itdk0RaJsY"
).strip()

# ADMIN_IDS (এক বা একাধিক ID কমা দিয়ে দেওয়া যাবে, অথবা ADMIN_ID থেকে নেবে)
_raw_admins = (os.getenv("ADMIN_IDS") or os.getenv("ADMIN_ID") or "6949601657").strip()
ADMIN_IDS = []
for _x in _raw_admins.split(","):
    _x = _x.strip()
    if _x.isdigit():
        ADMIN_IDS.append(int(_x))
if not ADMIN_IDS:
    ADMIN_IDS = [6949601657]

DEFAULT_OXAPAY_KEY = os.getenv("OXAPAY_API_KEY", "YOUR_OXAPAY_API_KEY").strip()
# ==============================================

OXAPAY_BASE_URL = "https://api.oxapay.com"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOSTED_BOTS_DIR = os.getenv("HOSTED_BOTS_DIR", os.path.join(BASE_DIR, "hosted_bots"))
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE_DIR, "hosting_bot.db"))

os.makedirs(HOSTED_BOTS_DIR, exist_ok=True)
if os.path.dirname(os.path.abspath(DB_PATH)):
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)

if not HOST_BOT_TOKEN or HOST_BOT_TOKEN == "YOUR_HOST_BOT_TOKEN_HERE" or ":" not in HOST_BOT_TOKEN:
    logger.error("Bot Token পাওয়া যায়নি বা সঠিক নয়! Railway Variables-এ BOT_TOKEN অথবা HOST_BOT_TOKEN সেট করুন।")
    sys.exit(1)

bot = telebot.TeleBot(HOST_BOT_TOKEN, parse_mode="HTML", num_threads=8)

BOT_RETURN_URL = "https://t.me/"
try:
    _me = bot.get_me()
    if _me and _me.username:
        BOT_RETURN_URL = f"https://t.me/{_me.username}"
        logger.info(f"Bot Username Resolved: @{_me.username}")
except Exception as e:
    logger.warning(f"Could not resolve bot username at startup: {e}")

db_lock = threading.Lock()
proc_lock = threading.Lock()
pay_lock = threading.Lock()

user_states = {}         # {user_id: {...}}
running_processes = {}   # {bot_id: {"process": Popen, "log_file": file_obj}}


# ----------------- সময় ও ফরম্যাট হেল্পার -----------------
def bst_now():
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=6)


def format_ts(ts):
    if not ts or ts <= 0:
        return "নেই"
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None) + timedelta(hours=6)
    return dt.strftime("%d-%m-%Y %I:%M %p")


def esc(text):
    return html.escape(str(text), quote=False)


def normalize_url(text):
    t = text.strip()
    if t.startswith("@"):
        return f"https://t.me/{t[1:]}"
    return t


def safe_filename(name, fallback="file.py"):
    """ব্যবহারকারীর পাঠানো ফাইলনেম থেকে ডিরেক্টরি/পাথ অংশ সরিয়ে নিরাপদ নাম তৈরি করে
    (Path Traversal / Zip Slip আটকাতে ব্যবহৃত হয়)।"""
    name = (name or "").strip()
    # শুধু বেস নেইম রাখো, কোনো ডিরেক্টরি অংশ নয় (../ বা / বা \ দিয়ে escape ঠেকায়)
    name = os.path.basename(name.replace("\\", "/"))
    name = name.lstrip(".")  # leading ".." বা hidden-dot file ঠেকায়
    if not name:
        return fallback
    return name


def resolve_bot_dir(owner_id, bot_id, stored_dir=None):
    dyn_dir = os.path.join(HOSTED_BOTS_DIR, str(owner_id), bot_id)
    if stored_dir and os.path.isdir(stored_dir) and os.path.abspath(stored_dir) != os.path.abspath(dyn_dir):
        return stored_dir
    return dyn_dir


# ----------------- ডাটাবেস সেটআপ -----------------
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
    except Exception:
        pass
    return conn


def init_db():
    with db_lock:
        conn = get_db()
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            name TEXT,
            banned INTEGER DEFAULT 0,
            plan_name TEXT DEFAULT 'None',
            expires_at REAL DEFAULT 0,
            joined_at TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS bots (
            bot_id TEXT PRIMARY KEY,
            owner_id INTEGER NOT NULL,
            bot_dir TEXT NOT NULL,
            main_file TEXT NOT NULL,
            has_req INTEGER DEFAULT 0,
            env_vars TEXT DEFAULT '{}',
            auto_start INTEGER DEFAULT 0,
            created_at TEXT,
            main_code TEXT DEFAULT '',
            req_text TEXT DEFAULT ''
        )""")

        existing_cols = {row[1] for row in c.execute("PRAGMA table_info(bots)").fetchall()}
        if "main_code" not in existing_cols:
            c.execute("ALTER TABLE bots ADD COLUMN main_code TEXT DEFAULT ''")
        if "req_text" not in existing_cols:
            c.execute("ALTER TABLE bots ADD COLUMN req_text TEXT DEFAULT ''")

        c.execute("""CREATE TABLE IF NOT EXISTS pending_payments (
            track_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            plan_key TEXT NOT NULL,
            amount_usd REAL NOT NULL,
            days INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            message_id INTEGER,
            created_at REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            plan_key TEXT NOT NULL,
            amount_usd REAL NOT NULL,
            track_id TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL,
            date TEXT NOT NULL
        )""")
        c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")

        defaults = {
            "oxapay_api": DEFAULT_OXAPAY_KEY,
            "plan_1m_usd": "0.10",
            "plan_1y_usd": "1.00",
            "support_admin": "https://t.me/telegram",
            "support_channel": "https://t.me/telegram",
        }
        for k, v in defaults.items():
            c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

        conn.commit()
        conn.close()

    sync_existing_disk_files_to_db()


def sync_existing_disk_files_to_db():
    """পুরোনো ডাটাবেসের বটগুলোর কোড ডিস্কে থাকলে সেগুলো DB-তে ব্যাকফিল করে।"""
    with db_lock:
        conn = get_db()
        rows = conn.execute(
            "SELECT bot_id, owner_id, bot_dir, main_file, has_req, main_code, req_text FROM bots"
        ).fetchall()
        updated = False
        for b_id, owner_id, b_dir, m_file, has_req, m_code, r_text in rows:
            r_dir = resolve_bot_dir(owner_id, b_id, b_dir)
            new_m_code = m_code or ""
            new_r_text = r_text or ""
            if not new_m_code:
                m_path = os.path.join(r_dir, m_file)
                if os.path.exists(m_path):
                    try:
                        with open(m_path, "r", encoding="utf-8", errors="replace") as f:
                            new_m_code = f.read()
                    except Exception:
                        pass
            if has_req and not new_r_text:
                req_path = os.path.join(r_dir, "requirements.txt")
                if os.path.exists(req_path):
                    try:
                        with open(req_path, "r", encoding="utf-8", errors="replace") as f:
                            new_r_text = f.read()
                    except Exception:
                        pass
            if new_m_code != (m_code or "") or new_r_text != (r_text or ""):
                conn.execute(
                    "UPDATE bots SET main_code=?, req_text=? WHERE bot_id=?",
                    (new_m_code, new_r_text, b_id)
                )
                updated = True
        if updated:
            conn.commit()
        conn.close()


# ----------------- সেটিংস হেল্পার -----------------
def get_setting(key, default=""):
    with db_lock:
        conn = get_db()
        r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        conn.close()
        return r[0] if r else default


def set_setting(key, value):
    with db_lock:
        conn = get_db()
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
        conn.commit()
        conn.close()


def get_oxapay_key():
    return get_setting("oxapay_api", DEFAULT_OXAPAY_KEY).strip()


def get_plan_price(plan_key):
    try:
        if plan_key == "1m":
            return float(get_setting("plan_1m_usd", "0.10"))
        return float(get_setting("plan_1y_usd", "1.00"))
    except ValueError:
        return 0.10 if plan_key == "1m" else 1.00


def get_plan_info(plan_key):
    if plan_key == "1m":
        return {"name": "১ মাস (30 দিন)", "days": 30, "usd": get_plan_price("1m")}
    return {"name": "১ বছর (365 দিন)", "days": 365, "usd": get_plan_price("1y")}


# ----------------- ম্যানুয়াল ব্যাকআপ ও রিস্টোর হেল্পার -----------------
def send_manual_db_backup(chat_id):
    tmp_dir = None
    try:
        tmp_dir = tempfile.mkdtemp(prefix="hostbot_bak_")
        ts_str = bst_now().strftime("%Y%m%d_%H%M%S")
        bak_path = os.path.join(tmp_dir, f"hosting_bot_backup_{ts_str}.db")
        with db_lock:
            src = get_db()
            dst = sqlite3.connect(bak_path)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
                src.close()

        with db_lock:
            conn = get_db()
            u_cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            b_cnt = conn.execute("SELECT COUNT(*) FROM bots").fetchone()[0]
            p_cnt = conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
            conn.close()

        size_kb = os.path.getsize(bak_path) / 1024.0
        caption = (
            f"💾 <b>Database Backup</b>\n"
            f"🕒 <b>সময়:</b> <code>{bst_now().strftime('%d-%m-%Y %I:%M %p')}</code>\n"
            f"👥 ইউজার: <b>{u_cnt}</b> | 🤖 বট: <b>{b_cnt}</b> | 💳 পেমেন্ট: <b>{p_cnt}</b>\n"
            f"📦 সাইজ: <code>{size_kb:.1f} KB</code>\n\n"
            f"<i>রিস্টোর করতে এই ফাইলটি পাঠিয়ে /restore ব্যবহার করুন।</i>"
        )
        with open(bak_path, "rb") as f:
            bot.send_document(chat_id, f, caption=caption, parse_mode="HTML")
        return True, "ব্যাকআপ পাঠানো হয়েছে।"
    except Exception as e:
        return False, str(e)
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def validate_sqlite_backup(file_path):
    try:
        conn = sqlite3.connect(file_path)
        chk = conn.execute("PRAGMA integrity_check;").fetchone()
        if not chk or chk[0] != "ok":
            conn.close()
            return False, "ফাইলটি সঠিক SQLite ডাটাবেস নয়।"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        if not {"users", "bots", "settings"}.issubset(tables):
            return False, "ডাটাবেস ফরম্যাট মিলছে না।"
        return True, "OK"
    except Exception as e:
        return False, f"ডাটাবেস রিড করা যায়নি: {e}"


def restore_database_from_file(uploaded_path):
    with proc_lock:
        running_ids = list(running_processes.keys())
    for b_id in running_ids:
        stop_hosted_bot(b_id, update_db=False)

    with pay_lock:
        with db_lock:
            for ext in ("-wal", "-shm"):
                p = DB_PATH + ext
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            shutil.copyfile(uploaded_path, DB_PATH)

    init_db()


# ----------------- ইউজার ও সাবস্ক্রিপশন হেল্পার -----------------
def is_admin(uid):
    return uid in ADMIN_IDS


def ensure_user(uid, name="Unknown"):
    with db_lock:
        conn = get_db()
        now_str = bst_now().strftime("%d-%m-%Y %I:%M %p")
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, name, banned, plan_name, expires_at, joined_at) VALUES (?,?,0,'None',0,?)",
            (uid, name, now_str)
        )
        if name and name != "Unknown":
            conn.execute("UPDATE users SET name=? WHERE user_id=?", (name, uid))
        conn.commit()
        conn.close()


def get_user(uid):
    with db_lock:
        conn = get_db()
        r = conn.execute(
            "SELECT user_id, name, banned, plan_name, expires_at, joined_at FROM users WHERE user_id=?",
            (uid,)
        ).fetchone()
        conn.close()
        return r


def is_banned(uid):
    if is_admin(uid):
        return False
    u = get_user(uid)
    return bool(u and u[2] == 1)


def has_active_plan(uid):
    if is_admin(uid):
        return True
    u = get_user(uid)
    if not u:
        return False
    return float(u[4] or 0) > time.time()


def grant_subscription(uid, days, plan_name, name="Unknown"):
    ensure_user(uid, name)
    with db_lock:
        conn = get_db()
        row = conn.execute("SELECT expires_at FROM users WHERE user_id=?", (uid,)).fetchone()
        current_exp = float(row[0] or 0) if row else 0
        base_time = max(time.time(), current_exp)
        new_exp = base_time + (days * 86400)
        conn.execute(
            "UPDATE users SET plan_name=?, expires_at=? WHERE user_id=?",
            (plan_name, new_exp, uid)
        )
        conn.commit()
        conn.close()
        return new_exp


def revoke_subscription(uid):
    with db_lock:
        conn = get_db()
        conn.execute("UPDATE users SET plan_name='Expired', expires_at=0 WHERE user_id=?", (uid,))
        conn.commit()
        conn.close()


# ----------------- OxaPay v1 API -----------------
def create_oxapay_invoice(uid, amount_usd, plan_name, name="Customer"):
    try:
        api_key = get_oxapay_key()
        if not api_key or api_key == "YOUR_OXAPAY_API_KEY":
            return None, None, "OxaPay API key সেট করা নেই! /admin থেকে সেট করুন।"

        url = f"{OXAPAY_BASE_URL}/v1/payment/invoice"
        payload = {
            "amount": float(amount_usd),
            "currency": "USD",
            "lifetime": 30,
            "fee_paid_by_payer": 1,
            "under_paid_coverage": 2.5,
            "to_currency": "USDT",
            "auto_withdrawal": False,
            "mixed_payment": True,
            "return_url": BOT_RETURN_URL,
            "order_id": f"HOST-OXA-{uid}-{int(time.time())}",
            "description": f"Bot Hosting Plan ({plan_name}) - User {uid} ({str(name)[:30]})",
            "sandbox": False,
        }
        headers = {
            "merchant_api_key": api_key,
            "Content-Type": "application/json",
        }
        response = requests.post(url, json=payload, headers=headers, timeout=30)
        try:
            res_json = response.json()
        except Exception:
            return None, None, "Invalid OxaPay gateway response."

        if response.status_code == 200:
            data = res_json.get("data") or {}
            pay_url = data.get("payment_url")
            track_id = data.get("track_id")
            if pay_url and track_id:
                return str(pay_url), str(track_id), "Success"
            return None, None, res_json.get("message") or "Gateway did not return payment link."
        err = res_json.get("error") or {}
        return None, None, err.get("message") or res_json.get("message") or f"HTTP {response.status_code}"
    except Exception as e:
        return None, None, str(e)


def verify_oxapay_payment(track_id):
    try:
        api_key = get_oxapay_key()
        if not api_key:
            return None
        url = f"{OXAPAY_BASE_URL}/v1/payment/{track_id}"
        headers = {
            "merchant_api_key": api_key,
            "Content-Type": "application/json",
        }
        response = requests.get(url, headers=headers, timeout=15)
        if response.status_code == 200:
            return response.json().get("data")
        return None
    except Exception:
        return None


def _as_float(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(str(val).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def validate_oxapay_payment(data, track_id, expected_usd):
    if not isinstance(data, dict):
        return False, "Invalid response"
    returned_track = data.get("track_id")
    if returned_track is not None and str(returned_track) != str(track_id):
        return False, "Track ID mismatch"
    status = str(data.get("status") or "").strip().lower()
    if status not in ("paid", "manual_accept"):
        return False, f"Status: {status}"
    currency = str(data.get("currency") or "").upper()
    if currency and currency != "USD":
        return False, f"Currency mismatch: {currency}"
    actual = _as_float(data.get("amount"))
    exp = _as_float(expected_usd)
    if actual is None or exp is None or abs(actual - exp) > max(0.0001, abs(exp) * 0.0001):
        return False, "Amount mismatch"
    return True, "OK"


def save_pending_payment(track_id, uid, plan_key, amount_usd, days, chat_id, msg_id):
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT OR REPLACE INTO pending_payments
               (track_id, user_id, plan_key, amount_usd, days, chat_id, message_id, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (str(track_id), uid, plan_key, float(amount_usd), int(days), chat_id, msg_id, time.time())
        )
        conn.commit()
        conn.close()


def get_pending_payment(track_id):
    with db_lock:
        conn = get_db()
        r = conn.execute(
            "SELECT track_id, user_id, plan_key, amount_usd, days, chat_id, message_id FROM pending_payments WHERE track_id=?",
            (str(track_id),)
        ).fetchone()
        conn.close()
        return r


def delete_pending_payment(track_id):
    with db_lock:
        conn = get_db()
        conn.execute("DELETE FROM pending_payments WHERE track_id=?", (str(track_id),))
        conn.commit()
        conn.close()


def record_paid_once(uid, plan_key, amount_usd, track_id):
    with pay_lock:
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM payments WHERE track_id=?", (str(track_id),)).fetchone():
                conn.rollback()
                return "duplicate"
            now_str = bst_now().strftime("%d-%m-%Y %I:%M %p")
            c.execute(
                "INSERT INTO payments (user_id, plan_key, amount_usd, track_id, status, date) VALUES (?,?,?,?,?,?)",
                (uid, plan_key, float(amount_usd), str(track_id), "Paid", now_str)
            )
            conn.commit()
            return "ok"
        except sqlite3.IntegrityError:
            conn.rollback()
            return "duplicate"
        finally:
            conn.close()


def poll_oxapay_payment(uid, track_id, plan_key, amount_usd, days, chat_id, message_id):
    def _run():
        completed = False
        for _ in range(180):
            time.sleep(10)
            try:
                if not get_pending_payment(track_id):
                    completed = True
                    break
                data = verify_oxapay_payment(track_id)
                if not data:
                    continue
                valid, _ = validate_oxapay_payment(data, track_id, amount_usd)
                status = str(data.get("status") or "").lower()

                if valid:
                    res = record_paid_once(uid, plan_key, amount_usd, track_id)
                    delete_pending_payment(track_id)
                    if res == "ok":
                        p_info = get_plan_info(plan_key)
                        new_exp = grant_subscription(uid, days, p_info["name"])
                        safe_delete_message(chat_id, message_id)
                        safe_send_message(
                            chat_id,
                            f"✅ <b>পেমেন্ট সফল হয়েছে!</b>\n\n"
                            f"📦 <b>প্ল্যান:</b> {p_info['name']}\n"
                            f"💵 <b>পরিশোধ:</b> ${amount_usd:.2f} USDT\n"
                            f"⏳ <b>মেয়াদ শেষ:</b> <code>{format_ts(new_exp)}</code>\n\n"
                            f"এখন আপনি বট হোস্ট করতে পারবেন!",
                            reply_markup=main_menu_markup(uid)
                        )
                        notify_admins(
                            f"💰 <b>নতুন প্ল্যান পেমেন্ট (OxaPay)</b>\n\n"
                            f"🆔 User ID: <code>{uid}</code>\n"
                            f"📦 Plan: {p_info['name']}\n"
                            f"💵 Amount: ${amount_usd:.2f}\n"
                            f"🆔 Track ID: <code>{esc(track_id)}</code>"
                        )
                    completed = True
                    break

                if status in ("expired", "refunded", "underpaid"):
                    delete_pending_payment(track_id)
                    safe_delete_message(chat_id, message_id)
                    safe_send_message(chat_id, f"❌ পেমেন্ট {status.title()} হয়েছে।", reply_markup=main_menu_markup(uid))
                    completed = True
                    break
            except Exception as e:
                logger.error(f"OxaPay polling error: {e}")

        if not completed and get_pending_payment(track_id):
            delete_pending_payment(track_id)
            safe_delete_message(chat_id, message_id)
            safe_send_message(chat_id, "⏰ পেমেন্ট টাইমআউট হয়েছে। আবার চেষ্টা করুন।", reply_markup=main_menu_markup(uid))

    threading.Thread(target=_run, daemon=True).start()


# ----------------- হোস্টেড বট ডাটাবেস ও প্রসেস ম্যানেজমেন্ট -----------------
def save_bot_record(bot_id, owner_id, bot_dir, main_file, has_req, env_dict, auto_start=True, main_code="", req_text=""):
    with db_lock:
        conn = get_db()
        now_str = bst_now().strftime("%d-%m-%Y %I:%M %p")
        conn.execute(
            """INSERT OR REPLACE INTO bots
               (bot_id, owner_id, bot_dir, main_file, has_req, env_vars, auto_start, created_at, main_code, req_text)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                bot_id, owner_id, bot_dir, main_file,
                1 if has_req else 0, json.dumps(env_dict),
                1 if auto_start else 0, now_str,
                main_code or "", req_text or ""
            )
        )
        conn.commit()
        conn.close()


def get_bot_record(bot_id):
    with db_lock:
        conn = get_db()
        r = conn.execute(
            """SELECT bot_id, owner_id, bot_dir, main_file, has_req, env_vars,
                      auto_start, created_at, main_code, req_text
               FROM bots WHERE bot_id=?""",
            (bot_id,)
        ).fetchone()
        conn.close()
        if not r:
            return None
        resolved_dir = resolve_bot_dir(r[1], r[0], r[2])
        return {
            "bot_id": r[0], "owner_id": r[1], "bot_dir": resolved_dir, "main_file": r[3],
            "has_req": bool(r[4]), "env_vars": json.loads(r[5] or "{}"),
            "auto_start": bool(r[6]), "created_at": r[7],
            "main_code": r[8] or "", "req_text": r[9] or ""
        }


def get_user_bots(owner_id):
    with db_lock:
        conn = get_db()
        rows = conn.execute(
            "SELECT bot_id, main_file FROM bots WHERE owner_id=? ORDER BY rowid DESC",
            (owner_id,)
        ).fetchall()
        conn.close()
        return rows


def get_all_bots():
    with db_lock:
        conn = get_db()
        rows = conn.execute(
            "SELECT bot_id, owner_id, main_file FROM bots ORDER BY rowid DESC"
        ).fetchall()
        conn.close()
        return rows


def set_bot_auto_start(bot_id, flag):
    with db_lock:
        conn = get_db()
        conn.execute("UPDATE bots SET auto_start=? WHERE bot_id=?", (1 if flag else 0, bot_id))
        conn.commit()
        conn.close()


def delete_bot_record(bot_id):
    with db_lock:
        conn = get_db()
        conn.execute("DELETE FROM bots WHERE bot_id=?", (bot_id,))
        conn.commit()
        conn.close()


def parse_env_text(text):
    env_dict = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        if k:
            env_dict[k] = v
    return env_dict


def write_env_file(bot_dir, env_dict):
    os.makedirs(bot_dir, exist_ok=True)
    with open(os.path.join(bot_dir, ".env"), "w", encoding="utf-8") as f:
        for k, v in env_dict.items():
            f.write(f"{k}={v}\n")


def get_venv_executables(bot_dir):
    venv_dir = os.path.join(bot_dir, "venv")
    if os.name == "nt":
        return venv_dir, os.path.join(venv_dir, "Scripts", "python.exe")
    return venv_dir, os.path.join(venv_dir, "bin", "python")


def setup_environment_and_install(bot_dir, has_requirements):
    os.makedirs(bot_dir, exist_ok=True)
    venv_dir, py_bin = get_venv_executables(bot_dir)
    libs_dir = os.path.join(bot_dir, "libs")
    note = ""
    use_target_libs = False

    if not os.path.exists(py_bin):
        try:
            res = subprocess.run([sys.executable, "-m", "venv", venv_dir], capture_output=True, text=True)
            if res.returncode != 0 or not os.path.exists(py_bin):
                use_target_libs = True
        except Exception:
            use_target_libs = True

    if use_target_libs:
        py_bin = sys.executable
        os.makedirs(libs_dir, exist_ok=True)
        pip_cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--target", libs_dir]
    else:
        pip_cmd = [py_bin, "-m", "pip", "install", "--no-cache-dir"]

    if has_requirements:
        req_path = os.path.join(bot_dir, "requirements.txt")
        if os.path.exists(req_path) and os.path.getsize(req_path) > 0:
            try:
                inst = subprocess.run(pip_cmd + ["-r", req_path], cwd=bot_dir, capture_output=True, text=True, timeout=300)
                if inst.returncode != 0:
                    err = inst.stderr or inst.stdout or "Unknown pip error"
                    return False, py_bin, note + err[-1500:]
            except subprocess.TimeoutExpired:
                return False, py_bin, "প্যাকেজ ইনস্টল করতে অনেক বেশি সময় লাগছে (Timeout)।"
            except Exception as e:
                return False, py_bin, str(e)

    try:
        with open(os.path.join(bot_dir, ".deps_installed"), "w", encoding="utf-8") as f:
            f.write("ok")
    except Exception:
        pass
    return True, py_bin, note


def ensure_bot_ready_on_disk(b):
    """ডিস্ক মুছে গেলে বা নতুন সার্ভারে গেলে DB থেকে ফাইল ও প্যাকেজ রিকভার করে।"""
    bot_dir = b["bot_dir"]
    os.makedirs(bot_dir, exist_ok=True)

    main_path = os.path.join(bot_dir, b["main_file"])
    if not os.path.exists(main_path) and b.get("main_code"):
        with open(main_path, "w", encoding="utf-8") as f:
            f.write(b["main_code"])
        logger.info(f"[Recovery] Restored {b['main_file']} for {b['bot_id']}")

    req_path = os.path.join(bot_dir, "requirements.txt")
    if b["has_req"] and not os.path.exists(req_path) and b.get("req_text"):
        with open(req_path, "w", encoding="utf-8") as f:
            f.write(b["req_text"])
        logger.info(f"[Recovery] Restored requirements.txt for {b['bot_id']}")

    env_path = os.path.join(bot_dir, ".env")
    if not os.path.exists(env_path) and b["env_vars"]:
        write_env_file(bot_dir, b["env_vars"])

    _, py_bin = get_venv_executables(bot_dir)
    libs_dir = os.path.join(bot_dir, "libs")
    marker_path = os.path.join(bot_dir, ".deps_installed")
    needs_env_setup = (not os.path.exists(marker_path)) or (not os.path.exists(py_bin) and not os.path.isdir(libs_dir))

    if b["has_req"] and needs_env_setup:
        logger.info(f"[Recovery] Re-installing packages for {b['bot_id']}...")
        ok, _, err = setup_environment_and_install(bot_dir, True)
        if not ok:
            return False, f"প্যাকেজ রিকভারি ব্যর্থ:\n<pre>{esc(err)}</pre>"

    return True, "OK"


def is_bot_running(bot_id):
    with proc_lock:
        info = running_processes.get(bot_id)
        if not info:
            return False
        if info["process"].poll() is None:
            return True
        try:
            info["log_file"].close()
        except Exception:
            pass
        del running_processes[bot_id]
        return False


def start_hosted_bot(bot_id):
    b = get_bot_record(bot_id)
    if not b:
        return False, "বট ডাটাবেসে পাওয়া যায়নি।"
    if not has_active_plan(b["owner_id"]):
        return False, "ইউজারের সাবস্ক্রিপশন মেয়াদ শেষ! আগে প্ল্যান কিনুন।"
    if is_bot_running(bot_id):
        return True, "বটটি ইতোমধ্যেই চালু আছে।"

    rec_ok, rec_msg = ensure_bot_ready_on_disk(b)
    if not rec_ok:
        return False, rec_msg

    main_path = os.path.join(b["bot_dir"], b["main_file"])
    if not os.path.exists(main_path):
        return False, f"<code>{esc(b['main_file'])}</code> পাওয়া যায়নি।"

    _, py_bin = get_venv_executables(b["bot_dir"])
    if not os.path.exists(py_bin):
        py_bin = sys.executable

    env = os.environ.copy()
    libs_dir = os.path.join(b["bot_dir"], "libs")
    if os.path.isdir(libs_dir):
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{libs_dir}{os.pathsep}{prev_pp}" if prev_pp else libs_dir

    env.update(b["env_vars"])
    env["PYTHONUNBUFFERED"] = "1"

    log_path = os.path.join(b["bot_dir"], "logs.txt")
    log_f = open(log_path, "a", encoding="utf-8", errors="replace")
    log_f.write(f"\n--- Started at {bst_now().strftime('%d-%m-%Y %I:%M %p')} ---\n")
    log_f.flush()

    kwargs = {"cwd": b["bot_dir"], "env": env, "stdout": log_f, "stderr": subprocess.STDOUT}
    if os.name != "nt":
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen([py_bin, "-u", b["main_file"]], **kwargs)
        with proc_lock:
            running_processes[bot_id] = {"process": proc, "log_file": log_f}
        set_bot_auto_start(bot_id, True)
        time.sleep(1.5)
        if not is_bot_running(bot_id):
            return False, "বটটি চালু হয়েই ক্র্যাশ করেছে! <b>View Logs</b> চেক করুন।"
        return True, f"বট সফলভাবে চালু হয়েছে! (PID: <code>{proc.pid}</code>)"
    except Exception as e:
        try:
            log_f.close()
        except Exception:
            pass
        return False, f"চালু করতে সমস্যা: <code>{esc(e)}</code>"


def stop_hosted_bot(bot_id, update_db=True):
    with proc_lock:
        info = running_processes.get(bot_id)
        if info:
            proc = info["process"]
            try:
                if proc.poll() is None:
                    if os.name != "nt":
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    else:
                        proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        if os.name != "nt":
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        else:
                            proc.kill()
            except Exception:
                pass
            try:
                info["log_file"].close()
            except Exception:
                pass
            del running_processes[bot_id]
    if update_db:
        set_bot_auto_start(bot_id, False)


def stop_all_user_bots(uid):
    for b_id, _ in get_user_bots(uid):
        if is_bot_running(b_id):
            stop_hosted_bot(b_id, update_db=True)


# ----------------- মেসেজিং হেল্পার -----------------
def safe_send_message(chat_id, text, **kwargs):
    try:
        return bot.send_message(chat_id, text, **kwargs)
    except Exception:
        return None


def safe_delete_message(chat_id, msg_id):
    if not msg_id:
        return
    try:
        bot.delete_message(chat_id, msg_id)
    except Exception:
        pass


def safe_edit(chat_id, msg_id, text, reply_markup=None):
    try:
        bot.edit_message_text(text, chat_id, msg_id, reply_markup=reply_markup)
    except Exception:
        pass


def notify_admins(text):
    for aid in ADMIN_IDS:
        safe_send_message(aid, text)


# ----------------- মেনু ও কিবোর্ড -----------------
def main_menu_markup(uid):
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.add(
        types.InlineKeyboardButton("➕ নতুন বট হোস্ট করুন", callback_data="host_new"),
        types.InlineKeyboardButton("🤖 আমার বটগুলো", callback_data="my_bots"),
    )
    mk.add(
        types.InlineKeyboardButton("💳 প্ল্যান কিনুন / রিনিউ", callback_data="plans_menu"),
        types.InlineKeyboardButton("👤 প্রোফাইল", callback_data="my_profile"),
    )
    mk.add(types.InlineKeyboardButton("📞 Support", callback_data="support_menu"))
    if is_admin(uid):
        mk.add(types.InlineKeyboardButton("👑 Admin Panel", callback_data="admin_home"))
    return mk


def plans_markup():
    p1 = get_plan_info("1m")
    p2 = get_plan_info("1y")
    mk = types.InlineKeyboardMarkup(row_width=1)
    mk.add(
        types.InlineKeyboardButton(f"📅 ১ মাস প্ল্যান (30 দিন) — ${p1['usd']:.2f}", callback_data="buy_plan:1m"),
        types.InlineKeyboardButton(f"📆 ১ বছর প্ল্যান (365 দিন) — ${p2['usd']:.2f}", callback_data="buy_plan:1y"),
        types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="main_menu"),
    )
    return mk


def admin_menu_markup():
    mk = types.InlineKeyboardMarkup(row_width=2)
    mk.add(
        types.InlineKeyboardButton("🎁 ফ্রি প্ল্যান দিন (TG ID)", callback_data="adm_free_plan"),
        types.InlineKeyboardButton("❌ প্ল্যান বাতিল (TG ID)", callback_data="adm_revoke_plan"),
    )
    mk.add(
        types.InlineKeyboardButton("📊 স্ট্যাটাস ও আয়", callback_data="adm_stats"),
        types.InlineKeyboardButton("🤖 সব হোস্ট করা বট", callback_data="adm_all_bots"),
    )
    mk.add(
        types.InlineKeyboardButton("🔍 ইউজার চেক (TG ID)", callback_data="adm_user_info"),
        types.InlineKeyboardButton("🚫 Ban / ✅ Unban", callback_data="adm_ban_toggle"),
    )
    mk.add(
        types.InlineKeyboardButton("📢 নোটিশ পাঠান (Broadcast)", callback_data="adm_broadcast"),
        types.InlineKeyboardButton("🔗 Support সেট/চেঞ্জ", callback_data="adm_support_cfg"),
    )
    mk.add(
        types.InlineKeyboardButton("🔑 OxaPay API সেট", callback_data="adm_oxapay_cfg"),
        types.InlineKeyboardButton("💲 প্ল্যান প্রাইস পরিবর্তন", callback_data="adm_price_cfg"),
    )
    mk.add(
        types.InlineKeyboardButton("💾 Manual Backup", callback_data="adm_backup_now"),
        types.InlineKeyboardButton("♻️ Restore DB", callback_data="adm_restore_db"),
    )
    mk.add(types.InlineKeyboardButton("🏠 ইউজার মেনু", callback_data="main_menu"))
    return mk


def bot_control_markup(bot_id, from_admin=False, main_file=None):
    running = is_bot_running(bot_id)
    if main_file is None:
        _b = get_bot_record(bot_id)
        main_file = _b["main_file"] if _b else "pot.py"
    mk = types.InlineKeyboardMarkup(row_width=2)
    if running:
        mk.add(
            types.InlineKeyboardButton("⏹ Stop", callback_data=f"stop:{bot_id}"),
            types.InlineKeyboardButton("🔄 Restart", callback_data=f"restart:{bot_id}"),
        )
    else:
        mk.add(
            types.InlineKeyboardButton("▶️ Start", callback_data=f"start:{bot_id}"),
            types.InlineKeyboardButton("🔄 Re-install & Start", callback_data=f"reinstall:{bot_id}"),
        )
    mk.add(
        types.InlineKeyboardButton("📜 View Logs", callback_data=f"logs:{bot_id}"),
        types.InlineKeyboardButton("🗑 Delete Bot", callback_data=f"ask_del:{bot_id}"),
    )
    mk.add(
        types.InlineKeyboardButton(f"📝 Update {esc(main_file)}", callback_data=f"upd_py:{bot_id}"),
        types.InlineKeyboardButton("⚙️ Update Variables", callback_data=f"upd_env:{bot_id}"),
    )
    back_cb = "adm_all_bots" if from_admin else "my_bots"
    mk.add(types.InlineKeyboardButton("🔙 ফিরে যান", callback_data=back_cb))
    return mk


def bot_status_text(b):
    running = is_bot_running(b["bot_id"])
    st = "🟢 চালু (Running)" if running else "🔴 বন্ধ (Stopped)"
    pid_line = ""
    if running:
        with proc_lock:
            p = running_processes.get(b["bot_id"], {}).get("process")
            if p:
                pid_line = f"\n<b>PID:</b> <code>{p.pid}</code>"
    return (
        f"🤖 <b>বট কন্ট্রোল প্যানেল</b>\n\n"
        f"<b>বট আইডি:</b> <code>{esc(b['bot_id'])}</code>\n"
        f"<b>মালিক ID:</b> <code>{b['owner_id']}</code>\n"
        f"<b>মেইন ফাইল:</b> <code>{esc(b['main_file'])}</code>\n"
        f"<b>অবস্থা:</b> {st}{pid_line}\n"
        f"<b>Variables:</b> {len(b['env_vars'])} টি"
    )


# ----------------- কমান্ড হ্যান্ডলার -----------------
@bot.message_handler(commands=["start"])
def cmd_start(m):
    uid = m.from_user.id
    name = m.from_user.first_name or f"User_{uid}"
    ensure_user(uid, name)
    if is_banned(uid):
        return bot.reply_to(m, "🚫 আপনাকে বট ব্যবহার করা থেকে ব্যান করা হয়েছে।")
    user_states.pop(uid, None)
    bot.send_message(
        m.chat.id,
        f"🚀 <b>Telegram Bot Hosting Platform</b>\n\n"
        f"স্বাগতম <b>{esc(name)}</b>!\n"
        f"এখানে আপনি আপনার পাইথন টেলিগ্রাম বট ২৪/৭ হোস্ট করতে পারবেন।",
        reply_markup=main_menu_markup(uid)
    )


@bot.message_handler(commands=["admin"])
def cmd_admin(m):
    uid = m.from_user.id
    if not is_admin(uid):
        return bot.reply_to(m, "⛔ শুধুমাত্র এডমিনের জন্য।")
    user_states.pop(uid, None)
    bot.send_message(m.chat.id, "👑 <b>Admin Control Panel</b>\nযেকোনো অপশন বেছে নিন:", reply_markup=admin_menu_markup())


@bot.message_handler(commands=["backup"])
def cmd_backup(m):
    uid = m.from_user.id
    if not is_admin(uid):
        return bot.reply_to(m, "⛔ শুধুমাত্র এডমিনের জন্য।")
    wait_m = bot.reply_to(m, "⏳ ব্যাকআপ তৈরি হচ্ছে...")
    ok, msg = send_manual_db_backup(m.chat.id)
    if ok:
        safe_delete_message(m.chat.id, wait_m.message_id)
    else:
        safe_edit(m.chat.id, wait_m.message_id, f"❌ ব্যাকআপ ব্যর্থ: <code>{esc(msg)}</code>")


@bot.message_handler(commands=["restore"])
def cmd_restore(m):
    uid = m.from_user.id
    if not is_admin(uid):
        return bot.reply_to(m, "⛔ শুধুমাত্র এডমিনের জন্য।")
    user_states[uid] = {"step": "ADM_WAIT_RESTORE_DB"}
    bot.reply_to(
        m,
        "♻️ <b>Database Restore</b>\n\n"
        "ব্যাকআপ করা <code>.db</code> (অথবা <code>.zip</code>) ফাইলটি এখানে পাঠান।\n"
        "<i>(বাতিল করতে /cancel লিখুন)</i>"
    )


@bot.message_handler(commands=["cancel"])
def cmd_cancel(m):
    uid = m.from_user.id
    st = user_states.pop(uid, None)
    if st:
        if st.get("mode") == "new" and st.get("bot_dir"):
            shutil.rmtree(st["bot_dir"], ignore_errors=True)
        bot.reply_to(m, "❌ চলমান কাজ বাতিল করা হয়েছে।", reply_markup=main_menu_markup(uid))
    else:
        bot.reply_to(m, "বাতিল করার মতো কিছু নেই।")


# ----------------- ডিপ্লয়মেন্ট ওয়ার্কার -----------------
def deploy_new_bot_worker(chat_id, uid, state):
    bot_id = state["bot_id"]
    bot_dir = state["bot_dir"]
    main_file = state["main_file"]
    has_req = state["has_req"]
    env_vars = state["env_vars"]
    main_code = state.get("main_code", "")
    req_text = state.get("req_text", "")

    status_msg = bot.send_message(chat_id, "⏳ <b>বট সেটআপ হচ্ছে...</b>\nVenv তৈরি ও প্যাকেজ ইনস্টল করা হচ্ছে...")
    write_env_file(bot_dir, env_vars)
    ok, _, msg_or_err = setup_environment_and_install(bot_dir, has_req)

    if not ok:
        save_bot_record(bot_id, uid, bot_dir, main_file, has_req, env_vars, auto_start=False, main_code=main_code, req_text=req_text)
        safe_edit(chat_id, status_msg.message_id, f"❌ <b>প্যাকেজ ইনস্টল ব্যর্থ!</b>\n\n<pre>{esc(msg_or_err)}</pre>")
        return

    save_bot_record(bot_id, uid, bot_dir, main_file, has_req, env_vars, auto_start=True, main_code=main_code, req_text=req_text)
    started, s_msg = start_hosted_bot(bot_id)
    b = get_bot_record(bot_id)
    header = f"{msg_or_err}\n" if msg_or_err else ""
    safe_edit(
        chat_id, status_msg.message_id,
        f"{header}{'✅' if started else '⚠️'} {s_msg}\n\n{bot_status_text(b)}",
        reply_markup=bot_control_markup(bot_id)
    )


# ----------------- কলব্যাক হ্যান্ডলার -----------------
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    if not call.message:
        return
    uid = call.from_user.id
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    data = call.data

    ensure_user(uid, call.from_user.first_name or f"User_{uid}")
    if is_banned(uid):
        try:
            bot.answer_callback_query(call.id, "🚫 আপনি ব্যান হয়েছেন!", show_alert=True)
        except Exception:
            pass
        return

    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    # ---- মেইন মেনু ----
    if data == "main_menu":
        user_states.pop(uid, None)
        safe_edit(chat_id, msg_id, "🏠 <b>Main Menu</b>\nনিচের অপশন বেছে নিন:", reply_markup=main_menu_markup(uid))

    elif data == "support_menu":
        ch = get_setting("support_channel", "https://t.me/telegram")
        ad = get_setting("support_admin", "https://t.me/telegram")
        mk = types.InlineKeyboardMarkup(row_width=1)
        mk.add(
            types.InlineKeyboardButton("👨‍💻 Support Admin", url=normalize_url(ad)),
            types.InlineKeyboardButton("📢 Support Channel", url=normalize_url(ch)),
            types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="main_menu"),
        )
        safe_edit(chat_id, msg_id, "📞 <b>সাপোর্ট ও সাহায্য:</b>\nযেকোনো সমস্যায় নিচের লিংকে যোগাযোগ করুন:", reply_markup=mk)

    elif data == "my_profile":
        u = get_user(uid)
        bots_cnt = len(get_user_bots(uid))
        active = has_active_plan(uid)
        if is_admin(uid):
            plan_txt = "👑 Admin (Unlimited)"
        elif active:
            plan_txt = f"✅ সচল ({esc(u[3])})\n⏳ <b>মেয়াদ শেষ:</b> <code>{format_ts(u[4])}</code>"
        else:
            plan_txt = "❌ কোনো অ্যাক্টিভ প্ল্যান নেই"
        safe_edit(
            chat_id, msg_id,
            f"👤 <b>আপনার প্রোফাইল</b>\n\n"
            f"<b>নাম:</b> {esc(u[1])}\n"
            f"<b>TG ID:</b> <code>{uid}</code>\n"
            f"<b>মোট হোস্ট করা বট:</b> {bots_cnt} টি\n"
            f"<b>প্ল্যান অবস্থা:</b> {plan_txt}",
            reply_markup=main_menu_markup(uid)
        )

    elif data == "plans_menu":
        p1, p2 = get_plan_info("1m"), get_plan_info("1y")
        safe_edit(
            chat_id, msg_id,
            f"💳 <b>বট হোস্টিং প্ল্যানসমূহ (OxaPay Crypto):</b>\n\n"
            f"📅 <b>১ মাস প্ল্যান (30 দিন):</b> <b>${p1['usd']:.2f}</b> USD\n"
            f"📆 <b>১ বছর প্ল্যান (365 দিন):</b> <b>${p2['usd']:.2f}</b> USD\n\n"
            f"নিচের বাটনে ক্লিক করে পেমেন্ট সম্পন্ন করলেই সাথে সাথে প্ল্যান চালু হয়ে যাবে:",
            reply_markup=plans_markup()
        )

    elif data.startswith("buy_plan:"):
        plan_key = data.split(":", 1)[1]
        p = get_plan_info(plan_key)
        safe_edit(chat_id, msg_id, "⏳ OxaPay ইনভয়েস তৈরি হচ্ছে...")
        pay_url, track_id, err = create_oxapay_invoice(uid, p["usd"], p["name"], call.from_user.first_name or "User")
        if not pay_url:
            mk = types.InlineKeyboardMarkup()
            mk.add(types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="plans_menu"))
            safe_edit(chat_id, msg_id, f"❌ পেমেন্ট গেটওয়ে এরর:\n<code>{esc(err)}</code>", reply_markup=mk)
            return

        save_pending_payment(track_id, uid, plan_key, p["usd"], p["days"], chat_id, msg_id)
        mk = types.InlineKeyboardMarkup(row_width=1)
        mk.add(
            types.InlineKeyboardButton(f"💳 Pay ${p['usd']:.2f} USDT (OxaPay)", url=pay_url),
            types.InlineKeyboardButton("❌ পেমেন্ট বাতিল করুন", callback_data=f"cancel_pay:{track_id}"),
        )
        safe_edit(
            chat_id, msg_id,
            f"🪙 <b>OxaPay পেমেন্ট ইনভয়েস</b>\n\n"
            f"📦 <b>প্ল্যান:</b> {p['name']}\n"
            f"💵 <b>পরিমাণ:</b> <b>${p['usd']:.2f} USDT</b>\n"
            f"🆔 <b>Track ID:</b> <code>{esc(track_id)}</code>\n\n"
            f"👇 নিচের বাটনে ক্লিক করে পেমেন্ট করুন। পেমেন্ট কনফার্ম হলে অটোমেটিক প্ল্যান অ্যাক্টিভ হয়ে যাবে।",
            reply_markup=mk
        )
        poll_oxapay_payment(uid, track_id, plan_key, p["usd"], p["days"], chat_id, msg_id)

    elif data.startswith("cancel_pay:"):
        track_id = data.split(":", 1)[1]
        delete_pending_payment(track_id)
        safe_edit(chat_id, msg_id, "❌ পেমেন্ট রিকোয়েস্ট বাতিল করা হয়েছে।", reply_markup=main_menu_markup(uid))

    # ---- হোস্টিং ফ্লো ----
    elif data == "host_new":
        if not has_active_plan(uid):
            p1, p2 = get_plan_info("1m"), get_plan_info("1y")
            safe_edit(
                chat_id, msg_id,
                f"⚠️ <b>বট হোস্ট করতে অ্যাক্টিভ প্ল্যান প্রয়োজন!</b>\n\n"
                f"দয়া করে নিচে থেকে ১ মাস (${p1['usd']:.2f}) অথবা ১ বছর (${p2['usd']:.2f}) প্ল্যান কিনুন।",
                reply_markup=plans_markup()
            )
            return

        bot_id = f"b_{uid}_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"
        bot_dir = os.path.join(HOSTED_BOTS_DIR, str(uid), bot_id)
        os.makedirs(bot_dir, exist_ok=True)
        user_states[uid] = {
            "mode": "new", "step": "WAIT_PY", "bot_id": bot_id,
            "bot_dir": bot_dir, "main_file": "pot.py", "has_req": False,
            "env_vars": {}, "main_code": "", "req_text": ""
        }
        safe_edit(
            chat_id, msg_id,
            "📂 <b>ধাপ ১/৩: আপনার বটের <code>pot.py</code> ফাইল পাঠান</b>\n\n"
            "আপনার বটের <code>pot.py</code> (বা যেকোনো <code>.py</code>) ফাইল আপলোড করুন।\n"
            "<i>বাতিল করতে /cancel লিখুন।</i>"
        )

    elif data == "skip_req":
        st = user_states.get(uid)
        if not st or st.get("step") != "WAIT_REQ":
            return
        st["has_req"] = False
        st["req_text"] = ""
        st["step"] = "WAIT_ENV"
        mk = types.InlineKeyboardMarkup()
        mk.add(types.InlineKeyboardButton("⏭ Skip Variables", callback_data="skip_env"))
        safe_edit(
            chat_id, msg_id,
            "🔑 <b>ধাপ ৩/৩: Environment Variables পাঠান</b>\n\n"
            "নিচের ফরম্যাটে লিখে পাঠান:\n"
            "<code>BOT_TOKEN=123456:ABC-DEF</code>\n"
            "<code>ADMIN_ID=987654321</code>\n\n"
            "<i>ভেরিয়েবল না থাকলে Skip বাটনে ক্লিক করুন।</i>",
            reply_markup=mk
        )

    elif data == "skip_env":
        st = user_states.get(uid)
        if not st or st.get("step") != "WAIT_ENV":
            return
        st["env_vars"] = {}
        user_states.pop(uid, None)
        safe_edit(chat_id, msg_id, "✅ ডিপ্লয়মেন্ট শুরু হচ্ছে...")
        threading.Thread(target=deploy_new_bot_worker, args=(chat_id, uid, st), daemon=True).start()

    elif data == "my_bots":
        rows = get_user_bots(uid)
        mk = types.InlineKeyboardMarkup(row_width=1)
        if not rows:
            mk.add(
                types.InlineKeyboardButton("➕ নতুন বট হোস্ট করুন", callback_data="host_new"),
                types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="main_menu"),
            )
            safe_edit(chat_id, msg_id, "📭 আপনার কোনো হোস্ট করা বট নেই।", reply_markup=mk)
            return
        for b_id, m_file in rows:
            icon = "🟢" if is_bot_running(b_id) else "🔴"
            mk.add(types.InlineKeyboardButton(f"{icon} {m_file} ({b_id[-6:]})", callback_data=f"manage:{b_id}"))
        mk.add(types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="main_menu"))
        safe_edit(chat_id, msg_id, "🤖 <b>আপনার বটগুলোর তালিকা:</b>", reply_markup=mk)

    # ---- অ্যাডমিন প্যানেল ----
    elif data == "admin_home":
        if not is_admin(uid):
            return
        user_states.pop(uid, None)
        safe_edit(chat_id, msg_id, "👑 <b>Admin Control Panel</b>\nযেকোনো অপশন বেছে নিন:", reply_markup=admin_menu_markup())

    elif data == "adm_backup_now":
        if not is_admin(uid):
            return
        ok, msg = send_manual_db_backup(chat_id)
        if not ok:
            bot.send_message(chat_id, f"❌ ব্যাকআপ ব্যর্থ: <code>{esc(msg)}</code>")

    elif data == "adm_restore_db":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_WAIT_RESTORE_DB"}
        safe_edit(
            chat_id, msg_id,
            "♻️ <b>Database Restore</b>\n\n"
            "ব্যাকআপ করা <code>.db</code> (অথবা <code>.zip</code>) ফাইলটি এখানে পাঠান।\n"
            "<i>(বাতিল করতে /cancel লিখুন)</i>"
        )

    elif data == "adm_stats":
        if not is_admin(uid):
            return
        with db_lock:
            conn = get_db()
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            active_subs = conn.execute("SELECT COUNT(*) FROM users WHERE expires_at > ?", (time.time(),)).fetchone()[0]
            total_bots = conn.execute("SELECT COUNT(*) FROM bots").fetchone()[0]
            rev_row = conn.execute("SELECT COUNT(*), COALESCE(SUM(amount_usd), 0) FROM payments").fetchone()
            conn.close()
        running_cnt = sum(1 for b_id, _, _ in get_all_bots() if is_bot_running(b_id))
        mk = types.InlineKeyboardMarkup()
        mk.add(types.InlineKeyboardButton("🔙 Admin Menu", callback_data="admin_home"))
        safe_edit(
            chat_id, msg_id,
            f"📊 <b>সিস্টেম স্ট্যাটাস ও রিপোর্ট</b>\n\n"
            f"👥 <b>মোট ইউজার:</b> {total_users}\n"
            f"💎 <b>অ্যাক্টিভ সাবস্ক্রাইবার:</b> {active_subs}\n"
            f"🤖 <b>মোট হোস্ট করা বট:</b> {total_bots} (🟢 চালু: {running_cnt})\n"
            f"💳 <b>মোট পেমেন্ট:</b> {rev_row[0]} টি\n"
            f"💰 <b>মোট আয় (OxaPay):</b> <b>${rev_row[1]:.2f}</b> USD",
            reply_markup=mk
        )

    elif data == "adm_all_bots":
        if not is_admin(uid):
            return
        all_b = get_all_bots()
        mk = types.InlineKeyboardMarkup(row_width=1)
        if not all_b:
            mk.add(types.InlineKeyboardButton("🔙 Admin Menu", callback_data="admin_home"))
            safe_edit(chat_id, msg_id, "📭 কোনো বট হোস্ট করা নেই।", reply_markup=mk)
            return
        for b_id, owner_id, m_file in all_b[:30]:
            icon = "🟢" if is_bot_running(b_id) else "🔴"
            mk.add(types.InlineKeyboardButton(f"{icon} {m_file} | UID:{owner_id}", callback_data=f"amanage:{b_id}"))
        mk.add(types.InlineKeyboardButton("🔙 Admin Menu", callback_data="admin_home"))
        safe_edit(chat_id, msg_id, f"🤖 <b>সব হোস্ট করা বট ({len(all_b)} টি):</b>", reply_markup=mk)

    elif data == "adm_free_plan":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_FREE_UID"}
        safe_edit(chat_id, msg_id, "🎁 <b>ফ্রি প্ল্যান দিন</b>\n\nযাকে প্ল্যান দিতে চান তার <b>Telegram User ID</b> পাঠান:\n<i>(বাতিল করতে /cancel লিখুন)</i>")

    elif data.startswith("adm_grant:"):
        if not is_admin(uid):
            return
        _, target_str, plan_key = data.split(":")
        target_uid = int(target_str)
        p = get_plan_info(plan_key)
        new_exp = grant_subscription(target_uid, p["days"], f"Free ({p['name']})")
        safe_send_message(
            target_uid,
            f"🎁 <b>অভিনন্দন!</b>\nএডমিন আপনাকে <b>{p['name']}</b> ফ্রি হোস্টিং প্ল্যান দিয়েছেন!\n⏳ মেয়াদ শেষ: <code>{format_ts(new_exp)}</code>",
            reply_markup=main_menu_markup(target_uid)
        )
        safe_edit(
            chat_id, msg_id,
            f"✅ ইউজার <code>{target_uid}</code>-কে <b>{p['name']}</b> ফ্রি প্ল্যান দেওয়া হয়েছে!\n⏳ মেয়াদ: <code>{format_ts(new_exp)}</code>",
            reply_markup=admin_menu_markup()
        )

    elif data == "adm_revoke_plan":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_REVOKE_UID"}
        safe_edit(chat_id, msg_id, "❌ <b>প্ল্যান বাতিল করুন</b>\n\nইউজারের <b>Telegram ID</b> পাঠান:\n<i>(বাতিল করতে /cancel লিখুন)</i>")

    elif data == "adm_user_info":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_USER_INFO"}
        safe_edit(chat_id, msg_id, "🔍 <b>ইউজার চেক</b>\n\nইউজারের <b>Telegram ID</b> পাঠান:\n<i>(বাতিল করতে /cancel লিখুন)</i>")

    elif data == "adm_ban_toggle":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_BAN_UID"}
        safe_edit(chat_id, msg_id, "🚫 <b>Ban / Unban</b>\n\nইউজারের <b>Telegram ID</b> পাঠান:\n<i>(বাতিল করতে /cancel লিখুন)</i>")

    elif data == "adm_broadcast":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_BROADCAST"}
        safe_edit(chat_id, msg_id, "📢 <b>Broadcast Notice</b>\n\nসব ইউজারকে যে মেসেজ পাঠাতে চান তা লিখুন:\n<i>(বাতিল করতে /cancel লিখুন)</i>")

    elif data == "adm_support_cfg":
        if not is_admin(uid):
            return
        ch = get_setting("support_channel")
        ad = get_setting("support_admin")
        mk = types.InlineKeyboardMarkup(row_width=1)
        mk.add(
            types.InlineKeyboardButton("✏️ Support Admin Link বদলান", callback_data="adm_set_sup_admin"),
            types.InlineKeyboardButton("✏️ Support Channel Link বদলান", callback_data="adm_set_sup_ch"),
            types.InlineKeyboardButton("🔙 Admin Menu", callback_data="admin_home"),
        )
        safe_edit(
            chat_id, msg_id,
            f"🔗 <b>Support সেটিংস</b>\n\n"
            f"👨‍💻 <b>Admin:</b> {esc(ad)}\n"
            f"📢 <b>Channel:</b> {esc(ch)}",
            reply_markup=mk
        )

    elif data == "adm_set_sup_admin":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_SUP_ADMIN"}
        safe_edit(chat_id, msg_id, "👨‍💻 নতুন Support Admin লিংক বা <code>@username</code> পাঠান:")

    elif data == "adm_set_sup_ch":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_SUP_CH"}
        safe_edit(chat_id, msg_id, "📢 নতুন Support Channel লিংক বা <code>@username</code> পাঠান:")

    elif data == "adm_oxapay_cfg":
        if not is_admin(uid):
            return
        user_states[uid] = {"step": "ADM_OXAPAY_KEY"}
        safe_edit(chat_id, msg_id, "🔑 আপনার নতুন <b>OxaPay Merchant API Key</b> পাঠান:\n<i>(বাতিল করতে /cancel লিখুন)</i>")

    elif data == "adm_price_cfg":
        if not is_admin(uid):
            return
        p1, p2 = get_plan_price("1m"), get_plan_price("1y")
        mk = types.InlineKeyboardMarkup(row_width=1)
        mk.add(
            types.InlineKeyboardButton(f"📅 ১ মাস প্রাইস বদলান (বর্তমান: ${p1:.2f})", callback_data="adm_edit_price:1m"),
            types.InlineKeyboardButton(f"📆 ১ বছর প্রাইস বদলান (বর্তমান: ${p2:.2f})", callback_data="adm_edit_price:1y"),
            types.InlineKeyboardButton("🔙 Admin Menu", callback_data="admin_home"),
        )
        safe_edit(chat_id, msg_id, "💲 <b>প্ল্যানের দাম পরিবর্তন করুন (USD):</b>", reply_markup=mk)

    elif data.startswith("adm_edit_price:"):
        if not is_admin(uid):
            return
        pk = data.split(":", 1)[1]
        user_states[uid] = {"step": "ADM_SET_PRICE", "plan_key": pk}
        safe_edit(chat_id, msg_id, f"💲 <b>{'১ মাস' if pk == '1m' else '১ বছর'}</b> প্ল্যানের নতুন দাম USD-তে লিখুন (যেমন: <code>0.10</code> বা <code>1.00</code>):")

    # ---- বট কন্ট্রোল প্যানেল ----
    elif ":" in data:
        action, bot_id = data.split(":", 1)
        b = get_bot_record(bot_id)
        if not b or (b["owner_id"] != uid and not is_admin(uid)):
            safe_edit(chat_id, msg_id, "❌ বট পাওয়া যায়নি বা অনুমতি নেই।", reply_markup=main_menu_markup(uid))
            return

        from_adm = (action == "amanage") or (b["owner_id"] != uid and is_admin(uid))

        if action in ("manage", "amanage"):
            safe_edit(chat_id, msg_id, bot_status_text(b), reply_markup=bot_control_markup(bot_id, from_adm))

        elif action == "start":
            ok, msg = start_hosted_bot(bot_id)
            safe_edit(chat_id, msg_id, f"{'✅' if ok else '❌'} {msg}\n\n{bot_status_text(b)}", reply_markup=bot_control_markup(bot_id, from_adm))

        elif action == "stop":
            stop_hosted_bot(bot_id, update_db=True)
            safe_edit(chat_id, msg_id, f"⏹ বট বন্ধ করা হয়েছে।\n\n{bot_status_text(b)}", reply_markup=bot_control_markup(bot_id, from_adm))

        elif action == "restart":
            stop_hosted_bot(bot_id, update_db=False)
            time.sleep(0.8)
            ok, msg = start_hosted_bot(bot_id)
            safe_edit(chat_id, msg_id, f"{'🔄' if ok else '❌'} {msg}\n\n{bot_status_text(b)}", reply_markup=bot_control_markup(bot_id, from_adm))

        elif action == "reinstall":
            safe_edit(chat_id, msg_id, "⏳ প্যাকেজ রি-ইনস্টল হচ্ছে...")

            def _reinst():
                ensure_bot_ready_on_disk(b)
                ok, _, err = setup_environment_and_install(b["bot_dir"], b["has_req"])
                if not ok:
                    safe_edit(chat_id, msg_id, f"❌ ইনস্টল ব্যর্থ:\n<pre>{esc(err)}</pre>", reply_markup=bot_control_markup(bot_id, from_adm))
                    return
                started, s_msg = start_hosted_bot(bot_id)
                safe_edit(chat_id, msg_id, f"{'✅' if started else '❌'} {s_msg}\n\n{bot_status_text(b)}", reply_markup=bot_control_markup(bot_id, from_adm))

            threading.Thread(target=_reinst, daemon=True).start()

        elif action == "logs":
            log_path = os.path.join(b["bot_dir"], "logs.txt")
            if not os.path.exists(log_path) or os.path.getsize(log_path) == 0:
                return bot.send_message(chat_id, "📭 এখনো কোনো লগ নেই।")
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            tail = content[-3000:]
            while len(esc(tail)) > 3600:
                tail = tail[200:]
            bot.send_message(chat_id, f"📜 <b>Logs (<code>{esc(bot_id)}</code>):</b>\n\n<pre>{esc(tail)}</pre>")

        elif action == "upd_py":
            user_states[uid] = {"step": "WAIT_UPDATE_PY", "bot_id": bot_id}
            bot.send_message(chat_id, f"📝 <code>{esc(b['main_file'])}</code>-এর নতুন <code>.py</code> ফাইল পাঠান (বাতিল করতে /cancel):")

        elif action == "upd_env":
            user_states[uid] = {"step": "WAIT_UPDATE_ENV", "bot_id": bot_id}
            cur = "\n".join(f"{k}={v}" for k, v in b["env_vars"].items())
            prev = f"\n\nবর্তমান Variables:\n<pre>{esc(cur)}</pre>" if cur else ""
            bot.send_message(chat_id, f"⚙️ নতুন Variables <code>KEY=VALUE</code> আকারে পাঠান:{prev}")

        elif action == "ask_del":
            mk = types.InlineKeyboardMarkup(row_width=2)
            mk.add(
                types.InlineKeyboardButton("✅ হ্যাঁ, ডিলিট", callback_data=f"confirm_del:{bot_id}"),
                types.InlineKeyboardButton("❌ না", callback_data=f"manage:{bot_id}"),
            )
            safe_edit(chat_id, msg_id, f"⚠️ <code>{esc(bot_id)}</code> স্থায়ীভাবে ডিলিট করবেন?", reply_markup=mk)

        elif action == "confirm_del":
            stop_hosted_bot(bot_id, update_db=False)
            shutil.rmtree(b["bot_dir"], ignore_errors=True)
            delete_bot_record(bot_id)
            mk = types.InlineKeyboardMarkup()
            mk.add(types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="adm_all_bots" if from_adm else "my_bots"))
            safe_edit(chat_id, msg_id, "🗑 বটটি স্থায়ীভাবে ডিলিট করা হয়েছে।", reply_markup=mk)


# ----------------- ডকুমেন্ট ও টেক্সট ইনপুট -----------------
@bot.message_handler(content_types=["document"])
def handle_docs(m):
    uid = m.from_user.id
    if is_banned(uid):
        return
    st = user_states.get(uid)
    if not st:
        return

    doc = m.document
    fname = doc.file_name or ""
    step = st.get("step")

    if step == "ADM_WAIT_RESTORE_DB" and is_admin(uid):
        if not (fname.endswith(".db") or fname.endswith(".sqlite") or fname.endswith(".zip")):
            return bot.reply_to(m, "❌ দয়া করে একটি <code>.db</code> অথবা <code>.zip</code> ব্যাকআপ ফাইল পাঠান।")
        tmp_dir = tempfile.mkdtemp(prefix="hostbot_res_")
        try:
            wait_m = bot.reply_to(m, "⏳ ফাইল ডাউনলোড ও যাচাই হচ্ছে...")
            raw_bytes = bot.download_file(bot.get_file(doc.file_id).file_path)
            raw_path = os.path.join(tmp_dir, fname)
            with open(raw_path, "wb") as f:
                f.write(raw_bytes)

            db_candidate = raw_path
            if fname.endswith(".zip"):
                with zipfile.ZipFile(raw_path, "r") as zf:
                    db_names = [n for n in zf.namelist() if n.endswith(".db") or n.endswith(".sqlite")]
                    if not db_names:
                        return safe_edit(m.chat.id, wait_m.message_id, "❌ Zip ফাইলের ভেতর কোনো .db ফাইল পাওয়া যায়নি।")
                    # Zip Slip প্রতিরোধ: শুধু বেস নেইম দিয়ে নিরাপদভাবে এক্সট্র্যাক্ট করা হচ্ছে
                    safe_db_name = safe_filename(db_names[0], fallback="restore.db")
                    db_candidate = os.path.join(tmp_dir, safe_db_name)
                    with zf.open(db_names[0]) as src, open(db_candidate, "wb") as dst:
                        shutil.copyfileobj(src, dst)

            ok, err = validate_sqlite_backup(db_candidate)
            if not ok:
                return safe_edit(m.chat.id, wait_m.message_id, f"❌ {esc(err)}")

            user_states.pop(uid, None)
            safe_edit(m.chat.id, wait_m.message_id, "♻️ ডাটাবেস রিস্টোর হচ্ছে ও বটগুলো অটো-রিকভার হচ্ছে...")
            restore_database_from_file(db_candidate)
            threading.Thread(target=auto_start_all, daemon=True).start()
            safe_edit(
                m.chat.id, wait_m.message_id,
                "✅ <b>ডাটাবেস সফলভাবে রিস্টোর হয়েছে!</b>\n"
                "সব ইউজারের প্ল্যান ফিরে এসেছে এবং অ্যাক্টিভ বটগুলো ব্যাকগ্রাউন্ডে রিকভার হয়ে চালু হচ্ছে।",
                reply_markup=admin_menu_markup()
            )
        except Exception as e:
            bot.reply_to(m, f"❌ রিস্টোর করতে সমস্যা: <code>{esc(e)}</code>")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return

    if step == "WAIT_PY":
        if not fname.endswith(".py"):
            return bot.reply_to(m, "❌ দয়া করে একটি <code>.py</code> ফাইল (যেমন: <code>pot.py</code>) পাঠান।")
        fname = safe_filename(fname, fallback="pot.py")
        data = bot.download_file(bot.get_file(doc.file_id).file_path)
        os.makedirs(st["bot_dir"], exist_ok=True)
        with open(os.path.join(st["bot_dir"], fname), "wb") as f:
            f.write(data)
        st["main_file"] = fname
        st["main_code"] = data.decode("utf-8", errors="replace")
        st["step"] = "WAIT_REQ"
        mk = types.InlineKeyboardMarkup()
        mk.add(types.InlineKeyboardButton("⏭ Skip Requirements", callback_data="skip_req"))
        bot.reply_to(
            m,
            f"✅ <code>{esc(fname)}</code> সেভ হয়েছে!\n\n"
            f"📦 <b>ধাপ ২/৩: এখন <code>requirements.txt</code> ফাইল পাঠান</b>\n"
            f"<i>অতিরিক্ত লাইব্রেরি না লাগলে Skip করুন।</i>",
            reply_markup=mk
        )

    elif step == "WAIT_REQ":
        if not fname.endswith(".txt"):
            return bot.reply_to(m, "❌ দয়া করে <code>requirements.txt</code> ফাইল পাঠান অথবা Skip করুন।")
        data = bot.download_file(bot.get_file(doc.file_id).file_path)
        os.makedirs(st["bot_dir"], exist_ok=True)
        with open(os.path.join(st["bot_dir"], "requirements.txt"), "wb") as f:
            f.write(data)
        st["has_req"] = True
        st["req_text"] = data.decode("utf-8", errors="replace")
        st["step"] = "WAIT_ENV"
        mk = types.InlineKeyboardMarkup()
        mk.add(types.InlineKeyboardButton("⏭ Skip Variables", callback_data="skip_env"))
        bot.reply_to(
            m,
            "✅ <code>requirements.txt</code> সেভ হয়েছে!\n\n"
            "🔑 <b>ধাপ ৩/৩: Environment Variables পাঠান</b>\n"
            "<code>BOT_TOKEN=123456:ABC</code>\n<code>ADMIN_ID=987654321</code>\n\n"
            "<i>ভেরিয়েবল না থাকলে Skip করুন।</i>",
            reply_markup=mk
        )

    elif step == "WAIT_UPDATE_PY":
        if not fname.endswith(".py"):
            return bot.reply_to(m, "❌ দয়া করে একটি <code>.py</code> ফাইল পাঠান।")
        bot_id = st["bot_id"]
        b = get_bot_record(bot_id)
        if not b:
            user_states.pop(uid, None)
            return
        was_run = is_bot_running(bot_id)
        if was_run:
            stop_hosted_bot(bot_id, update_db=False)
        fname = safe_filename(fname, fallback=b.get("main_file") or "pot.py")
        data = bot.download_file(bot.get_file(doc.file_id).file_path)
        code_text = data.decode("utf-8", errors="replace")
        os.makedirs(b["bot_dir"], exist_ok=True)
        with open(os.path.join(b["bot_dir"], fname), "wb") as f:
            f.write(data)
        with db_lock:
            conn = get_db()
            conn.execute("UPDATE bots SET main_file=?, main_code=? WHERE bot_id=?", (fname, code_text, bot_id))
            conn.commit()
            conn.close()
        user_states.pop(uid, None)
        extra = ""
        if was_run:
            _, msg = start_hosted_bot(bot_id)
            extra = f"\n🔄 {msg}"
        bot.reply_to(m, f"✅ <code>{esc(fname)}</code> আপডেট হয়েছে!{extra}", reply_markup=bot_control_markup(bot_id))


@bot.message_handler(content_types=["text"])
def handle_texts(m):
    uid = m.from_user.id
    if is_banned(uid):
        return
    st = user_states.get(uid)
    if not st:
        return

    step = st.get("step")
    txt = (m.text or "").strip()

    if step == "WAIT_ENV":
        env_d = parse_env_text(txt)
        if not env_d:
            mk = types.InlineKeyboardMarkup()
            mk.add(types.InlineKeyboardButton("⏭ Skip Variables", callback_data="skip_env"))
            return bot.reply_to(m, "❌ সঠিক ফরম্যাটে দিন। উদাহরণ:\n<code>BOT_TOKEN=12345:ABC</code>", reply_markup=mk)
        st["env_vars"] = env_d
        user_states.pop(uid, None)
        bot.reply_to(m, f"✅ {len(env_d)} টি Variable সেভ হয়েছে। ডিপ্লয়মেন্ট শুরু হচ্ছে...")
        threading.Thread(target=deploy_new_bot_worker, args=(m.chat.id, uid, st), daemon=True).start()

    elif step == "WAIT_UPDATE_ENV":
        bot_id = st["bot_id"]
        b = get_bot_record(bot_id)
        if not b:
            user_states.pop(uid, None)
            return
        env_d = parse_env_text(txt)
        was_run = is_bot_running(bot_id)
        if was_run:
            stop_hosted_bot(bot_id, update_db=False)
        with db_lock:
            conn = get_db()
            conn.execute("UPDATE bots SET env_vars=? WHERE bot_id=?", (json.dumps(env_d), bot_id))
            conn.commit()
            conn.close()
        write_env_file(b["bot_dir"], env_d)
        user_states.pop(uid, None)
        extra = ""
        if was_run:
            _, msg = start_hosted_bot(bot_id)
            extra = f"\n🔄 {msg}"
        bot.reply_to(m, f"✅ {len(env_d)} টি Variable আপডেট হয়েছে!{extra}", reply_markup=bot_control_markup(bot_id))

    # ---- অ্যাডমিন স্টেপস ----
    elif step == "ADM_FREE_UID" and is_admin(uid):
        if not txt.isdigit():
            return bot.reply_to(m, "❌ সঠিক সংখ্যার Telegram User ID দিন:")
        target_uid = int(txt)
        user_states.pop(uid, None)
        p1, p2 = get_plan_info("1m"), get_plan_info("1y")
        mk = types.InlineKeyboardMarkup(row_width=1)
        mk.add(
            types.InlineKeyboardButton(f"🎁 ১ মাস ফ্রি দিন ({p1['days']} দিন)", callback_data=f"adm_grant:{target_uid}:1m"),
            types.InlineKeyboardButton(f"🎁 ১ বছর ফ্রি দিন ({p2['days']} দিন)", callback_data=f"adm_grant:{target_uid}:1y"),
            types.InlineKeyboardButton("❌ বাতিল", callback_data="admin_home"),
        )
        bot.reply_to(m, f"👤 User ID: <code>{target_uid}</code>\nকোন প্ল্যানটি ফ্রি দিতে চান?", reply_markup=mk)

    elif step == "ADM_REVOKE_UID" and is_admin(uid):
        if not txt.isdigit():
            return bot.reply_to(m, "❌ সঠিক Telegram ID দিন:")
        target_uid = int(txt)
        user_states.pop(uid, None)
        revoke_subscription(target_uid)
        stop_all_user_bots(target_uid)
        safe_send_message(target_uid, "⚠️ আপনার হোস্টিং প্ল্যান এডমিন কর্তৃক বাতিল করা হয়েছে।")
        bot.reply_to(m, f"✅ <code>{target_uid}</code>-এর প্ল্যান বাতিল ও সব বট বন্ধ করা হয়েছে।", reply_markup=admin_menu_markup())

    elif step == "ADM_USER_INFO" and is_admin(uid):
        if not txt.isdigit():
            return bot.reply_to(m, "❌ সঠিক Telegram ID দিন:")
        target_uid = int(txt)
        user_states.pop(uid, None)
        u = get_user(target_uid)
        if not u:
            return bot.reply_to(m, "❌ ইউজার পাওয়া যায়নি।", reply_markup=admin_menu_markup())
        b_cnt = len(get_user_bots(target_uid))
        st_ban = "🚫 Banned" if u[2] else "🟢 Active"
        plan_st = f"{esc(u[3])} (মেয়াদ: {format_ts(u[4])})" if u[4] > time.time() else "Expired / None"
        bot.reply_to(
            m,
            f"👤 <b>ইউজার তথ্য</b>\n\n"
            f"<b>নাম:</b> {esc(u[1])}\n<b>ID:</b> <code>{u[0]}</code>\n"
            f"<b>স্ট্যাটাস:</b> {st_ban}\n<b>প্ল্যান:</b> {plan_st}\n"
            f"<b>হোস্ট করা বট:</b> {b_cnt} টি\n<b>জয়েন:</b> {esc(u[5])}",
            reply_markup=admin_menu_markup()
        )

    elif step == "ADM_BAN_UID" and is_admin(uid):
        if not txt.isdigit():
            return bot.reply_to(m, "❌ সঠিক Telegram ID দিন:")
        target_uid = int(txt)
        user_states.pop(uid, None)
        if is_admin(target_uid):
            return bot.reply_to(m, "⛔ এডমিনকে ব্যান করা যাবে না।", reply_markup=admin_menu_markup())
        ensure_user(target_uid)
        u = get_user(target_uid)
        new_ban = 0 if u[2] == 1 else 1
        with db_lock:
            conn = get_db()
            conn.execute("UPDATE users SET banned=? WHERE user_id=?", (new_ban, target_uid))
            conn.commit()
            conn.close()
        if new_ban == 1:
            stop_all_user_bots(target_uid)
            safe_send_message(target_uid, "🚫 আপনাকে এডমিন ব্যান করেছেন।")
            bot.reply_to(m, f"🚫 <code>{target_uid}</code> ব্যান হয়েছে এবং তার সব বট বন্ধ করা হয়েছে।", reply_markup=admin_menu_markup())
        else:
            safe_send_message(target_uid, "✅ আপনার ব্যান তুলে নেওয়া হয়েছে!")
            bot.reply_to(m, f"✅ <code>{target_uid}</code> আনব্যান করা হয়েছে।", reply_markup=admin_menu_markup())

    elif step == "ADM_BROADCAST" and is_admin(uid):
        user_states.pop(uid, None)
        with db_lock:
            conn = get_db()
            uids = [r[0] for r in conn.execute("SELECT user_id FROM users WHERE banned=0").fetchall()]
            conn.close()
        bot.reply_to(m, f"📢 {len(uids)} জন ইউজারকে নোটিশ পাঠানো হচ্ছে...")
        sent = 0
        for t_id in uids:
            if safe_send_message(t_id, f"📢 <b>Admin Notice:</b>\n\n{txt}"):
                sent += 1
            time.sleep(0.05)
        bot.send_message(m.chat.id, f"✅ নোটিশ পাঠানো সম্পন্ন! ({sent}/{len(uids)} জন পেয়েছে)", reply_markup=admin_menu_markup())

    elif step == "ADM_SUP_ADMIN" and is_admin(uid):
        user_states.pop(uid, None)
        url = normalize_url(txt)
        if not url.startswith(("http://", "https://", "tg://")):
            return bot.reply_to(m, "❌ সঠিক লিংক বা @username দিন।", reply_markup=admin_menu_markup())
        set_setting("support_admin", url)
        bot.reply_to(m, f"✅ Support Admin Link আপডেট হয়েছে:\n{esc(url)}", reply_markup=admin_menu_markup())

    elif step == "ADM_SUP_CH" and is_admin(uid):
        user_states.pop(uid, None)
        url = normalize_url(txt)
        if not url.startswith(("http://", "https://", "tg://")):
            return bot.reply_to(m, "❌ সঠিক লিংক বা @username দিন।", reply_markup=admin_menu_markup())
        set_setting("support_channel", url)
        bot.reply_to(m, f"✅ Support Channel Link আপডেট হয়েছে:\n{esc(url)}", reply_markup=admin_menu_markup())

    elif step == "ADM_OXAPAY_KEY" and is_admin(uid):
        user_states.pop(uid, None)
        if len(txt) < 8:
            return bot.reply_to(m, "❌ সঠিক API Key নয়।", reply_markup=admin_menu_markup())
        set_setting("oxapay_api", txt)
        bot.reply_to(m, "✅ OxaPay API Key সফলভাবে আপডেট হয়েছে!", reply_markup=admin_menu_markup())

    elif step == "ADM_SET_PRICE" and is_admin(uid):
        pk = st.get("plan_key", "1m")
        try:
            val = float(txt)
            if val <= 0:
                raise ValueError
        except ValueError:
            return bot.reply_to(m, "❌ সঠিক সংখ্যা দিন (যেমন: 0.10):")
        user_states.pop(uid, None)
        set_setting("plan_1m_usd" if pk == "1m" else "plan_1y_usd", f"{val:.2f}")
        bot.reply_to(m, f"✅ প্ল্যানের নতুন দাম <b>${val:.2f}</b> USD সেট করা হয়েছে!", reply_markup=admin_menu_markup())


# ----------------- ব্যাকগ্রাউন্ড ওয়াচার -----------------
def subscription_expiry_watcher():
    while True:
        time.sleep(60)
        try:
            now_ts = time.time()
            with db_lock:
                conn = get_db()
                expired_users = conn.execute(
                    "SELECT user_id FROM users WHERE expires_at > 0 AND expires_at <= ?",
                    (now_ts,)
                ).fetchall()
                conn.close()
            for (u_id,) in expired_users:
                if is_admin(u_id):
                    continue
                stop_all_user_bots(u_id)
                revoke_subscription(u_id)
                safe_send_message(
                    u_id,
                    "⏰ <b>আপনার হোস্টিং প্ল্যানের মেয়াদ শেষ হয়ে গেছে!</b>\n\n"
                    "আপনার হোস্ট করা বটগুলো সাময়িকভাবে বন্ধ করা হয়েছে।\n"
                    "বটগুলো পুনরায় চালু করতে নতুন প্ল্যান কিনুন।",
                    reply_markup=plans_markup()
                )
        except Exception as e:
            logger.error(f"Expiry watcher error: {e}")


def auto_start_all():
    for b_id, owner_id, _ in get_all_bots():
        b = get_bot_record(b_id)
        if b and b["auto_start"] and has_active_plan(owner_id):
            logger.info(f"[AutoStart] Starting {b_id}...")
            ok, msg = start_hosted_bot(b_id)
            logger.info(f"[AutoStart] {b_id}: {ok} - {msg}")

    with db_lock:
        conn = get_db()
        pend = conn.execute(
            "SELECT track_id, user_id, plan_key, amount_usd, days, chat_id, message_id FROM pending_payments"
        ).fetchall()
        conn.close()
    for track_id, u_id, pk, usd, days, c_id, m_id in pend:
        poll_oxapay_payment(u_id, track_id, pk, usd, days, c_id, m_id)


if __name__ == "__main__":
    init_db()
    logger.info("Subscription Hosting Bot চালু হচ্ছে...")
    threading.Thread(target=auto_start_all, daemon=True).start()
    threading.Thread(target=subscription_expiry_watcher, daemon=True).start()
    logger.info("Hosting Bot রানিং! টেলিগ্রামে /start এবং /admin ব্যবহার করুন।")

    while True:
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=60, skip_pending=True)
        except Exception as e:
            logger.error(f"Polling error (5s পর পুনরায় চেষ্টা): {e}")
            time.sleep(5)
