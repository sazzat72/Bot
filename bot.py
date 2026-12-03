import os
import sys
import json
import time
import html
import shutil
import signal
import threading
import subprocess
import telebot
from telebot import types

# ================= কনফিগারেশন =================
HOST_BOT_TOKEN = "9083928456:AAHpzhaECcOln6H8bfCNCun7ZU_D1VCBfQk"  # @BotFather থেকে পাওয়া টোকেন দিন
ADMIN_IDS = [6949601657]                      # @userinfobot থেকে আপনার Telegram User ID দিন
PUBLIC_MODE = False                          # True করলে যে কেউ হোস্ট করতে পারবে (সার্ভার নিরাপত্তার জন্য False রাখাই ভালো)
# ==============================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOSTED_BOTS_DIR = os.path.join(BASE_DIR, "hosted_bots")
DB_FILE = os.path.join(BASE_DIR, "bots_db.json")

os.makedirs(HOSTED_BOTS_DIR, exist_ok=True)

bot = telebot.TeleBot(HOST_BOT_TOKEN, parse_mode="HTML")

db_lock = threading.Lock()
proc_lock = threading.Lock()

# মেমোরিতে ইউজারের বর্তমান স্টেট ও চলমান প্রসেস রাখা হবে
user_states = {}         # {user_id: {"step": "...", ...}}
running_processes = {}   # {bot_id: {"process": Popen, "log_file": file_obj}}


# ----------------- ডাটাবেস হেল্পার -----------------
def load_db():
    with db_lock:
        if not os.path.exists(DB_FILE):
            return {}
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}


def save_db(data):
    with db_lock:
        with open(DB_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)


# ----------------- অ্যাক্সেস কন্ট্রোল -----------------
def is_authorized(user_id):
    if PUBLIC_MODE:
        return True
    return user_id in ADMIN_IDS


def can_manage_bot(user_id, bot_data):
    return user_id in ADMIN_IDS or bot_data.get("owner_id") == user_id


# ----------------- ভেরিয়েবল পার্সার -----------------
def parse_env_text(text):
    env_dict = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if key:
            env_dict[key] = val
    return env_dict


def write_env_file(bot_dir, env_dict):
    env_path = os.path.join(bot_dir, ".env")
    with open(env_path, "w", encoding="utf-8") as f:
        for k, v in env_dict.items():
            f.write(f"{k}={v}\n")


# ----------------- Python / Venv হেল্পার -----------------
def get_venv_executables(bot_dir):
    venv_dir = os.path.join(bot_dir, "venv")
    if os.name == "nt":
        py_bin = os.path.join(venv_dir, "Scripts", "python.exe")
        pip_bin = os.path.join(venv_dir, "Scripts", "pip.exe")
    else:
        py_bin = os.path.join(venv_dir, "bin", "python")
        pip_bin = os.path.join(venv_dir, "bin", "pip")
    return venv_dir, py_bin, pip_bin


def setup_environment_and_install(bot_dir, has_requirements):
    """Venv তৈরি করে এবং requirements.txt থাকলে প্যাকেজ ইনস্টল করে"""
    venv_dir, py_bin, pip_bin = get_venv_executables(bot_dir)
    note = ""

    # Venv তৈরি করা (যদি না থাকে)
    if not os.path.exists(py_bin):
        res = subprocess.run(
            [sys.executable, "-m", "venv", venv_dir],
            capture_output=True,
            text=True
        )
        if res.returncode != 0 or not os.path.exists(py_bin):
            # Venv ফেইল করলে (যেমন Ubuntu তে python3-venv না থাকলে) System Python ব্যবহার করবে
            py_bin = sys.executable
            pip_cmd = [sys.executable, "-m", "pip"]
            note = "⚠️ <i>python3-venv না থাকায় System Python ব্যবহার করা হয়েছে।</i>\n"
        else:
            pip_cmd = [py_bin, "-m", "pip"]
    else:
        pip_cmd = [py_bin, "-m", "pip"]

    # Requirements ইনস্টল করা
    if has_requirements:
        req_path = os.path.join(bot_dir, "requirements.txt")
        if os.path.exists(req_path) and os.path.getsize(req_path) > 0:
            install_res = subprocess.run(
                pip_cmd + ["install", "-r", req_path],
                cwd=bot_dir,
                capture_output=True,
                text=True
            )
            if install_res.returncode != 0:
                err_out = install_res.stderr or install_res.stdout or "Unknown pip error"
                return False, py_bin, note + err_out[-1500:]

    return True, py_bin, note


# ----------------- প্রসেস ম্যানেজমেন্ট -----------------
def is_bot_running(bot_id):
    with proc_lock:
        info = running_processes.get(bot_id)
        if not info:
            return False
        proc = info["process"]
        if proc.poll() is None:
            return True
        else:
            # প্রসেস বন্ধ হয়ে গেছে, লগ ফাইল ক্লোজ করি
            try:
                info["log_file"].close()
            except Exception:
                pass
            del running_processes[bot_id]
            return False


def start_hosted_bot(bot_id):
    db = load_db()
    bot_data = db.get(bot_id)
    if not bot_data:
        return False, "বটের তথ্য ডাটাবেসে পাওয়া যায়নি।"

    if is_bot_running(bot_id):
        return True, "বটটি ইতোমধ্যেই চালু আছে।"

    bot_dir = bot_data["bot_dir"]
    main_file = bot_data["main_file"]
    main_path = os.path.join(bot_dir, main_file)

    if not os.path.exists(main_path):
        return False, f"<code>{html.escape(main_file)}</code> ফাইলটি পাওয়া যায়নি।"

    _, py_bin, _ = get_venv_executables(bot_dir)
    if not os.path.exists(py_bin):
        py_bin = sys.executable

    env = os.environ.copy()
    env.update(bot_data.get("env_vars", {}))
    env["PYTHONUNBUFFERED"] = "1"

    log_path = os.path.join(bot_dir, "logs.txt")
    log_f = open(log_path, "a", encoding="utf-8", errors="replace")
    log_f.write(f"\n--- Bot Started at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
    log_f.flush()

    kwargs = {
        "cwd": bot_dir,
        "env": env,
        "stdout": log_f,
        "stderr": subprocess.STDOUT,
    }
    if os.name != "nt":
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen([py_bin, "-u", main_file], **kwargs)
        with proc_lock:
            running_processes[bot_id] = {"process": proc, "log_file": log_f}

        bot_data["auto_start"] = True
        db[bot_id] = bot_data
        save_db(db)

        # ১ সেকেন্ড অপেক্ষা করে দেখা হচ্ছে বটটি সাথে সাথে ক্র্যাশ করল কিনা
        time.sleep(1.2)
        if not is_bot_running(bot_id):
            return False, "বটটি চালু হয়েই বন্ধ হয়ে গেছে! বিস্তারিত জানতে <b>View Logs</b> চেক করুন।"

        return True, f"বট সফলভাবে চালু হয়েছে! (PID: <code>{proc.pid}</code>)"
    except Exception as e:
        try:
            log_f.close()
        except Exception:
            pass
        return False, f"চালু করতে সমস্যা হয়েছে: <code>{html.escape(str(e))}</code>"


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
        db = load_db()
        if bot_id in db:
            db[bot_id]["auto_start"] = False
            save_db(db)
    return True


# ----------------- কিবোর্ড ও মেনু হেল্পার -----------------
def main_menu_markup():
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("➕ নতুন বট হোস্ট করুন", callback_data="host_new"),
        types.InlineKeyboardButton("🤖 আমার হোস্ট করা বটগুলো", callback_data="my_bots"),
        types.InlineKeyboardButton("❓ ব্যবহারবিধি", callback_data="help_menu"),
    )
    return markup


def bot_control_markup(bot_id):
    running = is_bot_running(bot_id)
    markup = types.InlineKeyboardMarkup(row_width=2)
    if running:
        markup.add(
            types.InlineKeyboardButton("⏹ Stop", callback_data=f"stop:{bot_id}"),
            types.InlineKeyboardButton("🔄 Restart", callback_data=f"restart:{bot_id}"),
        )
    else:
        markup.add(
            types.InlineKeyboardButton("▶️ Start", callback_data=f"start:{bot_id}"),
            types.InlineKeyboardButton("🔄 Re-install & Start", callback_data=f"reinstall:{bot_id}"),
        )

    markup.add(
        types.InlineKeyboardButton("📜 View Logs", callback_data=f"logs:{bot_id}"),
        types.InlineKeyboardButton("🗑 Delete Bot", callback_data=f"ask_del:{bot_id}"),
    )
    markup.add(
        types.InlineKeyboardButton("📝 Update pot.py", callback_data=f"upd_py:{bot_id}"),
        types.InlineKeyboardButton("⚙️ Update Variables", callback_data=f"upd_env:{bot_id}"),
    )
    markup.add(types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="my_bots"))
    return markup


def bot_status_text(bot_id, bot_data):
    running = is_bot_running(bot_id)
    status_str = "🟢 চালু (Running)" if running else "🔴 বন্ধ (Stopped)"
    pid_str = ""
    if running:
        with proc_lock:
            p = running_processes.get(bot_id, {}).get("process")
            if p:
                pid_str = f"\n<b>PID:</b> <code>{p.pid}</code>"

    env_count = len(bot_data.get("env_vars", {}))
    return (
        f"🤖 <b>বট কন্ট্রোল প্যানেল</b>\n\n"
        f"<b>বট আইডি:</b> <code>{html.escape(bot_id)}</code>\n"
        f"<b>মেইন ফাইল:</b> <code>{html.escape(bot_data.get('main_file', 'pot.py'))}</code>\n"
        f"<b>অবস্থা:</b> {status_str}{pid_str}\n"
        f"<b>Variables:</b> {env_count} টি সেট করা আছে"
    )


def safe_edit(chat_id, msg_id, text, reply_markup=None):
    try:
        bot.edit_message_text(text, chat_id, msg_id, reply_markup=reply_markup)
    except telebot.apihelper.ApiTelegramException:
        pass


# ----------------- কমান্ড হ্যান্ডলার -----------------
@bot.message_handler(commands=["start"])
def cmd_start(message):
    user_id = message.from_user.id
    if not is_authorized(user_id):
        bot.reply_to(
            message,
            f"⛔ আপনার এই বটটি ব্যবহার করার অনুমতি নেই।\nআপনার User ID: <code>{user_id}</code>"
        )
        return

    user_states.pop(user_id, None)
    bot.send_message(
        message.chat.id,
        "🚀 <b>Telegram Bot Hosting Panel</b>\n\n"
        "এই বটের মাধ্যমে আপনি সহজেই আপনার পাইথন টেলিগ্রাম বট হোস্ট করতে পারবেন।\n"
        "নিচের বাটন থেকে যেকোনো অপশন বেছে নিন:",
        reply_markup=main_menu_markup()
    )


@bot.message_handler(commands=["cancel"])
def cmd_cancel(message):
    user_id = message.from_user.id
    state = user_states.pop(user_id, None)
    if state:
        # অসমাপ্ত নতুন বটের ফোল্ডার থাকলে মুছে ফেলা
        if state.get("mode") == "new" and state.get("bot_dir"):
            shutil.rmtree(state["bot_dir"], ignore_errors=True)
        bot.reply_to(message, "❌ চলমান প্রক্রিয়াটি বাতিল করা হয়েছে।", reply_markup=main_menu_markup())
    else:
        bot.reply_to(message, "বাতিল করার মতো কোনো প্রক্রিয়া চালু নেই।")


# ----------------- ডিপ্লয়মেন্ট ওয়ার্কার (Background Thread) -----------------
def deploy_new_bot_worker(chat_id, user_id, state):
    bot_id = state["bot_id"]
    bot_dir = state["bot_dir"]
    main_file = state["main_file"]
    has_req = state["has_req"]
    env_vars = state["env_vars"]

    status_msg = bot.send_message(
        chat_id,
        "⏳ <b>বট সেটআপ হচ্ছে...</b>\nভার্চুয়াল এনভায়রনমেন্ট তৈরি এবং প্যাকেজ ইনস্টল করা হচ্ছে। অনুগ্রহ করে অপেক্ষা করুন।"
    )

    write_env_file(bot_dir, env_vars)
    ok, _, msg_or_err = setup_environment_and_install(bot_dir, has_req)

    if not ok:
        safe_edit(
            chat_id,
            status_msg.message_id,
            f"❌ <b>প্যাকেজ ইনস্টল করতে সমস্যা হয়েছে!</b>\n\n<pre>{html.escape(msg_or_err)}</pre>"
        )
        # ডাটাবেসে সেভ রাখছি যাতে ইউজার পরে ফিক্স করে চালাতে পারে
        db = load_db()
        db[bot_id] = {
            "owner_id": user_id,
            "bot_dir": bot_dir,
            "main_file": main_file,
            "has_req": has_req,
            "env_vars": env_vars,
            "auto_start": False,
        }
        save_db(db)
        return

    db = load_db()
    db[bot_id] = {
        "owner_id": user_id,
        "bot_dir": bot_dir,
        "main_file": main_file,
        "has_req": has_req,
        "env_vars": env_vars,
        "auto_start": True,
    }
    save_db(db)

    started, start_msg = start_hosted_bot(bot_id)
    db = load_db()
    bot_data = db[bot_id]

    header = f"{msg_or_err}\n" if msg_or_err else ""
    result_icon = "✅" if started else "⚠️"
    safe_edit(
        chat_id,
        status_msg.message_id,
        f"{header}{result_icon} {start_msg}\n\n{bot_status_text(bot_id, bot_data)}",
        reply_markup=bot_control_markup(bot_id)
    )


# ----------------- কলব্যাক কুয়েরি হ্যান্ডলার -----------------
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    data = call.data

    if not is_authorized(user_id):
        bot.answer_callback_query(call.id, "⛔ আপনার অনুমতি নেই!", show_alert=True)
        return

    bot.answer_callback_query(call.id)

    if data == "main_menu":
        user_states.pop(user_id, None)
        safe_edit(
            chat_id, msg_id,
            "🚀 <b>Telegram Bot Hosting Panel</b>\n\nনিচের বাটন থেকে অপশন বেছে নিন:",
            reply_markup=main_menu_markup()
        )

    elif data == "help_menu":
        help_text = (
            "📖 <b>ব্যবহারের নিয়মাবলি:</b>\n\n"
            "১. <b>নতুন বট হোস্ট করুন</b> বাটনে ক্লিক করুন।\n"
            "২. প্রথমে আপনার বটের <code>pot.py</code> (বা যেকোনো <code>.py</code>) ফাইলটি পাঠান।\n"
            "৩. এরপর <code>requirements.txt</code> ফাইলটি পাঠান (না থাকলে Skip করুন)।\n"
            "৪. এরপর আপনার বটের Variable গুলো <code>KEY=VALUE</code> আকারে পাঠান (যেমন: <code>BOT_TOKEN=1234:abcd</code>)।\n"
            "৫. সবকিছু ঠিক থাকলে বট অটোমেটিক প্যাকেজ ইনস্টল করে চালু হয়ে যাবে!\n\n"
            "যেকোনো সময় কাজ বাতিল করতে /cancel লিখুন।"
        )
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="main_menu"))
        safe_edit(chat_id, msg_id, help_text, reply_markup=markup)

    elif data == "host_new":
        bot_id = f"bot_{user_id}_{int(time.time())}"
        bot_dir = os.path.join(HOSTED_BOTS_DIR, str(user_id), bot_id)
        os.makedirs(bot_dir, exist_ok=True)

        user_states[user_id] = {
            "mode": "new",
            "step": "WAIT_PY",
            "bot_id": bot_id,
            "bot_dir": bot_dir,
            "main_file": "pot.py",
            "has_req": False,
            "env_vars": {}
        }
        safe_edit(
            chat_id, msg_id,
            "📂 <b>ধাপ ১/৩: মেইন পাইথন ফাইল পাঠান</b>\n\n"
            "অনুগ্রহ করে আপনার বটের <code>pot.py</code> (অথবা যেকোনো <code>.py</code>) ফাইলটি এখানে আপলোড করুন।\n\n"
            "<i>বাতিল করতে /cancel লিখুন।</i>"
        )

    elif data == "skip_req":
        state = user_states.get(user_id)
        if not state or state.get("step") != "WAIT_REQ":
            return
        state["has_req"] = False
        state["step"] = "WAIT_ENV"

        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("⏭ Skip Variables", callback_data="skip_env"))
        safe_edit(
            chat_id, msg_id,
            "🔑 <b>ধাপ ৩/৩: Environment Variables পাঠান</b>\n\n"
            "আপনার বটের Variable গুলো নিচের ফরম্যাটে লিখে পাঠান (একাধিক হলে আলাদা লাইনে লিখুন):\n"
            "<code>BOT_TOKEN=123456:ABC-DEF</code>\n"
            "<code>ADMIN_ID=987654321</code>\n\n"
            "<i>কোনো Variable না থাকলে Skip বাটনে ক্লিক করুন।</i>",
            reply_markup=markup
        )

    elif data == "skip_env":
        state = user_states.get(user_id)
        if not state or state.get("step") != "WAIT_ENV":
            return
        state["env_vars"] = {}
        user_states.pop(user_id, None)
        safe_edit(chat_id, msg_id, "✅ সব তথ্য নেওয়া হয়েছে। ডিপ্লয়মেন্ট শুরু হচ্ছে...")
        threading.Thread(
            target=deploy_new_bot_worker,
            args=(chat_id, user_id, state),
            daemon=True
        ).start()

    elif data == "my_bots":
        db = load_db()
        user_bots = {k: v for k, v in db.items() if can_manage_bot(user_id, v)}
        markup = types.InlineKeyboardMarkup(row_width=1)
        if not user_bots:
            markup.add(types.InlineKeyboardButton("➕ নতুন বট হোস্ট করুন", callback_data="host_new"))
            markup.add(types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="main_menu"))
            safe_edit(chat_id, msg_id, "📭 আপনার কোনো হোস্ট করা বট পাওয়া যায়নি।", reply_markup=markup)
            return

        for b_id, b_data in user_bots.items():
            icon = "🟢" if is_bot_running(b_id) else "🔴"
            label = f"{icon} {b_data.get('main_file', 'pot.py')} ({b_id[-6:]})"
            markup.add(types.InlineKeyboardButton(label, callback_data=f"manage:{b_id}"))

        markup.add(types.InlineKeyboardButton("🔙 ফিরে যান", callback_data="main_menu"))
        safe_edit(chat_id, msg_id, "🤖 <b>আপনার হোস্ট করা বটগুলোর তালিকা:</b>", reply_markup=markup)

    elif ":" in data:
        action, bot_id = data.split(":", 1)
        db = load_db()
        bot_data = db.get(bot_id)

        if not bot_data or not can_manage_bot(user_id, bot_data):
            safe_edit(chat_id, msg_id, "❌ বটটি খুঁজে পাওয়া যায়নি বা আপনার অনুমতি নেই।", reply_markup=main_menu_markup())
            return

        if action == "manage":
            safe_edit(chat_id, msg_id, bot_status_text(bot_id, bot_data), reply_markup=bot_control_markup(bot_id))

        elif action == "start":
            ok, msg = start_hosted_bot(bot_id)
            db = load_db()
            bot_data = db[bot_id]
            prefix = "✅" if ok else "❌"
            safe_edit(
                chat_id, msg_id,
                f"{prefix} {msg}\n\n{bot_status_text(bot_id, bot_data)}",
                reply_markup=bot_control_markup(bot_id)
            )

        elif action == "stop":
            stop_hosted_bot(bot_id, update_db=True)
            db = load_db()
            bot_data = db[bot_id]
            safe_edit(
                chat_id, msg_id,
                f"⏹ বটটি বন্ধ করা হয়েছে।\n\n{bot_status_text(bot_id, bot_data)}",
                reply_markup=bot_control_markup(bot_id)
            )

        elif action == "restart":
            stop_hosted_bot(bot_id, update_db=False)
            time.sleep(0.8)
            ok, msg = start_hosted_bot(bot_id)
            db = load_db()
            bot_data = db[bot_id]
            prefix = "🔄" if ok else "❌"
            safe_edit(
                chat_id, msg_id,
                f"{prefix} {msg}\n\n{bot_status_text(bot_id, bot_data)}",
                reply_markup=bot_control_markup(bot_id)
            )

        elif action == "reinstall":
            safe_edit(chat_id, msg_id, "⏳ প্যাকেজ রি-ইনস্টল ও বট চালু করা হচ্ছে...")

            def _reinstall():
                ok, _, msg_or_err = setup_environment_and_install(
                    bot_data["bot_dir"], bot_data.get("has_req", False)
                )
                if not ok:
                    safe_edit(
                        chat_id, msg_id,
                        f"❌ প্যাকেজ ইনস্টল ব্যর্থ:\n<pre>{html.escape(msg_or_err)}</pre>",
                        reply_markup=bot_control_markup(bot_id)
                    )
                    return
                started, s_msg = start_hosted_bot(bot_id)
                fresh_db = load_db()
                safe_edit(
                    chat_id, msg_id,
                    f"{'✅' if started else '❌'} {s_msg}\n\n{bot_status_text(bot_id, fresh_db[bot_id])}",
                    reply_markup=bot_control_markup(bot_id)
                )

            threading.Thread(target=_reinstall, daemon=True).start()

        elif action == "logs":
            log_path = os.path.join(bot_data["bot_dir"], "logs.txt")
            if not os.path.exists(log_path) or os.path.getsize(log_path) == 0:
                bot.send_message(chat_id, "📭 এখনো কোনো লগ তৈরি হয়নি।")
                return

            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()

            log_tail = content[-3000:]
            while len(html.escape(log_tail)) > 3600:
                log_tail = log_tail[200:]

            bot.send_message(
                chat_id,
                f"📜 <b>সর্বশেষ লগ (<code>{html.escape(bot_id)}</code>):</b>\n\n"
                f"<pre>{html.escape(log_tail)}</pre>"
            )

        elif action == "upd_py":
            user_states[user_id] = {"mode": "update_py", "step": "WAIT_UPDATE_PY", "bot_id": bot_id}
            bot.send_message(
                chat_id,
                f"📝 <b>{html.escape(bot_data['main_file'])} আপডেট করুন</b>\n\n"
                "আপনার নতুন <code>.py</code> ফাইলটি পাঠান। (বাতিল করতে /cancel লিখুন)"
            )

        elif action == "upd_env":
            user_states[user_id] = {"mode": "update_env", "step": "WAIT_UPDATE_ENV", "bot_id": bot_id}
            current_env = "\n".join(f"{k}={v}" for k, v in bot_data.get("env_vars", {}).items())
            env_preview = f"\n\nবর্তমান Variables:\n<pre>{html.escape(current_env)}</pre>" if current_env else ""
            bot.send_message(
                chat_id,
                f"⚙️ <b>Variables আপডেট করুন</b>\n\n"
                "নতুন করে সব Variable <code>KEY=VALUE</code> আকারে পাঠান।{env_preview}\n\n"
                "<i>(বাতিল করতে /cancel লিখুন)</i>".format(env_preview=env_preview)
            )

        elif action == "ask_del":
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("✅ হ্যাঁ, ডিলিট করুন", callback_data=f"confirm_del:{bot_id}"),
                types.InlineKeyboardButton("❌ না, ফিরে যান", callback_data=f"manage:{bot_id}"),
            )
            safe_edit(
                chat_id, msg_id,
                f"⚠️ আপনি কি নিশ্চিত যে <code>{html.escape(bot_id)}</code> বটটি স্থায়ীভাবে ডিলিট করতে চান?",
                reply_markup=markup
            )

        elif action == "confirm_del":
            stop_hosted_bot(bot_id, update_db=False)
            shutil.rmtree(bot_data["bot_dir"], ignore_errors=True)
            db.pop(bot_id, None)
            save_db(db)
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("🤖 আমার বটগুলো", callback_data="my_bots"))
            safe_edit(chat_id, msg_id, "🗑 বটটি স্থায়ীভাবে ডিলিট করা হয়েছে।", reply_markup=markup)


# ----------------- ফাইল ও টেক্সট ইনপুট হ্যান্ডলার -----------------
@bot.message_handler(content_types=["document"])
def handle_documents(message):
    user_id = message.from_user.id
    if not is_authorized(user_id):
        return

    state = user_states.get(user_id)
    if not state:
        return

    doc = message.document
    filename = doc.file_name or ""
    step = state.get("step")

    # ধাপ ১: pot.py বা যেকোনো .py ফাইল গ্রহণ
    if step == "WAIT_PY":
        if not filename.endswith(".py"):
            bot.reply_to(message, "❌ অনুগ্রহ করে একটি সঠিক <code>.py</code> ফাইল পাঠান (যেমন: <code>pot.py</code>)।")
            return

        file_info = bot.get_file(doc.file_id)
        downloaded = bot.download_file(file_info.file_path)

        save_name = filename
        save_path = os.path.join(state["bot_dir"], save_name)
        with open(save_path, "wb") as f:
            f.write(downloaded)

        state["main_file"] = save_name
        state["step"] = "WAIT_REQ"

        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("⏭ Skip Requirements", callback_data="skip_req"))
        bot.reply_to(
            message,
            f"✅ <code>{html.escape(save_name)}</code> ফাইলটি সেভ হয়েছে!\n\n"
            "📦 <b>ধাপ ২/৩: requirements.txt ফাইল পাঠান</b>\n"
            "এখন আপনার বটের <code>requirements.txt</code> ফাইলটি পাঠান।\n\n"
            "<i>কোনো অতিরিক্ত লাইব্রেরি না লাগলে নিচের Skip বাটনে ক্লিক করুন।</i>",
            reply_markup=markup
        )

    # ধাপ ২: requirements.txt ফাইল গ্রহণ
    elif step == "WAIT_REQ":
        if not filename.endswith(".txt"):
            bot.reply_to(message, "❌ অনুগ্রহ করে <code>requirements.txt</code> (একটি <code>.txt</code> ফাইল) পাঠান অথবা Skip করুন।")
            return

        file_info = bot.get_file(doc.file_id)
        downloaded = bot.download_file(file_info.file_path)

        req_path = os.path.join(state["bot_dir"], "requirements.txt")
        with open(req_path, "wb") as f:
            f.write(downloaded)

        state["has_req"] = True
        state["step"] = "WAIT_ENV"

        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("⏭ Skip Variables", callback_data="skip_env"))
        bot.reply_to(
            message,
            "✅ <code>requirements.txt</code> ফাইলটি সেভ হয়েছে!\n\n"
            "🔑 <b>ধাপ ৩/৩: Environment Variables পাঠান</b>\n"
            "আপনার বটের Variable গুলো নিচের ফরম্যাটে লিখে পাঠান (একাধিক হলে আলাদা লাইনে):\n"
            "<code>BOT_TOKEN=123456:ABC-DEF</code>\n"
            "<code>ADMIN_ID=987654321</code>\n\n"
            "<i>কোনো Variable না থাকলে Skip বাটনে ক্লিক করুন।</i>",
            reply_markup=markup
        )

    # বিদ্যমান বটের pot.py আপডেট করা
    elif step == "WAIT_UPDATE_PY":
        if not filename.endswith(".py"):
            bot.reply_to(message, "❌ অনুগ্রহ করে একটি <code>.py</code> ফাইল পাঠান।")
            return

        bot_id = state["bot_id"]
        db = load_db()
        bot_data = db.get(bot_id)
        if not bot_data:
            user_states.pop(user_id, None)
            return

        was_running = is_bot_running(bot_id)
        if was_running:
            stop_hosted_bot(bot_id, update_db=False)

        file_info = bot.get_file(doc.file_id)
        downloaded = bot.download_file(file_info.file_path)

        save_path = os.path.join(bot_data["bot_dir"], filename)
        with open(save_path, "wb") as f:
            f.write(downloaded)

        bot_data["main_file"] = filename
        db[bot_id] = bot_data
        save_db(db)
        user_states.pop(user_id, None)

        if was_running:
            ok, msg = start_hosted_bot(bot_id)
            extra = f"\n🔄 বট পুনরায় চালু করা হয়েছে: {msg}"
        else:
            extra = ""

        bot.reply_to(
            message,
            f"✅ <code>{html.escape(filename)}</code> সফলভাবে আপডেট হয়েছে!{extra}",
            reply_markup=bot_control_markup(bot_id)
        )


@bot.message_handler(content_types=["text"])
def handle_text(message):
    user_id = message.from_user.id
    if not is_authorized(user_id):
        return

    state = user_states.get(user_id)
    if not state:
        return

    step = state.get("step")

    # ধাপ ৩: Variables গ্রহণ
    if step == "WAIT_ENV":
        env_dict = parse_env_text(message.text)
        if not env_dict:
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("⏭ Skip Variables", callback_data="skip_env"))
            bot.reply_to(
                message,
                "❌ সঠিক ফরম্যাটে Variable দিন। উদাহরণ:\n<code>BOT_TOKEN=12345:abc</code>",
                reply_markup=markup
            )
            return

        state["env_vars"] = env_dict
        user_states.pop(user_id, None)
        bot.reply_to(message, f"✅ {len(env_dict)} টি Variable সেভ হয়েছে। ডিপ্লয়মেন্ট শুরু হচ্ছে...")
        threading.Thread(
            target=deploy_new_bot_worker,
            args=(message.chat.id, user_id, state),
            daemon=True
        ).start()

    # বিদ্যমান বটের Variables আপডেট করা
    elif step == "WAIT_UPDATE_ENV":
        bot_id = state["bot_id"]
        db = load_db()
        bot_data = db.get(bot_id)
        if not bot_data:
            user_states.pop(user_id, None)
            return

        env_dict = parse_env_text(message.text)
        was_running = is_bot_running(bot_id)
        if was_running:
            stop_hosted_bot(bot_id, update_db=False)

        bot_data["env_vars"] = env_dict
        db[bot_id] = bot_data
        save_db(db)
        write_env_file(bot_data["bot_dir"], env_dict)
        user_states.pop(user_id, None)

        if was_running:
            ok, msg = start_hosted_bot(bot_id)
            extra = f"\n🔄 বট পুনরায় চালু হয়েছে: {msg}"
        else:
            extra = ""

        bot.reply_to(
            message,
            f"✅ {len(env_dict)} টি Variable আপডেট হয়েছে!{extra}",
            reply_markup=bot_control_markup(bot_id)
        )


# ----------------- অটো-স্টার্ট (হোস্টিং বট চালু হওয়ার সময়) -----------------
def auto_start_previous_bots():
    db = load_db()
    for bot_id, bot_data in db.items():
        if bot_data.get("auto_start"):
            print(f"[AutoStart] Starting {bot_id}...")
            ok, msg = start_hosted_bot(bot_id)
            print(f"[AutoStart] {bot_id}: {ok} - {msg}")


if __name__ == "__main__":
    if HOST_BOT_TOKEN == "YOUR_HOST_BOT_TOKEN_HERE":
        print("Error: অনুগ্রহ করে host_bot.py এর ভেতরে HOST_BOT_TOKEN বসান!")
        sys.exit(1)

    print("🤖 Hosting Bot চালু হচ্ছে...")
    auto_start_previous_bots()
    print("✅ Hosting Bot এখন রানিং! টেলিগ্রামে /start পাঠান।")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
