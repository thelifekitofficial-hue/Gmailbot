"""gmaps review bot — frame-aware, no role=dialog dependency, robust star & post."""
import json, sqlite3, time, random, os, sys, re, threading, traceback
from pathlib import Path
from datetime import datetime, timezone
import requests
from playwright.sync_api import sync_playwright
import logging

# ============================================================
TELEGRAM_TOKEN = "9199776847:AAGtK_XgIkL6jL8aCFKgrnuqOFisXkXmaTM"
AUTHORIZED_USERS = [7966027018, 8917110967]
DB = "data/bot.db"
SESSION_DIR = Path("sessions")
SESSION_DIR.mkdir(exist_ok=True)
Path("data").mkdir(exist_ok=True)
LOG_FILE = Path("data/bot.log")
# ============================================================

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format='%(asctime)s - %(message)s',
    datefmt='%H:%M:%S'
)

def log(msg):
    print(msg, flush=True)
    try: logging.info(msg)
    except Exception: pass

# ---------- review pools ----------
REVIEWS = {
    "hotel": [
        "Amazing stay! The rooms were clean, the staff was incredibly welcoming, and the view was spectacular. 5 stars!",
        "Excellent service and very comfortable beds. Will definitely stay here again on my next trip.",
        "Great location and fantastic amenities. The breakfast buffet was delicious and the pool was well-maintained.",
        "Beautiful hotel with a very helpful staff. Check-in was smooth and the room was spotless.",
        "Loved every moment of our stay. The hospitality here is top-notch. Highly recommend!"
    ],
    "cafe": [
        "The coffee here is absolutely perfect! Great ambiance and very friendly baristas. Highly recommend.",
        "Cozy spot with delicious pastries and great music. The perfect place to get some work done or catch up with friends.",
        "Best latte in town! The staff is super nice and the vibe is very relaxing. Love this place.",
        "A hidden gem. The espresso is rich and flavorful, and the seating is very comfortable. Will be back!",
        "Great vibe, fast service, and the coffee tastes amazing. Their croissants are a must-try."
    ],
    "shop": [
        "Great selection of products and very helpful staff. Found exactly what I was looking for.",
        "The store is clean, well-organized, and has a fantastic variety. Prices are very reasonable.",
        "Excellent customer service! The staff went above and beyond to help me find the right item.",
        "Love shopping here. They always have the latest items in stock and the checkout is super fast.",
        "Very well-stocked and the employees are incredibly polite. Highly recommended for your shopping needs."
    ],
    "restaurant": [
        "The food here is absolutely delicious! The flavors are rich and the portions are generous. Highly recommend.",
        "Amazing dining experience. The service was top-notch and the atmosphere was very welcoming.",
        "Everything we ordered was fantastic. Fresh ingredients and great presentation. Will definitely come back.",
        "Best meal I've had in a long time. The chef really knows what they're doing. 5 stars all the way.",
        "Great place for dinner! The menu has something for everyone and the staff is very attentive."
    ]
}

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
        last_used TEXT,
        status TEXT DEFAULT 'active'
    );
    """)
    con.commit(); con.close()

# ---------- Telegram API ----------
def tg(method, **params):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}", json=params, timeout=30)
        data = r.json()
        if not data.get("ok"):
            print(f"TG API ERROR [{method}]: {data}", flush=True)
            log(f"TG API ERROR [{method}]: {data}")
        return data
    except Exception as e:
        print(f"TG HTTP ERROR [{method}]: {e}", flush=True)
        log(f"TG HTTP ERROR [{method}]: {e}")
        return {}

def send(chat_id, text, keyboard=None, parse_mode="Markdown"):
    res = None
    for i in range(0, len(text), 4000):
        params = {"chat_id": chat_id, "text": text[i:i+4000], "parse_mode": parse_mode}
        if keyboard and i == 0:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        r = tg("sendMessage", **params)
        if i == 0: res = r
    return res

def edit(chat_id, message_id, text, keyboard=None, parse_mode="Markdown"):
    if not message_id: return
    params = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": parse_mode}
    if keyboard is not None:
        params["reply_markup"] = {"inline_keyboard": keyboard}
    tg("editMessageText", **params)

def send_photo(chat_id, photo_path, caption=""):
    try:
        with open(photo_path, "rb") as f:
            requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto",
                          data={"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "Markdown"},
                          files={"photo": f}, timeout=60)
    except Exception as e:
        log(f"photo fail: {e}")

def answer_cb(cb_id, text=""):
    tg("answerCallbackQuery", callback_query_id=cb_id, text=text)

def parse_cookies(content):
    cookies = []
    if content.strip().startswith("["):
        try: return json.loads(content)
        except: return []
    elif "# Netscape HTTP Cookie File" in content or "\t" in content:
        for line in content.splitlines():
            if line.startswith("#") or not line.strip(): continue
            parts = line.split("\t")
            if len(parts) >= 7:
                cookies.append({
                    "domain": parts[0], "path": parts[2], "secure": parts[3].upper() == "TRUE",
                    "expires": float(parts[4]) if parts[4].replace('.','',1).isdigit() else 0,
                    "name": parts[5], "value": parts[6],
                    "httpOnly": False, "sameSite": "Lax"
                })
    return cookies

# ---------- state ----------
USER_STATE = {}

# ---------- Playwright Helpers ----------
def dismiss_google_consent(page):
    try: page.wait_for_timeout(500)
    except: pass
    selectors = [
        'button:has-text("Accept all")',
        'button:has-text("I agree")',
        'button:has-text("Accept")',
        'button:has-text("Alles accepteren")',
        'div[role="button"]:has-text("Accept all")'
    ]
    for sel in selectors:
        try:
            locs = page.locator(sel)
            for i in range(locs.count()):
                el = locs.nth(i)
                if el.is_visible():
                    el.click(timeout=2000)
                    time.sleep(1)
                    return True
        except Exception:
            continue
    return False

def load_cookies(ctx, cookies):
    clean = []
    for c in cookies:
        try:
            ss = c.get("sameSite", "Lax")
            if ss not in ("Strict", "Lax", "None"):
                ss = "Lax"
            nc = {
                "name": str(c["name"]),
                "value": str(c["value"]),
                "domain": str(c.get("domain", ".google.com")),
                "path": str(c.get("path", "/")),
                "secure": bool(c.get("secure", False)),
                "httpOnly": bool(c.get("httpOnly", False)),
                "sameSite": ss
            }
            exp = c.get("expires")
            if exp and exp > 0:
                nc["expires"] = float(exp)
            clean.append(nc)
        except Exception:
            continue
    try:
        ctx.add_cookies(clean)
    except Exception:
        for nc in clean:
            try: ctx.add_cookies([nc])
            except: pass

def google_login(page, label):
    sf = SESSION_DIR / f"{label}.json"
    if not sf.exists():
        return False, "No cookie file found"
    try:
        cookies = json.loads(sf.read_text())
        load_cookies(page.context, cookies)
    except Exception as e:
        return False, f"cookie load error: {e}"

    log("Checking Google session on www.google.com...")
    page.goto("https://www.google.com/", wait_until="domcontentloaded", timeout=20000)
    time.sleep(2)
    dismiss_google_consent(page)

    if (page.locator('a[aria-label*="Google Account"]').count() > 0 or
        page.locator('a[aria-label*="Google account"]').count() > 0 or
        page.locator('img[alt*="Profile"]').count() > 0 or
        page.locator('a[href*="SignOutOptions"]').count() > 0):
        return True, "session ok"
    if "accounts.google.com" in page.url:
        return False, "not logged in (redirected to sign in)"
    return False, "session check failed — cookies may be expired"

def find_first_visible(page, selectors):
    for frame in page.frames:
        for sel in selectors:
            try:
                locs = frame.locator(sel)
                for i in range(locs.count()):
                    el = locs.nth(i)
                    try:
                        if el.is_visible():
                            return el, sel
                    except Exception:
                        continue
            except Exception:
                continue
    return None, None

def find_modal_frame(page):
    """Find frame that contains review modal (textarea or Post button)."""
    for frame in page.frames:
        try:
            ok = frame.evaluate("""() => {
                const hasTextarea = document.querySelector('textarea, [contenteditable="plaintext-only"], [contenteditable="true"], [role="textbox"]');
                if (hasTextarea) {
                    const r = hasTextarea.getBoundingClientRect();
                    if (r.width > 50 && r.height > 20) return true;
                }
                const btns = Array.from(document.querySelectorAll('button'));
                for (const b of btns) {
                    const txt = (b.innerText || '').trim().toLowerCase();
                    if ((txt === 'post' || txt === 'submit') && b.getBoundingClientRect().width > 0) return true;
                }
                return false;
            }""")
            if ok:
                return frame
        except Exception:
            continue
    return None

def js_select_stars(frame, stars=5):
    js = """
    (stars) => {
      // 1. aria-label / data-rating
      const sels = [
        `[aria-label="${stars} stars"]`,
        `[aria-label="${stars} star"]`,
        `[aria-label*="${stars} star" i]`,
        `[aria-label*="${stars} stars" i]`,
        `[data-rating="${stars}"]`,
        `[data-value="${stars}"]`
      ];
      for (const sel of sels) {
        const els = Array.from(document.querySelectorAll(sel)).filter(e => {
          const r = e.getBoundingClientRect();
          return r.width > 0 && r.height > 0;
        });
        if (els.length) {
          els[0].scrollIntoView({block: 'center'});
          els[0].click();
          els[0].dispatchEvent(new MouseEvent('mousedown', {bubbles:true}));
          els[0].dispatchEvent(new MouseEvent('mouseup', {bubbles:true}));
          return 'aria:' + sel + ' count=' + els.length;
        }
      }
      // 2. role=radio
      const radios = Array.from(document.querySelectorAll('[role="radio"]')).filter(e => {
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      });
      if (radios.length >= stars) {
        const target = radios[stars - 1];
        target.scrollIntoView({block: 'center'});
        target.click();
        return 'radio_nth:' + radios.length;
      }
      // 3. row of 5 sibling elements near top of modal (star icons)
      const all = Array.from(document.querySelectorAll('button, div[role="button"], span[role="radio"], div[jsaction], span[jsaction]')).filter(e => {
        const r = e.getBoundingClientRect();
        return r.width >= 15 && r.width <= 60 && r.height >= 15 && r.height <= 60;
      });
      const rows = {};
      for (const e of all) {
        const r = e.getBoundingClientRect();
        const key = Math.round(r.top / 15);
        if (!rows[key]) rows[key] = [];
        rows[key].push({e, r});
      }
      for (const key in rows) {
        const row = rows[key];
        if (row.length >= 5) {
          row.sort((a,b) => a.r.left - b.r.left);
          // ensure evenly spaced
          const target = row[stars - 1].e;
          target.click();
          return 'row_nth:' + row.length;
        }
      }
      return null;
    }
    """
    for fr in (frame,):
        try:
            res = fr.evaluate(js, stars)
            if res:
                log(f"JS star result: {res}")
                return res
        except Exception as e:
            log(f"js_select_stars err: {e}")
    return None

def js_fill_textbox(frame, text):
    js = """
    (text) => {
      const sels = [
        'textarea[placeholder*="Share details" i]',
        'textarea[aria-label*="Share details" i]',
        'textarea[placeholder*="review" i]',
        'textarea[aria-label*="review" i]',
        'textarea[jsname="YPqjbf"]',
        'textarea',
        'div[contenteditable="plaintext-only"]',
        'div[contenteditable="true"]',
        '[contenteditable="plaintext-only"]',
        '[contenteditable="true"]',
        '[role="textbox"]'
      ];
      for (const sel of sels) {
        const els = Array.from(document.querySelectorAll(sel));
        for (const el of els) {
          const r = el.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) {
            el.focus();
            el.click();
            if (el.tagName.toLowerCase() === 'textarea' || el.tagName.toLowerCase() === 'input') {
              const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set
                           || Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
              if (setter) setter.call(el, text); else el.value = text;
            } else {
              el.innerText = '';
              document.execCommand('insertText', false, text);
              if (!el.innerText || el.innerText.trim() === '') {
                el.innerText = text;
              }
            }
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            return sel;
          }
        }
      }
      return null;
    }
    """
    try:
        res = frame.evaluate(js, text)
        if res:
            log(f"JS filled textbox via: {res}")
            return res
    except Exception as e:
        log(f"js_fill err: {e}")
    return None

def js_click_post(frame):
    js = """
    () => {
      const btns = Array.from(document.querySelectorAll('button, div[role="button"]'));
      for (const b of btns) {
        const txt = (b.innerText || '').trim().toLowerCase();
        if (txt === 'post' || txt === 'submit' || txt === 'publish') {
          const r = b.getBoundingClientRect();
          if (r.width === 0 || r.height === 0) continue;
          const disabled = b.disabled || b.getAttribute('aria-disabled') === 'true' || (b.className||'').toLowerCase().includes('disabled');
          if (!disabled) {
            b.click();
            b.dispatchEvent(new MouseEvent('click', {bubbles:true}));
            return 'clicked:' + txt;
          } else {
            return 'disabled:' + txt;
          }
        }
      }
      return null;
    }
    """
    try:
        return frame.evaluate(js)
    except Exception as e:
        return f"err:{e}"

def post_review(page, url, text, stars=5):
    try:
        log(f"Opening review link: {url[:80]}")
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)
        dismiss_google_consent(page)
        time.sleep(2)

        # 1. Click "Write a review"
        btn_sels = [
            'button:has-text("Write a review")',
            'button:has-text("Rate and review")',
            'button:has-text("Review")',
            'button[aria-label*="review" i]',
            'div[role="button"][aria-label*="review" i]'
        ]
        btn, used = find_first_visible(page, btn_sels)
        if not btn:
            return False, "review btn not found"
        btn.click(timeout=4000)
        log(f"Clicked review button via: {used}")

        # move mouse away so tooltip won't open
        try: page.mouse.move(5, 5)
        except: pass

        # 2. Wait for modal (textarea/Post) to appear
        frame = None
        deadline = time.time() + 15
        while time.time() < deadline:
            frame = find_modal_frame(page)
            if frame:
                break
            time.sleep(1)
        if not frame:
            return False, "review dialog not found"

        log(f"Modal frame found: {frame.url[:60]}")
        time.sleep(1)

        # 3. Fill textbox
        filled = js_fill_textbox(frame, text)
        if not filled:
            # fallback: playwright locator in frame
            tb, tb_sel = None, None
            for sel in ['textarea[placeholder*="Share details" i]', 'textarea', '[contenteditable="plaintext-only"]', '[contenteditable="true"]']:
                try:
                    loc = frame.locator(sel)
                    for i in range(loc.count()):
                        el = loc.nth(i)
                        if el.is_visible():
                            tb, tb_sel = el, sel
                            break
                    if tb: break
                except Exception:
                    continue
            if not tb:
                return False, "textbox not found"
            try:
                tb.click(timeout=3000, force=True)
                tb.fill(text, timeout=3000)
                log(f"Playwright filled textbox via: {tb_sel}")
            except Exception:
                try: page.keyboard.type(text, delay=10)
                except Exception: return False, "textbox fill failed"
        time.sleep(1)

        # 4. Select 5 stars
        star_res = js_select_stars(frame, stars)
        if not star_res:
            # fallback playwright locator
            for sel in [f'[aria-label="{stars} stars"]', f'[aria-label*="{stars} star" i]', f'[data-rating="{stars}"]']:
                try:
                    loc = frame.locator(sel)
                    for i in range(loc.count()):
                        el = loc.nth(i)
                        if el.is_visible():
                            el.click(timeout=2000, force=True)
                            star_res = sel
                            log(f"Playwright star clicked: {sel}")
                            break
                    if star_res: break
                except Exception:
                    continue
        if not star_res:
            log("WARNING: stars not clicked")

        time.sleep(1)

        # 5. Wait for Post enabled & click
        for attempt in range(15):
            res = js_click_post(frame)
            if res and res.startswith("clicked:"):
                log(f"Post clicked: {res}")
                time.sleep(4)
                return True, "ok"
            # retry stars on disabled
            if res and res.startswith("disabled:") and attempt in (2, 5, 8):
                js_select_stars(frame, stars)
                time.sleep(1)
            time.sleep(1)

        # debug dump
        try:
            dbg = frame.evaluate("""() => {
                const btns = Array.from(document.querySelectorAll('button')).filter(b => /post|submit/i.test(b.innerText||''));
                return btns.map(b => ({txt:b.innerText, dis:b.disabled, aria:b.getAttribute('aria-disabled'), r:b.getBoundingClientRect().width}));
            }""")
            log(f"Post btn debug: {dbg}")
        except Exception:
            pass

        return False, "post btn not found or disabled"

    except Exception as e:
        return False, f"exc: {e}"

# ---------- Account Rotation ----------
def get_next_account():
    con = db()
    acc = con.execute("SELECT label FROM accounts WHERE status='active' ORDER BY last_used ASC NULLS FIRST LIMIT 1").fetchone()
    con.close()
    return acc

# ---------- Worker ----------
def update_prog(chat_id, mid, text):
    if mid: edit(chat_id, mid, text)
    log(text.replace("*","").replace("⏳","").replace("✅","").replace("❌","").strip())

def do_review_async(chat_id, link, category, custom_text=None):
    def wrapper():
        try:
            _do_review(chat_id, link, category, custom_text)
        except Exception:
            err = traceback.format_exc()
            log(f"WORKER CRASH:\n{err}")
            send(chat_id, f"❌ *Bot crashed!*\n\n```\n{err[-800:]}\n```")
    threading.Thread(target=wrapper, daemon=True).start()

def _do_review(chat_id, link, category, custom_text):
    acc = get_next_account()
    if not acc:
        send(chat_id, "❌ No active Gmail accounts available. Please add one first via /start menu.")
        return
    label = acc[0]

    text = custom_text if category == "custom" else random.choice(REVIEWS.get(category, REVIEWS["restaurant"]))

    msg = send(chat_id, f"⏳ Initializing for `{label}`...")
    mid = msg.get("result", {}).get("message_id") if msg else None
    screenshot_path = f"data/shot_{chat_id}_{int(time.time())}.png"

    with sync_playwright() as p:
        update_prog(chat_id, mid, f"⏳ [1/4] Launching browser (`{label}`)...")
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-sync",
                "--mute-audio",
                "--no-first-run",
                "--disable-blink-features=AutomationControlled",
                "--disable-features=Translate,BackForwardCache,MediaRouter",
                "--js-flags=--max-old-space-size=256",
            ]
        )
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="en-US",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")

        page = ctx.new_page()
        page.set_default_timeout(20000)

        try:
            update_prog(chat_id, mid, f"⏳ [2/4] Loading cookies & checking login (`{label}`)...")
            ok_login, login_msg = google_login(page, label)
            if not ok_login:
                log(f"Login failed {label}: {login_msg}")
                send(chat_id, f"❌ Login failed for `{label}`: {login_msg}")
                con = db(); con.execute("UPDATE accounts SET status='paused' WHERE label=?", (label,)); con.commit(); con.close()
                update_prog(chat_id, mid, f"❌ Session expired for `{label}`. Account paused.")
                page.screenshot(path=screenshot_path)
                send_photo(chat_id, screenshot_path, caption=f"📸 Login failed screenshot for `{label}`")
                return

            update_prog(chat_id, mid, f"⏳ [3/4] Opening link & posting review...")
            ok_post, post_msg = post_review(page, link, text, stars=5)

            con = db()
            now = datetime.now(timezone.utc).isoformat()
            con.execute("UPDATE accounts SET last_used=? WHERE label=?", (now, label))
            con.commit(); con.close()

            page.screenshot(path=screenshot_path)

            if ok_post:
                log(f"SUCCESS {label} -> {link}")
                update_prog(chat_id, mid, f"✅ Review posted successfully!\nAccount: `{label}`\nRating: ⭐⭐⭐⭐⭐\nCategory: {category.title()}")
                send_photo(chat_id, screenshot_path, caption=f"📸 Screenshot for `{label}`")
            else:
                log(f"FAIL {label}: {post_msg}")
                update_prog(chat_id, mid, f"❌ Failed to post on `{label}`.\nReason: {post_msg}")
                send_photo(chat_id, screenshot_path, caption=f"📸 Debug screenshot for `{label}`")

        except Exception as e:
            err = traceback.format_exc()
            log(f"Exception: {err}")
            update_prog(chat_id, mid, f"❌ Error: {e}")
            try:
                page.screenshot(path=screenshot_path)
                send_photo(chat_id, screenshot_path, "📸 Error screenshot")
            except: pass
        finally:
            try: ctx.close()
            except: pass
            try: browser.close()
            except: pass
            if os.path.exists(screenshot_path):
                try: os.remove(screenshot_path)
                except: pass

# ---------- Screens ----------
def kb_menu():
    return [
        [{"text": "➕ Add Gmail", "callback_data": "acc:add"}, {"text": "👤 Manage Accounts", "callback_data": "acc:list"}],
        [{"text": "📋 View Logs", "callback_data": "nav:logs"}],
    ]

def screen_menu():
    return "*gmaps review bot*\n\nSend a Google Maps link to start, or use buttons below.", kb_menu()

def screen_logs():
    if not LOG_FILE.exists():
        return "*📋 Logs*\n\nNo logs recorded yet.", [[{"text": "◀️ Back", "callback_data": "nav:menu"}]]
    with open(LOG_FILE, "r", encoding="utf-8") as f:
        lines = f.readlines()
    last = lines[-25:]
    text = "*📋 Last Logs*\n\n```\n" + "".join(last) + "```"
    if len(text) > 4000: text = text[-4000:]
    return text, [[{"text": "🔄 Refresh", "callback_data": "nav:logs"}], [{"text": "◀️ Back", "callback_data": "nav:menu"}]]

def screen_accounts():
    con = db()
    rows = con.execute("SELECT label, status, last_used FROM accounts ORDER BY label").fetchall()
    con.close()
    kb = []
    if not rows:
        text = "*👤 Accounts*\n\nNo accounts yet."
    else:
        text = "*👤 Accounts*\nTap an account to manage."
        for r in rows:
            icon = "🟢" if r[1] == "active" else "⏸"
            last = r[2][:10] if r[2] else "never"
            kb.append([{"text": f"{icon} {r[0]}  (used: {last})", "callback_data": f"acc:view:{r[0]}"}])
    kb.append([{"text": "➕ Add Account", "callback_data": "acc:add"}])
    kb.append([{"text": "◀️ Back", "callback_data": "nav:menu"}])
    return text, kb

def screen_account_detail(label):
    con = db()
    row = con.execute("SELECT label,status,last_used FROM accounts WHERE label=?", (label,)).fetchone()
    con.close()
    if not row: return screen_accounts()
    l, s, lu = row
    text = f"*👤 {l}*\nStatus: {s}\nLast used: {lu[:16] if lu else 'never'}"
    toggle = "⏸ Pause" if s == "active" else "▶️ Resume"
    kb = [
        [{"text": toggle, "callback_data": f"acc:toggle:{l}"}, {"text": "🗑 Delete", "callback_data": f"acc:del:{l}"}],
        [{"text": "◀️ Back", "callback_data": "acc:list"}]
    ]
    return text, kb

# ---------- Handlers ----------
def handle_message(chat_id, msg):
    text = msg.get("text", "").strip()
    doc = msg.get("document")

    if text.startswith("/start") or text.lower() in ["/cancel", "cancel"]:
        if chat_id in USER_STATE: del USER_STATE[chat_id]
        t, k = screen_menu()
        send(chat_id, "🔄 State cleared.\n\n" + t, k)
        return

    if chat_id in USER_STATE and USER_STATE[chat_id]["mode"].startswith("add_acc"):
        mode = USER_STATE[chat_id]["mode"]
        if mode == "add_acc_label":
            if not text: return
            label = text.lower().replace(" ", "_")
            USER_STATE[chat_id].update({"mode": "add_acc_cookie", "label": label})
            send(chat_id, f"Label set to `{label}`.\n\nSend the `cookies.txt` file now.\nOR tap Cancel below.",
                 [[{"text": "✖ Cancel", "callback_data": "nav:menu"}]])

        elif mode == "add_acc_cookie":
            label = USER_STATE[chat_id]["label"]
            sf = SESSION_DIR / f"{label}.json"
            content = None
            if doc:
                try:
                    r = requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={doc['file_id']}").json()
                    file_path = r["result"]["file_path"]
                    res = requests.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}")
                    content = res.text
                except Exception as e:
                    send(chat_id, f"❌ File download failed: {e}")
                    return
            elif text:
                content = text
            if not content:
                send(chat_id, "❌ Please send the file or paste the text.")
                return
            try:
                cookies = parse_cookies(content)
                if not cookies:
                    send(chat_id, "❌ No valid cookies found. Please send the actual `.txt` or `.json` file.",
                         [[{"text": "✖ Cancel", "callback_data": "nav:menu"}]])
                    return
                sf.write_text(json.dumps(cookies))
                con = db()
                con.execute("INSERT OR REPLACE INTO accounts (label, email, password, status) VALUES (?,?,?,?)",
                            (label, "cookie_auth", "", "active"))
                con.commit(); con.close()
                del USER_STATE[chat_id]
                send(chat_id, f"✅ Cookies saved for `{label}`! Send a Maps link to test.")
                log(f"Added account {label} via cookies ({len(cookies)} cookies).")
            except Exception as e:
                send(chat_id, f"❌ Failed to parse cookies: {e}",
                     [[{"text": "✖ Cancel", "callback_data": "nav:menu"}]])
        return

    if chat_id in USER_STATE and USER_STATE[chat_id]["mode"] == "await_custom":
        link = USER_STATE[chat_id]["link"]
        del USER_STATE[chat_id]
        do_review_async(chat_id, link, "custom", custom_text=text)
        return

    if text.startswith("http"):
        USER_STATE[chat_id] = {"mode": "await_category", "link": text}
        kb = [
            [{"text": "🏨 Hotel", "callback_data": "cat:hotel"}, {"text": "☕ Cafe", "callback_data": "cat:cafe"}],
            [{"text": "🛍 Shop", "callback_data": "cat:shop"}, {"text": "🍽 Restaurant", "callback_data": "cat:restaurant"}],
            [{"text": "✍️ Custom Review", "callback_data": "cat:custom"}]
        ]
        send(chat_id, f"🔗 Link received.\nSelect review category:", kb)
        return

    t, k = screen_menu()
    send(chat_id, t, k)

def handle_callback(chat_id, mid, data, cb_id):
    answer_cb(cb_id)

    if data == "nav:menu":
        if chat_id in USER_STATE: del USER_STATE[chat_id]
        t, k = screen_menu(); edit(chat_id, mid, t, k)
    elif data == "nav:logs":
        t, k = screen_logs(); edit(chat_id, mid, t, k)
    elif data == "acc:list": t, k = screen_accounts(); edit(chat_id, mid, t, k)
    elif data == "acc:add":
        USER_STATE[chat_id] = {"mode": "add_acc_label"}
        edit(chat_id, mid, "*➕ Add Account*\n\nSend a label for this account (e.g., `gmail1`):",
             [[{"text": "✖ Cancel", "callback_data": "nav:menu"}]])
    elif data.startswith("acc:view:"): t, k = screen_account_detail(data.split(":")[2]); edit(chat_id, mid, t, k)
    elif data.startswith("acc:toggle:"):
        label = data.split(":")[2]
        con = db()
        cur = con.execute("SELECT status FROM accounts WHERE label=?", (label,)).fetchone()
        if cur:
            new = "paused" if cur[0] == "active" else "active"
            con.execute("UPDATE accounts SET status=? WHERE label=?", (new, label))
            con.commit()
        con.close()
        t, k = screen_account_detail(label); edit(chat_id, mid, t, k)
    elif data.startswith("acc:del:"):
        label = data.split(":")[2]
        con = db(); con.execute("DELETE FROM accounts WHERE label=?", (label,)); con.commit(); con.close()
        t, k = screen_accounts(); edit(chat_id, mid, t, k)
    elif data.startswith("cat:"):
        cat = data.split(":")[1]
        if chat_id not in USER_STATE or "link" not in USER_STATE[chat_id]:
            edit(chat_id, mid, "❌ Link expired or not found. Please send the link again.",
                 [[{"text": "◀️ Back", "callback_data": "nav:menu"}]])
            return
        link = USER_STATE[chat_id]["link"]
        del USER_STATE[chat_id]
        if cat == "custom":
            USER_STATE[chat_id] = {"mode": "await_custom", "link": link}
            edit(chat_id, mid, "✍️ *Custom Review*\nSend the exact text you want to post:",
                 [[{"text": "✖ Cancel", "callback_data": "nav:menu"}]])
        else:
            edit(chat_id, mid, f"⏳ Starting {cat} review...")
            do_review_async(chat_id, link, cat)

def get_updates(offset=None):
    params = {"timeout": 25}
    if offset is not None: params["offset"] = offset
    return tg("getUpdates", **params)

def main():
    if TELEGRAM_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("edit TELEGRAM_TOKEN first"); sys.exit(1)
    init_db()
    print(f"polling... authorized: {AUTHORIZED_USERS}", flush=True)
    log("Bot started polling.")
    
    print("Deleting webhook if active...", flush=True)
    r = tg("deleteWebhook", drop_pending_updates=False)
    print(f"deleteWebhook response: {r}", flush=True)
    log(f"deleteWebhook: {r}")
    time.sleep(2)
    
    offset = None
    while True:
        try:
            r = get_updates(offset)
            if not r.get("ok"):
                print(f"getUpdates failed: {r}", flush=True)
                time.sleep(5); continue
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    cb = upd["callback_query"]
                    uid = cb["from"]["id"]
                    chat_id = cb["message"]["chat"]["id"]
                    data = cb["data"]
                    print(f"CB from {uid} ({chat_id}): {data}", flush=True)
                    if uid not in AUTHORIZED_USERS:
                        answer_cb(cb["id"], "not authorized"); continue
                    handle_callback(chat_id, cb["message"]["message_id"], data, cb["id"])
                elif "message" in upd:
                    msg = upd["message"]
                    uid = msg.get("from", {}).get("id")
                    chat_id = msg["chat"]["id"]
                    text = msg.get("text", "<no text>")
                    print(f"MSG from {uid} ({chat_id}): {text}", flush=True)
                    if uid not in AUTHORIZED_USERS:
                        send(chat_id, "⛔ not authorized"); continue
                    handle_message(chat_id, msg)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"MAIN ERR: {e}", flush=True)
            time.sleep(3)

if __name__ == "__main__":
    main()
