"""gmaps bot — full button UI. no commands needed."""
import json, sqlite3, time, random, os, sys, re, threading, traceback
from pathlib import Path
from datetime import datetime, timedelta
import requests
from playwright.sync_api import sync_playwright
from rich.console import Console

# ============================================================
TELEGRAM_TOKEN = "9199776847:AAGtK_XgIkL6jL8aCFKgrnuqOFisXkXmaTM"
AUTHORIZED_USERS = [7966027018]              # your telegram user id
DB = "data/bot.db"
SESSION_DIR = Path("sessions")
SESSION_DIR.mkdir(exist_ok=True)
Path("data").mkdir(exist_ok=True)

DEFAULT_REVIEWS_PER_ACCOUNT = 5
DEFAULT_DELAY_BETWEEN = 90
DEFAULT_DELAY_ROTATE = 180
# ============================================================

console = Console()
STOP_EVENT = threading.Event()
PAUSE_EVENT = threading.Event()
WORKER_THREAD = None
WORKER_CHAT = [None]

# ---------- DB ----------
def db():
    return sqlite3.connect(DB, check_same_thread=False)

def init_db():
    con = db()
    con.executescript("""
    CREATE TABLE IF NOT EXISTS accounts (
        label TEXT PRIMARY KEY,
        email TEXT,
        password TEXT,
        reviews_done INTEGER DEFAULT 0,
        reviews_limit INTEGER DEFAULT 5,
        last_used TEXT,
        cooldown_until TEXT,
        status TEXT DEFAULT 'active'
    );
    CREATE TABLE IF NOT EXISTS links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        url TEXT UNIQUE,
        done INTEGER DEFAULT 0,
        assigned_to TEXT,
        done_at TEXT
    );
    CREATE TABLE IF NOT EXISTS review_texts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text TEXT UNIQUE,
        used_count INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT,
        line TEXT
    );
    """)
    con.commit(); con.close()

def log(line):
    console.print(line)
    con = db()
    con.execute("INSERT INTO logs (ts, line) VALUES (?,?)",
                (datetime.utcnow().isoformat(), line))
    con.commit(); con.close()

# ---------- Telegram API ----------
def tg(method, **params):
    try:
        return requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}",
            json=params, timeout=30).json()
    except Exception as e:
        console.print(f"[red]tg: {e}[/]")
        return {}

def send(chat_id, text, keyboard=None, parse_mode="Markdown"):
    for i in range(0, len(text), 4000):
        chunk = text[i:i+4000]
        params = {"chat_id": chat_id, "text": chunk, "parse_mode": parse_mode}
        if keyboard and i == 0:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        tg("sendMessage", **params)

def edit(chat_id, message_id, text, keyboard=None, parse_mode="Markdown"):
    params = {"chat_id": chat_id, "message_id": message_id,
              "text": text, "parse_mode": parse_mode}
    if keyboard is not None:
        params["reply_markup"] = {"inline_keyboard": keyboard}
    tg("editMessageText", **params)

def answer_cb(cb_id, text=""):
    tg("answerCallbackQuery", callback_query_id=cb_id, text=text)

def delete_msg(chat_id, message_id):
    tg("deleteMessage", chat_id=chat_id, message_id=message_id)

# ---------- helpers ----------
MAPS_RE = re.compile(r"https?://(?:www\.)?(?:google\.[a-z.]+/maps[^\s]*|maps\.app\.goo\.gl/[^\s]+|goo\.gl/maps/[^\s]+)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

def extract_urls(text):
    return list(dict.fromkeys(MAPS_RE.findall(text)))

def extract_email(text):
    m = EMAIL_RE.search(text)
    return m.group(0) if m else None

def back_btn(target="menu"):
    return [{"text": "◀️ Back", "callback_data": f"nav:{target}"}]

# ---------- screens ----------
def kb_menu():
    return [
        [{"text": "📊 Status", "callback_data": "nav:status"},
         {"text": "👤 Accounts", "callback_data": "nav:accounts"}],
        [{"text": "🔗 Links", "callback_data": "nav:links"},
         {"text": "📝 Reviews", "callback_data": "nav:reviews"}],
        [{"text": "⚙️ Worker", "callback_data": "nav:worker"},
         {"text": "📋 Logs", "callback_data": "nav:logs"}],
    ]

def screen_menu():
    return "*gmaps bot*\nSelect an option below.", kb_menu()

def screen_status():
    con = db()
    tl = con.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    dl = con.execute("SELECT COUNT(*) FROM links WHERE done=1").fetchone()[0]
    ta = con.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    aa = con.execute("SELECT COUNT(*) FROM accounts WHERE status='active'").fetchone()[0]
    tr = con.execute("SELECT COUNT(*) FROM review_texts").fetchone()[0]
    con.close()
    running = WORKER_THREAD is not None and WORKER_THREAD.is_alive()
    paused = PAUSE_EVENT.is_set()
    w = "🟢 running" if running else "🔴 stopped"
    if paused:
        w += " (⏸ paused)"
    return (
        f"*📊 Status*\n\n"
        f"Worker: {w}\n"
        f"Accounts: {aa}/{ta} active\n"
        f"Links: {dl}/{tl} done ({tl-dl} pending)\n"
        f"Review texts: {tr}",
        [[{"text": "🔄 Refresh", "callback_data": "nav:status"}], back_btn()]
    )

def screen_accounts():
    con = db()
    rows = con.execute("SELECT label, reviews_done, reviews_limit, status FROM accounts ORDER BY label").fetchall()
    con.close()
    if not rows:
        text = "*👤 Accounts*\n\nNo accounts yet. Tap ➕ to add one."
        kb = [[{"text": "➕ Add Account", "callback_data": "acc:add"}], back_btn()]
        return text, kb
    kb = []
    lines = ["*👤 Accounts*"]
    for r in rows:
        icon = "🟢" if r[3] == "active" else "⏸"
        kb.append([{"text": f"{icon} {r[0]}  —  {r[1]}/{r[2]}",
                    "callback_data": f"acc:view:{r[0]}"}])
    kb.append([{"text": "➕ Add Account", "callback_data": "acc:add"}])
    kb.append(back_btn())
    return "\n".join(lines + ["", "Tap an account to manage it."]), kb

def screen_account_detail(label):
    con = db()
    row = con.execute("""SELECT label,email,reviews_done,reviews_limit,status,
                         cooldown_until,last_used FROM accounts WHERE label=?""",
                      (label,)).fetchone()
    con.close()
    if not row:
        return screen_accounts()
    l, email, done, limit, status, cd, last = row
    text = (
        f"*👤 {l}*\n\n"
        f"Email: `{email}`\n"
        f"Reviews: {done}/{limit}\n"
        f"Status: {status}\n"
        f"Cooldown: {cd[:16] if cd else '—'}\n"
        f"Last used: {last[:16] if last else '—'}"
    )
    toggle_label = "⏸ Pause" if status == "active" else "▶️ Resume"
    kb = [
        [{"text": toggle_label, "callback_data": f"acc:toggle:{l}"},
         {"text": "🔄 Reset", "callback_data": f"acc:reset:{l}"}],
        [{"text": "3", "callback_data": f"acc:lim:{l}:3"},
         {"text": "5", "callback_data": f"acc:lim:{l}:5"},
         {"text": "10", "callback_data": f"acc:lim:{l}:10"},
         {"text": "20", "callback_data": f"acc:lim:{l}:20"}],
        [{"text": "🗑 Delete", "callback_data": f"acc:del:{l}"}],
        back_btn("accounts"),
    ]
    return text, kb

def screen_links():
    con = db()
    tl = con.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    dl = con.execute("SELECT COUNT(*) FROM links WHERE done=1").fetchone()[0]
    recent = con.execute("SELECT url, done, assigned_to FROM links ORDER BY id DESC LIMIT 5").fetchall()
    con.close()
    lines = [f"*🔗 Links*\n\n{dl} done / {tl} total ({tl-dl} pending)\n"]
    for r in recent:
        icon = "✅" if r[1] else "⏳"
        lines.append(f"{icon} `{r[0][:50]}` {('by '+r[2]) if r[2] else ''}")
    kb = [
        [{"text": "➕ Add Links", "callback_data": "link:add"}],
        [{"text": "🗑 Clear Done", "callback_data": "link:clear"}],
        back_btn(),
    ]
    return "\n".join(lines), kb

def screen_reviews():
    con = db()
    tr = con.execute("SELECT COUNT(*) FROM review_texts").fetchone()[0]
    recent = con.execute("SELECT text, used_count FROM review_texts ORDER BY id DESC LIMIT 5").fetchall()
    con.close()
    lines = [f"*📝 Reviews*\n\n{tr} texts in pool\n"]
    for r in recent:
        lines.append(f"• `{r[0][:60]}` (used {r[1]}x)")
    kb = [
        [{"text": "➕ Add Reviews", "callback_data": "rev:add"}],
        [{"text": "🗑 Clear All", "callback_data": "rev:clear"}],
        back_btn(),
    ]
    return "\n".join(lines), kb

def screen_worker():
    running = WORKER_THREAD is not None and WORKER_THREAD.is_alive()
    paused = PAUSE_EVENT.is_set()
    if running:
        state = "⏸ paused" if paused else "🟢 running"
    else:
        state = "🔴 stopped"
    text = f"*⚙️ Worker*\n\nState: {state}"
    kb = []
    if not running:
        kb.append([{"text": "▶️ Start", "callback_data": "wrk:run"}])
    else:
        if paused:
            kb.append([{"text": "▶️ Resume", "callback_data": "wrk:resume"}])
        else:
            kb.append([{"text": "⏸ Pause", "callback_data": "wrk:pause"}])
        kb.append([{"text": "⏹ Stop", "callback_data": "wrk:stop"}])
    kb.append([{"text": "🔄 Refresh", "callback_data": "nav:worker"}])
    kb.append(back_btn())
    return text, kb

def screen_logs():
    con = db()
    rows = con.execute("SELECT ts, line FROM logs ORDER BY id DESC LIMIT 15").fetchall()
    con.close()
    lines = ["*📋 Logs*\n"]
    for r in reversed(rows):
        lines.append(f"`{r[0][11:19]}` {r[1]}")
    if not rows:
        lines.append("_no logs_")
    return "\n".join(lines), [[{"text": "🔄 Refresh", "callback_data": "nav:logs"}], back_btn()]

SCREENS = {
    "menu": screen_menu,
    "status": screen_status,
    "accounts": screen_accounts,
    "links": screen_links,
    "reviews": screen_reviews,
    "worker": screen_worker,
    "logs": screen_logs,
}

def render(screen, *args):
    return SCREENS[screen](*args)

# ---------- PLAYWRIGHT ----------
def google_login(page, email, password, label):
    sf = SESSION_DIR / f"{label}.json"
    if sf.exists():
        try:
            page.context.add_cookies(json.loads(sf.read_text()))
        except Exception:
            pass
    page.goto("https://accounts.google.com/", wait_until="domcontentloaded")
    time.sleep(2)
    if page.locator('a[aria-label*="Google Account"]').count() > 0:
        log(f"[green]{label}: session ok[/]")
        return True, "session cached"
    try:
        page.fill('input[type="email"]', email)
        page.click('button:has-text("Next")')
        time.sleep(2)
        page.fill('input[type="password"]', password)
        page.click('button:has-text("Next")')
        time.sleep(4)
        if "challenge" in page.url or page.locator('input[type="tel"]').count() > 0:
            log(f"[red]{label}: 2FA challenge[/]")
            return False, "2FA required — login manually, then export cookie"
        sf.write_text(json.dumps(page.context.cookies()))
        log(f"[green]{label}: logged in[/]")
        return True, "logged in"
    except Exception as e:
        log(f"[red]{label}: login fail — {e}[/]")
        return False, str(e)

def post_review(page, url, text, stars=5):
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(2)
        opened = False
        for sel in ['button:has-text("Write a review")',
                    'button:has-text("Rate and review")',
                    'button[aria-label*="review" i]']:
            try:
                if page.locator(sel).count() > 0:
                    page.locator(sel).first.click(timeout=4000)
                    opened = True
                    break
            except Exception:
                continue
        if not opened:
            return False, "review btn not found"
        time.sleep(2)
        try:
            s = f'button[aria-label*="{stars} star" i]'
            if page.locator(s).count() == 0:
                s = f'div[role="radio"][aria-label*="{stars} star" i]'
            page.locator(s).first.click(timeout=4000)
        except Exception:
            pass
        filled = False
        for sel in ['textarea[aria-label*="review" i]', 'textarea', 'div[contenteditable="true"]']:
            try:
                loc = page.locator(sel).first
                loc.click(timeout=3000)
                loc.fill(text)
                filled = True
                break
            except Exception:
                continue
        if not filled:
            return False, "textbox not found"
        time.sleep(1)
        for sel in ['button:has-text("Post")', 'button:has-text("Submit")',
                    'button[aria-label="Post"]']:
            try:
                if page.locator(sel).count() > 0:
                    page.locator(sel).first.click(timeout=4000)
                    time.sleep(3)
                    return True, "ok"
            except Exception:
                continue
        return False, "post btn not found"
    except Exception as e:
        return False, f"exc: {e}"

def pick_account(con):
    now = datetime.utcnow().isoformat()
    return con.execute("""
        SELECT label, email, password, reviews_done, reviews_limit
        FROM accounts WHERE status='active'
          AND (cooldown_until IS NULL OR cooldown_until < ?)
          AND reviews_done < reviews_limit
        ORDER BY reviews_done ASC, last_used ASC LIMIT 1""", (now,)).fetchone()

def pick_link(con):
    return con.execute("SELECT id, url FROM links WHERE done=0 ORDER BY id LIMIT 1").fetchone()

def pick_review(con):
    return con.execute("SELECT id, text FROM review_texts ORDER BY used_count ASC, RANDOM() LIMIT 1").fetchone()

# ---------- worker ----------
def worker_loop(chat_id):
    log("[bold green]worker started[/]")
    send(chat_id, "🟢 Worker started")
    con = db()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True,
            args=["--disable-blink-features=AutomationControlled",
                  "--no-sandbox", "--disable-dev-shm-usage"])
        while not STOP_EVENT.is_set():
            if PAUSE_EVENT.is_set():
                time.sleep(2); continue
            acc = pick_account(con)
            if not acc:
                time.sleep(60); continue
            label, email, password, done, limit = acc
            link = pick_link(con)
            if not link:
                send(chat_id, "✅ All links done.")
                STOP_EVENT.set(); break
            lid, url = link
            rv = pick_review(con)
            if not rv:
                send(chat_id, "❌ No review texts in pool.")
                STOP_EVENT.set(); break
            rid, text = rv
            stars = random.choice([4, 5, 5, 5])
            ctx = browser.new_context(); page = ctx.new_page()
            try:
                ok_login, msg = google_login(page, email, password, label)
                if not ok_login:
                    send(chat_id, f"❌ {label}: {msg}")
                    con.execute("UPDATE accounts SET status='paused' WHERE label=?", (label,))
                    con.commit(); ctx.close(); continue
                log(f"[cyan]{label}[/] -> {url[:60]}")
                ok, msg = post_review(page, url, text, stars)
                if ok:
                    ts = datetime.utcnow().isoformat()
                    con.execute("UPDATE links SET done=1, assigned_to=?, done_at=? WHERE id=?",
                                (label, ts, lid))
                    con.execute("UPDATE review_texts SET used_count=used_count+1 WHERE id=?", (rid,))
                    con.execute("UPDATE accounts SET reviews_done=reviews_done+1, last_used=? WHERE label=?",
                                (ts, label))
                    if done + 1 >= limit:
                        cd = (datetime.utcnow() + timedelta(hours=6)).isoformat()
                        con.execute("UPDATE accounts SET cooldown_until=? WHERE label=?", (cd, label))
                    con.commit()
                    send(chat_id, f"✅ {label} → {url[:45]}\n⭐ {stars}\n📝 {text[:80]}")
                else:
                    send(chat_id, f"❌ {label} → {msg}")
                ctx.close()
            except Exception as e:
                log(f"[red]error: {e}[/]"); traceback.print_exc(); ctx.close()
            delay = random.randint(DEFAULT_DELAY_BETWEEN, DEFAULT_DELAY_BETWEEN + 60)
            for _ in range(delay):
                if STOP_EVENT.is_set(): break
                time.sleep(1)
        browser.close()
    con.close()
    log("worker stopped")
    send(chat_id, "🔴 Worker stopped")

def start_worker(chat_id):
    global WORKER_THREAD
    if WORKER_THREAD and WORKER_THREAD.is_alive():
        return "already running"
    STOP_EVENT.clear(); PAUSE_EVENT.clear()
    WORKER_THREAD = threading.Thread(target=worker_loop, args=(chat_id,), daemon=True)
    WORKER_THREAD.start()
    WORKER_CHAT[0] = chat_id
    return "started"

# ---------- state (input flows) ----------
STATE = {}

def flow_start(chat_id, mode, **data):
    STATE[chat_id] = {"mode": mode, "data": data, "buf": []}

def flow_cancel(chat_id):
    STATE.pop(chat_id, None)

def flow_active(chat_id):
    return chat_id in STATE

# ---------- callback handling ----------
def handle_callback(chat_id, message_id, data, cb_id):
    answer_cb(cb_id)

    if data.startswith("nav:"):
        target = data.split(":", 1)[1]
        text, kb = render(target)
        edit(chat_id, message_id, text, kb)
        return

    if data == "acc:add":
        flow_start(chat_id, "add_acc_email")
        edit(chat_id, message_id,
            "*➕ Add Account*\n\nStep 1/2 — send the Gmail address:",
            [[{"text": "✖ Cancel", "callback_data": "cancel"}]])
        return

    if data.startswith("acc:view:"):
        label = data.split(":", 2)[2]
        text, kb = screen_account_detail(label)
        edit(chat_id, message_id, text, kb)
        return

    if data.startswith("acc:toggle:"):
        label = data.split(":", 2)[2]
        con = db()
        cur = con.execute("SELECT status FROM accounts WHERE label=?", (label,)).fetchone()
        if cur:
            new = "paused" if cur[0] == "active" else "active"
            con.execute("UPDATE accounts SET status=? WHERE label=?", (new, label))
            con.commit()
        con.close()
        text, kb = screen_account_detail(label)
        edit(chat_id, message_id, text, kb)
        return

    if data.startswith("acc:reset:"):
        label = data.split(":", 2)[2]
        con = db()
        con.execute("UPDATE accounts SET reviews_done=0, cooldown_until=NULL WHERE label=?", (label,))
        con.commit(); con.close()
        text, kb = screen_account_detail(label)
        edit(chat_id, message_id, text, kb)
        return

    if data.startswith("acc:lim:"):
        _, _, label, n = data.split(":")
        con = db()
        con.execute("UPDATE accounts SET reviews_limit=? WHERE label=?", (int(n), label))
        con.commit(); con.close()
        text, kb = screen_account_detail(label)
        edit(chat_id, message_id, text, kb)
        return

    if data.startswith("acc:del:"):
        label = data.split(":", 2)[2]
        con = db()
        con.execute("DELETE FROM accounts WHERE label=?", (label,))
        con.commit(); con.close()
        text, kb = screen_accounts()
        edit(chat_id, message_id, text, kb)
        return

    if data == "link:add":
        flow_start(chat_id, "add_links")
        edit(chat_id, message_id,
            "*➕ Add Links*\n\nPaste any text with Google Maps URLs.\nI'll auto-extract them.\n\nTap done when finished.",
            [[{"text": "✔ Done", "callback_data": "flow:done"},
              {"text": "✖ Cancel", "callback_data": "cancel"}]])
        return

    if data == "link:clear":
        con = db()
        con.execute("UPDATE links SET done=1")
        con.commit(); con.close()
        text, kb = screen_links()
        edit(chat_id, message_id, text, kb)
        return

    if data == "rev:add":
        flow_start(chat_id, "add_reviews")
        edit(chat_id, message_id,
            "*➕ Add Reviews*\n\nPaste review texts — one per line.\n\nTap done when finished.",
            [[{"text": "✔ Done", "callback_data": "flow:done"},
              {"text": "✖ Cancel", "callback_data": "cancel"}]])
        return

    if data == "rev:clear":
        con = db()
        con.execute("DELETE FROM review_texts")
        con.commit(); con.close()
        text, kb = screen_reviews()
        edit(chat_id, message_id, text, kb)
        return

    if data == "wrk:run":
        start_worker(chat_id)
        text, kb = screen_worker()
        edit(chat_id, message_id, text, kb)
        return

    if data == "wrk:stop":
        STOP_EVENT.set(); PAUSE_EVENT.clear()
        text, kb = screen_worker()
        edit(chat_id, message_id, text, kb)
        return

    if data == "wrk:pause":
        PAUSE_EVENT.set()
        text, kb = screen_worker()
        edit(chat_id, message_id, text, kb)
        return

    if data == "wrk:resume":
        PAUSE_EVENT.clear()
        text, kb = screen_worker()
        edit(chat_id, message_id, text, kb)
        return

    if data == "flow:done":
        if not flow_active(chat_id):
            text, kb = screen_menu()
            edit(chat_id, message_id, text, kb)
            return
        mode = STATE[chat_id]["mode"]
        buf = STATE[chat_id]["buf"]
        data_acc = STATE[chat_id]["data"]
        flow_cancel(chat_id)
        con = db()
        n = 0
        if mode == "add_links":
            for u in buf:
                for url in extract_urls(u):
                    try:
                        con.execute("INSERT OR IGNORE INTO links (url) VALUES (?)", (url,))
                        n += 1
                    except Exception:
                        pass
            con.commit(); con.close()
            text, kb = screen_links()
            edit(chat_id, message_id, f"✅ Added {n} links.\n\n" + text, kb)
        elif mode == "add_reviews":
            for t in buf:
                t = t.strip()
                if t:
                    try:
                        con.execute("INSERT OR IGNORE INTO review_texts (text) VALUES (?)", (t,))
                        n += 1
                    except Exception:
                        pass
            con.commit(); con.close()
            text, kb = screen_reviews()
            edit(chat_id, message_id, f"✅ Added {n} review texts.\n\n" + text, kb)
        return

    if data == "cancel":
        flow_cancel(chat_id)
        text, kb = screen_menu()
        edit(chat_id, message_id, text, kb)
        return

    # unknown → menu
    text, kb = screen_menu()
    edit(chat_id, message_id, text, kb)

# ---------- message handling (input flows) ----------
def handle_message(chat_id, message_id, text):
    if not flow_active(chat_id):
        # not in a flow — show menu
        t, kb = screen_menu()
        send(chat_id, t, kb)
        return

    st = STATE[chat_id]
    mode = st["mode"]

    if mode == "add_acc_email":
        email = extract_email(text)
        if not email:
            send(chat_id, "❌ Couldn't find an email. Send again or tap ✖ Cancel.",
                 [[{"text": "✖ Cancel", "callback_data": "cancel"}]])
            return
        # auto label from prefix
        label = re.sub(r"[^a-z0-9_]", "", email.split("@")[0].lower())[:20] or "acc"
        con = db()
        # avoid duplicate labels
        base = label; i = 1
        while con.execute("SELECT 1 FROM accounts WHERE label=?", (label,)).fetchone():
            label = f"{base}{i}"; i += 1
        con.close()
        st["data"]["email"] = email
        st["data"]["label"] = label
        st["mode"] = "add_acc_password"
        send(chat_id,
             f"✔ Email: `{email}`\nLabel will be: `{label}`\n\n*Step 2/2 — send the password:*",
             [[{"text": "✖ Cancel", "callback_data": "cancel"}]])
        return

    if mode == "add_acc_password":
        password = text.strip()
        email = st["data"]["email"]
        label = st["data"]["label"]
        con = db()
        con.execute("INSERT OR REPLACE INTO accounts (label,email,password,reviews_limit) VALUES (?,?,?,?)",
                    (label, email, password, DEFAULT_REVIEWS_PER_ACCOUNT))
        con.commit(); con.close()
        flow_cancel(chat_id)
        send(chat_id, f"✅ Account `{label}` saved.\nTesting login in background...")
        threading.Thread(target=test_login_async, args=(chat_id, label, email, password), daemon=True).start()
        return

    if mode == "add_links":
        urls = extract_urls(text)
        if not urls:
            st["buf"].append(text)
            send(chat_id, "⚠️ No maps URLs detected in that message. Still capturing.\nTap ✔ Done when finished, or send more.")
            return
        st["buf"].append(text)
        send(chat_id, f"✔ Captured {len(urls)} URL(s). Send more or tap ✔ Done.",
             [[{"text": "✔ Done", "callback_data": "flow:done"},
               {"text": "✖ Cancel", "callback_data": "cancel"}]])
        return

    if mode == "add_reviews":
        st["buf"].append(text)
        n = len([x for x in text.splitlines() if x.strip()])
        send(chat_id, f"✔ Captured {n} line(s). Send more or tap ✔ Done.",
             [[{"text": "✔ Done", "callback_data": "flow:done"},
               {"text": "✖ Cancel", "callback_data": "cancel"}]])
        return

def test_login_async(chat_id, label, email, password):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(); page = ctx.new_page()
        try:
            ok, msg = google_login(page, email, password, label)
            if ok:
                send(chat_id, f"✅ `{label}` login works.")
            else:
                send(chat_id, f"⚠️ `{label}` login: {msg}\nAccount marked paused.",
                     [[{"text": "👤 View Accounts", "callback_data": "nav:accounts"}]])
                con = db()
                con.execute("UPDATE accounts SET status='paused' WHERE label=?", (label,))
                con.commit(); con.close()
        finally:
            ctx.close(); browser.close()

# ---------- main ----------
def get_updates(offset=None):
    params = {"timeout": 25}
    if offset is not None:
        params["offset"] = offset
    return tg("getUpdates", **params)

def main():
    if TELEGRAM_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("edit TELEGRAM_TOKEN first"); sys.exit(1)
    init_db()
    print(f"polling... authorized: {AUTHORIZED_USERS}")
    offset = None
    while True:
        try:
            r = get_updates(offset)
            if not r.get("ok"):
                time.sleep(5); continue
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    cb = upd["callback_query"]
                    uid = cb["from"]["id"]
                    chat_id = cb["message"]["chat"]["id"]
                    mid = cb["message"]["message_id"]
                    if uid not in AUTHORIZED_USERS:
                        answer_cb(cb["id"], "⛔ not authorized"); continue
                    handle_callback(chat_id, mid, cb["data"], cb["id"])
                elif "message" in upd:
                    msg = upd["message"]
                    chat_id = msg["chat"]["id"]
                    uid = msg.get("from", {}).get("id")
                    text = msg.get("text", "")
                    if uid not in AUTHORIZED_USERS:
                        send(chat_id, "⛔ not authorized"); continue
                    handle_message(chat_id, msg["message_id"], text)
        except KeyboardInterrupt:
            print("bye"); break
        except Exception as e:
            print(f"err: {e}"); time.sleep(3)

if __name__ == "__main__":
    main()
