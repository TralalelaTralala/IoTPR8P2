"""
Шлюз алертів для адміністратора парковки.

openHAB надсилає POST /alert {"severity","code","state","text","lot","ts"} -> шлюз доставляє:
  * email      - SMTP (у прототипі локальний Mailpit, лист видно на http://localhost:8025)
  * Telegram   - якщо задано TELEGRAM_BOT_TOKEN і TELEGRAM_CHAT_ID
  * Pushover   - якщо задано PUSHOVER_TOKEN і PUSHOVER_USER

Маршрутизація за важливістю:
  critical -> email + Telegram + Pushover (з високим пріоритетом)
  warning  -> email + Telegram
  info     -> лише журнал (і email, якщо INFO_EMAIL=1); повідомлення "ВІДНОВЛЕНО" йдуть тими ж каналами, що й алерт
Захист від шквалу: той самий code+state не частіше ніж раз на DEDUP_S секунд; не більше RATE_PER_MIN листів на хвилину,
решта - у дайджест. Невдала доставка повторюється 3 рази з паузою 2, 4, 8 с.

GET /alerts - останні 200 алертів з результатами доставки; GET /health
"""
import json
import logging
import os
import smtplib
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("alert-gateway")

SMTP_HOST = os.getenv("SMTP_HOST", "mailpit")
SMTP_PORT = int(os.getenv("SMTP_PORT", "1025"))
MAIL_FROM = os.getenv("MAIL_FROM", "parking-lot1@iot.local")
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "admin@iot.local")
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
PO_TOKEN = os.getenv("PUSHOVER_TOKEN", "")
PO_USER = os.getenv("PUSHOVER_USER", "")
DEDUP_S = float(os.getenv("DEDUP_S", "300"))
RATE_PER_MIN = int(os.getenv("RATE_PER_MIN", "20"))
INFO_EMAIL = os.getenv("INFO_EMAIL", "0") == "1"
DATA = Path(os.getenv("DATA_DIR", "/data"))

ICON = {"critical": "🔴", "warning": "🟠", "info": "🔵"}
history = deque(maxlen=200)
last_sent = {}           # (code, state) -> time
sent_times = deque()     # час відправлених листів (обмеження швидкості)
digest = []              # що не влізло в ліміт
lock = threading.Lock()


def retry(fn, what):
    for i, pause in enumerate((2, 4, 8, None)):
        try:
            fn()
            return "ok"
        except Exception as exc:  # noqa: BLE001
            if pause is None:
                log.warning("%s: доставка не вдалася: %s", what, exc)
                return f"помилка: {exc}"
            time.sleep(pause)
    return "помилка"


def send_email(a):
    def go():
        msg = EmailMessage()
        state = "ВІДНОВЛЕНО" if a["state"] == "resolved" else a["severity"].upper()
        msg["Subject"] = f"[Паркуйся {a.get('lot', 'lot1')}] {state}: {a['text'][:80]}"
        msg["From"], msg["To"] = MAIL_FROM, ADMIN_EMAIL
        msg.set_content(
            f"{a['text']}\n\n"
            f"Важливість: {a['severity']}\nСтан: {a['state']}\nКод: {a['code']}\nЧас: {a.get('ts', '')}\n\n"
            f"Диспетчерська: http://localhost:8089/basicui/app?sitemap=parking\n")
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=5) as s:
            s.send_message(msg)
    return retry(go, "email")


def send_telegram(a):
    if not (TG_TOKEN and TG_CHAT):
        return "не налаштовано"

    def go():
        text = f"{ICON.get(a['severity'], '')} {'ВІДНОВЛЕНО: ' if a['state'] == 'resolved' else ''}{a['text']}"
        data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=data, timeout=10).read()
    return retry(go, "telegram")


def send_pushover(a):
    if not (PO_TOKEN and PO_USER):
        return "не налаштовано"

    def go():
        data = urllib.parse.urlencode({"token": PO_TOKEN, "user": PO_USER, "title": "Паркуйся lot1", "message": a["text"],
                                       "priority": 1 if a["severity"] == "critical" and a["state"] == "firing" else 0}).encode()
        urllib.request.urlopen("https://api.pushover.net/1/messages.json", data=data, timeout=10).read()
    return retry(go, "pushover")


def handle(a):
    a.setdefault("severity", "warning")
    a.setdefault("state", "firing")
    a.setdefault("code", "unknown")
    a.setdefault("text", "")
    a["received"] = datetime.now().isoformat(timespec="seconds")
    key = (a["code"], a["state"])
    now = time.time()
    with lock:
        if key in last_sent and now - last_sent[key] < DEDUP_S:
            a["delivery"] = {"skipped": f"повтор за {DEDUP_S:.0f} с"}
            history.appendleft(a)
            return a
        last_sent[key] = now
        while sent_times and now - sent_times[0] > 60:
            sent_times.popleft()
        over_limit = len(sent_times) >= RATE_PER_MIN
        if not over_limit:
            sent_times.append(now)
    channels = {"critical": ["email", "telegram", "pushover"], "warning": ["email", "telegram"],
                "info": ["email"] if INFO_EMAIL else []}[a["severity"] if a["severity"] in ICON else "warning"]
    delivery = {}
    if over_limit:
        digest.append(a)
        delivery["email"] = "у дайджест (ліміт листів)"
    else:
        for ch in channels:
            delivery[ch] = {"email": send_email, "telegram": send_telegram, "pushover": send_pushover}[ch](a)
    if not channels:
        delivery["log"] = "лише журнал"
    a["delivery"] = delivery
    with lock:
        history.appendleft(a)
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "alerts.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(a, ensure_ascii=False) + "\n")
    log.info("%s %s %s -> %s", a["severity"], a["state"], a["text"], delivery)
    return a


def digest_loop():
    """Раз на хвилину - один лист з усім, що не влізло в ліміт."""
    while True:
        time.sleep(60)
        with lock:
            batch, digest[:] = list(digest), []
        if batch:
            send_email({"severity": "warning", "state": "firing", "code": "digest", "lot": "lot1",
                        "text": f"Дайджест: {len(batch)} алертів. " + " | ".join(x["text"] for x in batch[:30])})


class Api(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/view"):
            return self._html()
        if self.path.startswith("/alerts"):
            with lock:
                return self._send(200, list(history))
        if self.path.startswith("/health"):
            return self._send(200, {"ok": True, "telegram": bool(TG_TOKEN and TG_CHAT), "pushover": bool(PO_TOKEN and PO_USER),
                                    "smtp": f"{SMTP_HOST}:{SMTP_PORT}"})
        self._send(404, {"error": "not found"})

    def _html(self):
        """Журнал алертів українською з повним текстом (для Webview у диспетчерській)."""
        import html
        with lock:
            rows = list(history)[:40]
        sev = {"critical": ("🔴", "критичний"), "warning": ("🟠", "попередження"), "info": ("🔵", "інформація")}
        tr = []
        for a in rows:
            icon, name = sev.get(a.get("severity"), ("⚪", a.get("severity", "")))
            if a.get("state") == "resolved":
                icon, name = "✅", "відновлено"
            d = a.get("delivery", {})
            deliv = ", ".join(f"{k}: {v}" for k, v in d.items()) if isinstance(d, dict) else str(d)
            tr.append(f"<tr><td>{html.escape(a.get('received', '')[11:19])}</td><td>{icon} {name}</td>"
                      f"<td>{html.escape(a.get('text', ''))}</td><td class=m>{html.escape(deliv)}</td></tr>")
        body = ("<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=10><style>"
                "body{margin:0;font:14px/1.4 'Segoe UI',sans-serif;color:#1d2433;background:#fff}"
                "table{width:100%;border-collapse:collapse}td,th{padding:6px 10px;border-bottom:1px solid #e3e7ee;text-align:left;vertical-align:top}"
                "th{background:#f4f6f9;font-weight:600}td.m{color:#5d6779;font-size:12px}</style>"
                "<table><tr><th>Час</th><th>Важливість</th><th>Що сталося</th><th>Куди доставлено</th></tr>"
                + ("".join(tr) or "<tr><td colspan=4>Алертів ще не було</td></tr>") + "</table>")
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != "/alert":
            return self._send(404, {"error": "not found"})
        try:
            a = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)) or b"{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        # відповідаємо одразу, доставка - у фоні (openHAB не чекає SMTP/Telegram)
        threading.Thread(target=handle, args=(a,), daemon=True).start()
        self._send(202, {"accepted": True})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s")
    threading.Thread(target=digest_loop, daemon=True).start()
    log.info("alert gateway: smtp %s:%s -> %s, telegram=%s, pushover=%s", SMTP_HOST, SMTP_PORT, ADMIN_EMAIL,
             bool(TG_TOKEN and TG_CHAT), bool(PO_TOKEN and PO_USER))
    ThreadingHTTPServer(("0.0.0.0", 8095), Api).serve_forever()
