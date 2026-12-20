#!/usr/bin/env python3
"""Telegram file-to-link / link-to-file bot. Stdlib only.
Env: BOT_TOKEN (required), ADMIN_ID, BASE_URL, PORT, DATA_DIR, WEBHOOK_SECRET
"""
import hashlib, hmac, html, ipaddress, json, mimetypes, os, re, secrets, socket
import sqlite3, threading, time, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN = int(os.environ.get("ADMIN_ID", "8001036981"))
BASE = os.environ.get("BASE_URL", "").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
DATA = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))
SECRET = os.environ.get("WEBHOOK_SECRET", "")
os.makedirs(os.path.join(DATA, "files"), exist_ok=True)
DB = sqlite3.connect(os.path.join(DATA, "bot.db"), check_same_thread=False)
DB.row_factory = sqlite3.Row
LOCK = threading.Lock()
DB.executescript("""
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS channels(id TEXT PRIMARY KEY, title TEXT, link TEXT);
CREATE TABLE IF NOT EXISTS files(code TEXT PRIMARY KEY, owner INT, name TEXT, path TEXT,
 size INT, created INT, expires INT, password TEXT, max_dl INT, downloads INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS usage(user INT, day TEXT, count INT, bytes INT, PRIMARY KEY(user,day));
CREATE TABLE IF NOT EXISTS pending(user INT PRIMARY KEY, action TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS stats(k TEXT PRIMARY KEY, v INT DEFAULT 0);
""")
DEFAULTS = {"max_file_mb": "20", "daily_requests": "20", "daily_mb": "200",
            "expiry_hours": "72", "max_downloads": "0", "password_default": "0"}
for k, v in DEFAULTS.items():
    DB.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
DB.commit()
last_msg = {}

def setting(k):
    r = DB.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r["v"] if r else DEFAULTS.get(k, "")
def set_setting(k, v):
    with LOCK:
        DB.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v))); DB.commit()
def bump(k):
    with LOCK:
        DB.execute("INSERT INTO stats VALUES(?,1) ON CONFLICT(k) DO UPDATE SET v=v+1", (k,)); DB.commit()

def api(method, payload=None, files=None):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    if files:
        boundary = uuid.uuid4().hex; body = b""
        for k, v in (payload or {}).items():
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        for k, (name, data) in files.items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; "
                     f"filename=\"{name}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode() + data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(url, data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(url, data=json.dumps(payload or {}).encode(), method="POST",
            headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except Exception as e:
        try: return json.loads(e.read())
        except Exception: return {"ok": False, "description": str(e)}

def send(chat, text, kb=None):
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb: p["reply_markup"] = {"inline_keyboard": kb}
    return api("sendMessage", p)
def btn(text, data): return {"text": text, "callback_data": data}
def urlbtn(text, url): return {"text": text, "url": url}

def member_ok(uid):
    if uid == ADMIN: return True, []
    missing = []
    for ch in DB.execute("SELECT * FROM channels"):
        r = api("getChatMember", {"chat_id": ch["id"], "user_id": uid})
        st = (r.get("result") or {}).get("status", "")
        if st not in ("member", "administrator", "creator"):
            missing.append(ch)
    return not missing, missing

def gate(chat, uid):
    ok, missing = member_ok(uid)
    if ok: return True
    kb = [[urlbtn("📢 عضویت در " + (c["title"] or c["id"]), c["link"])] for c in missing if c["link"]]
    kb.append([btn("✅ عضو شدم، بررسی کن", "check_join")])
    send(chat, "برای استفاده از ربات اول عضو کانال‌های زیر شو:", kb)
    return False

def today(): return time.strftime("%Y-%m-%d", time.gmtime())
def usage_ok(uid, size=0):
    if uid == ADMIN: return True
    r = DB.execute("SELECT * FROM usage WHERE user=? AND day=?", (uid, today())).fetchone()
    cnt = r["count"] if r else 0; byt = r["bytes"] if r else 0
    return cnt < int(setting("daily_requests")) and byt + size <= int(setting("daily_mb")) * 1048576
def usage_add(uid, size=0):
    with LOCK:
        DB.execute("INSERT INTO usage VALUES(?,?,1,?) ON CONFLICT(user,day) DO UPDATE SET count=count+1, bytes=bytes+?",
                   (uid, today(), size, size)); DB.commit()

def cleanup():
    now = int(time.time())
    for f in DB.execute("SELECT * FROM files WHERE expires>0 AND expires<?", (now,)).fetchall():
        try: os.remove(f["path"])
        except OSError: pass
        with LOCK: DB.execute("DELETE FROM files WHERE code=?", (f["code"],)); DB.commit()

def handle_file(chat, uid, doc, name):
    size = doc.get("file_size") or 0
    if size > int(setting("max_file_mb")) * 1048576:
        return send(chat, f"حجم فایل بیشتر از سقف {setting('max_file_mb')} مگابایته.")
    if size > 20 * 1048576:
        return send(chat, "تلگرام اجازه دانلود فایل بالای ۲۰ مگابایت با ربات رو نمی‌ده.")
    if not usage_ok(uid, size):
        return send(chat, "سقف روزانه‌ات پر شده؛ فردا دوباره امتحان کن.")
    r = api("getFile", {"file_id": doc["file_id"]})
    if not r.get("ok"): return send(chat, "دانلود فایل از تلگرام نشد، دوباره بفرست.")
    fp = r["result"]["file_path"]
    code = secrets.token_urlsafe(9)
    safe = re.sub(r"[^\w.\- ]", "_", name or "file")[:100] or "file"
    path = os.path.join(DATA, "files", code + "_" + safe)
    try:
        urllib.request.urlretrieve(f"https://api.telegram.org/file/bot{TOKEN}/{fp}", path)
    except Exception:
        return send(chat, "دانلود فایل نشد، دوباره بفرست.")
    real = os.path.getsize(path)
    exp = int(time.time()) + int(setting("expiry_hours")) * 3600 if int(setting("expiry_hours")) else 0
    pw = secrets.token_hex(3) if setting("password_default") == "1" else ""
    with LOCK:
        DB.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,0)",
                   (code, uid, safe, path, real, int(time.time()), exp, pw, int(setting("max_downloads"))))
        DB.commit()
    usage_add(uid, real); bump("files_created")
    link = f"{BASE}/d/{code}" + (f"?p={pw}" if pw else "")
    txt = f"✅ لینک دانلود آماده‌ست:\n<code>{html.escape(link)}</code>"
    if pw: txt += f"\n🔑 رمز لینک: <code>{pw}</code>"
    if exp: txt += f"\n⏳ انقضا: {setting('expiry_hours')} ساعت دیگه"
    send(chat, txt, [[btn("🔑 گذاشتن/تغییر رمز", f"setpw:{code}"), btn("🗑 حذف فایل", f"delfile:{code}")]])

def public_url_ok(url):
    try:
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname: return False
        for info in socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return False
        return True
    except Exception:
        return False

def handle_link(chat, uid, url):
    if not public_url_ok(url):
        return send(chat, "این لینک معتبر یا عمومی نیست.")
    if not usage_ok(uid):
        return send(chat, "سقف روزانه‌ات پر شده؛ فردا دوباره امتحان کن.")
    send(chat, "⏳ دارم فایل رو می‌گیرم…")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read(int(setting("max_file_mb")) * 1048576 + 1)
            ctype = r.headers.get_content_type()
    except Exception:
        return send(chat, "دانلود از این لینک نشد.")
    if len(data) > int(setting("max_file_mb")) * 1048576:
        return send(chat, f"حجم فایل بیشتر از سقف {setting('max_file_mb')} مگابایته.")
    name = os.path.basename(urllib.parse.urlparse(url).path) or "file"
    if "." not in name:
        name += mimetypes.guess_extension(ctype) or ".bin"
    r = api("sendDocument", {"chat_id": chat}, files={"document": (name, data)})
    if r.get("ok"):
        usage_add(uid, len(data)); bump("links_fetched")
    else:
        send(chat, "ارسال فایل به تلگرام نشد؛ شاید حجمش زیاده.")

def admin_panel(chat):
    kb = [[btn("📢 کانال‌های عضویت اجباری", "adm:channels")],
          [btn("⚙️ تنظیمات ربات", "adm:settings")],
          [btn("📊 آمار", "adm:stats")]]
    send(chat, "🛠 پنل مدیریت", kb)

def channels_panel(chat):
    rows = DB.execute("SELECT * FROM channels").fetchall()
    kb = [[btn(f"🗑 {c['title'] or c['id']}", f"adm:delch:{c['id']}")] for c in rows]
    kb.append([btn("➕ افزودن کانال", "adm:addch")]); kb.append([btn("⬅️ برگشت", "adm:home")])
    txt = "کانال‌های عضویت اجباری:\n" + ("\n".join(f"• {c['title'] or c['id']}" for c in rows) or "هیچ کانالی نیست.")
    txt += "\n\nربات باید ادمین کانال باشه تا عضویت رو چک کنه."
    send(chat, txt, kb)

SETTING_LABELS = {"max_file_mb": "سقف حجم فایل (مگابایت)", "daily_requests": "سقف درخواست روزانه",
                  "daily_mb": "سقف حجم روزانه (مگابایت)", "expiry_hours": "انقضای لینک (ساعت، ۰=بدون انقضا)",
                  "max_downloads": "محدودیت دانلود هر لینک (۰=نامحدود)",
                  "password_default": "رمز خودکار روی لینک (۱=روشن، ۰=خاموش)"}
def settings_panel(chat):
    kb = [[btn(f"{SETTING_LABELS[k]}: {setting(k)}", f"adm:set:{k}")] for k in SETTING_LABELS]
    kb.append([btn("⬅️ برگشت", "adm:home")])
    send(chat, "⚙️ تنظیمات ربات؛ برای تغییر روی هرکدوم بزن:", kb)

def stats_panel(chat):
    def s(k):
        r = DB.execute("SELECT v FROM stats WHERE k=?", (k,)).fetchone(); return r["v"] if r else 0
    n = DB.execute("SELECT COUNT(*) c, COALESCE(SUM(size),0) sz, COALESCE(SUM(downloads),0) dl FROM files").fetchone()
    send(chat, f"📊 آمار\nفایل ساخته‌شده: {s('files_created')}\nلینک گرفته‌شده: {s('links_fetched')}\n"
               f"فایل فعال: {n['c']} ({n['sz']//1048576} مگابایت)\nمجموع دانلود: {n['dl']}",
         [[btn("⬅️ برگشت", "adm:home")]])

def set_pending(uid, action, data=""):
    with LOCK:
        DB.execute("INSERT OR REPLACE INTO pending VALUES(?,?,?)", (uid, action, data)); DB.commit()

def handle_pending(chat, uid, text):
    r = DB.execute("SELECT * FROM pending WHERE user=?", (uid,)).fetchone()
    if not r: return False
    with LOCK: DB.execute("DELETE FROM pending WHERE user=?", (uid,)); DB.commit()
    act, data = r["action"], r["data"]
    if act == "addch" and uid == ADMIN:
        cid = text.strip()
        if cid.startswith("https://t.me/"): cid = "@" + cid.rstrip("/").split("/")[-1]
        if not cid.startswith("@") and not cid.lstrip("-").isdigit(): cid = "@" + cid
        info = api("getChat", {"chat_id": cid})
        if not info.get("ok"):
            send(chat, "کانال پیدا نشد؛ اول ربات رو ادمین کانال کن و دوباره بفرست.")
        else:
            c = info["result"]; uname = c.get("username")
            link = f"https://t.me/{uname}" if uname else ""
            with LOCK:
                DB.execute("INSERT OR REPLACE INTO channels VALUES(?,?,?)",
                           (str(c["id"]), c.get("title", cid), link)); DB.commit()
            send(chat, f"✅ کانال «{c.get('title', cid)}» اضافه شد.")
        channels_panel(chat); return True
    if act == "setting" and uid == ADMIN:
        if text.strip().isdigit():
            set_setting(data, text.strip()); send(chat, "✅ ذخیره شد.")
        else:
            send(chat, "فقط عدد بفرست.")
        settings_panel(chat); return True
    if act == "setpw":
        f = DB.execute("SELECT * FROM files WHERE code=? AND owner=?", (data, uid)).fetchone()
        if f:
            pw = "" if text.strip() == "-" else text.strip()[:64]
            with LOCK: DB.execute("UPDATE files SET password=? WHERE code=?", (pw, data)); DB.commit()
            send(chat, "✅ رمز لینک " + ("حذف شد." if not pw else f"شد: <code>{html.escape(pw)}</code>"))
        return True
    return False

def handle_update(u):
    cleanup()
    if "callback_query" in u:
        cq = u["callback_query"]; uid = cq["from"]["id"]; chat = cq["message"]["chat"]["id"]
        data = cq.get("data", "")
        api("answerCallbackQuery", {"callback_query_id": cq["id"]})
        if data == "check_join":
            if gate(chat, uid): send(chat, "✅ عضویتت تأیید شد. فایل یا لینک بفرست.")
            return
        if data.startswith("setpw:"):
            set_pending(uid, "setpw", data[6:]); send(chat, "رمز تازه رو بفرست؛ برای حذف رمز «-» بفرست."); return
        if data.startswith("delfile:"):
            f = DB.execute("SELECT * FROM files WHERE code=? AND owner=?", (data[8:], uid)).fetchone()
            if f:
                try: os.remove(f["path"])
                except OSError: pass
                with LOCK: DB.execute("DELETE FROM files WHERE code=?", (data[8:],)); DB.commit()
                send(chat, "🗑 فایل و لینکش حذف شد.")
            return
        if uid != ADMIN: return
        if data == "adm:home": admin_panel(chat)
        elif data == "adm:channels": channels_panel(chat)
        elif data == "adm:addch":
            set_pending(uid, "addch"); send(chat, "یوزرنیم یا آیدی کانال رو بفرست، مثل @channel")
        elif data.startswith("adm:delch:"):
            with LOCK: DB.execute("DELETE FROM channels WHERE id=?", (data[10:],)); DB.commit()
            channels_panel(chat)
        elif data == "adm:settings": settings_panel(chat)
        elif data.startswith("adm:set:"):
            k = data[8:]; set_pending(uid, "setting", k)
            send(chat, f"{SETTING_LABELS[k]}\nمقدار فعلی: {setting(k)}\nعدد تازه رو بفرست:")
        elif data == "adm:stats": stats_panel(chat)
        return
    msg = u.get("message") or {}
    chat = (msg.get("chat") or {}).get("id"); uid = (msg.get("from") or {}).get("id")
    if not chat or not uid: return
    now = time.time()
    if now - last_msg.get(uid, 0) < 1.0: return  # anti-spam
    last_msg[uid] = now
    text = (msg.get("text") or "").strip()
    if handle_pending(chat, uid, text): return
    if text.startswith("/admin") and uid == ADMIN: return admin_panel(chat)
    if text.startswith("/start"):
        if gate(chat, uid):
            send(chat, "سلام 👋\n📎 فایل بفرست تا لینک دانلود بدم.\n🔗 لینک بفرست تا فایلش رو برات بیارم.")
        return
    if not gate(chat, uid): return
    doc = msg.get("document") or msg.get("video") or msg.get("audio") or msg.get("voice")
    if msg.get("photo"): doc = msg["photo"][-1]
    if doc:
        name = doc.get("file_name") or ("photo.jpg" if msg.get("photo") else "file")
        return handle_file(chat, uid, doc, name)
    m = re.search(r"https?://\S+", text)
    if m: return handle_link(chat, uid, m.group(0))
    send(chat, "فایل یا لینک بفرست تا تبدیلش کنم.")

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/health":
            return self.reply(200, b"ok", "text/plain")
        m = re.match(r"^/d/([\w\-]+)$", u.path)
        if m:
            cleanup()
            f = DB.execute("SELECT * FROM files WHERE code=?", (m.group(1),)).fetchone()
            if not f or not os.path.exists(f["path"]):
                return self.reply(404, "لینک پیدا نشد یا منقضی شده.".encode(), "text/plain; charset=utf-8")
            q = urllib.parse.parse_qs(u.query)
            if f["password"] and not hmac.compare_digest(q.get("p", [""])[0], f["password"]):
                return self.reply(403, "رمز لینک اشتباهه.".encode(), "text/plain; charset=utf-8")
            if f["max_dl"] and f["downloads"] >= f["max_dl"]:
                return self.reply(410, "سقف دانلود این لینک پر شده.".encode(), "text/plain; charset=utf-8")
            with LOCK:
                DB.execute("UPDATE files SET downloads=downloads+1 WHERE code=?", (f["code"],)); DB.commit()
            data = open(f["path"], "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(f["name"])[0] or "application/octet-stream")
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + urllib.parse.quote(f["name"]))
            self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data); return
        self.reply(404, b"not found", "text/plain")
    def reply(self, code, body, ctype):
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        if self.path != "/webhook":
            return self.reply(404, b"not found", "text/plain")
        if SECRET and not hmac.compare_digest(self.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), SECRET):
            return self.reply(403, b"forbidden", "text/plain")
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            update = json.loads(body)
        except Exception:
            return self.reply(400, b"bad", "text/plain")
        self.reply(200, b"ok", "text/plain")
        threading.Thread(target=handle_update, args=(update,), daemon=True).start()

if __name__ == "__main__":
    if not TOKEN: raise SystemExit("BOT_TOKEN env is required")
    if BASE:
        print(api("setWebhook", {"url": BASE + "/webhook", "secret_token": SECRET or None,
                                 "allowed_updates": ["message", "callback_query"]}))
    print("listening on", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
