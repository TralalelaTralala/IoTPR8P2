"""Спільні функції тестів: MQTT, REST openHAB, API симулятора, очікування умов, запис результатів.

Запуск тестів - у контейнері tools (та сама Docker-мережа, що й система):
    docker compose --profile tools run --rm tools python tests/functional.py
"""
import json
import os
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import paho.mqtt.client as mqtt

OH = os.getenv("OPENHAB_URL", "http://localhost:8089").rstrip("/")
SIM = os.getenv("SIM_URL", "http://localhost:8099").rstrip("/")
ALERTS = os.getenv("ALERTS_URL", "http://localhost:8095").rstrip("/")
MAILPIT = os.getenv("MAILPIT_URL", "http://localhost:8025").rstrip("/")
BROKER = os.getenv("MQTT_HOST", "localhost")
RESULTS = Path(__file__).resolve().parents[1] / "results"
BASE = "parking/lot1"


# ---------------------------------------------------------------- HTTP
def http(method, url, body=None, ctype="application/json", timeout=10):
    data = None
    if body is not None:
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": ctype} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return raw.decode()


def item(name):
    """Поточний стан item як рядок."""
    with urllib.request.urlopen(f"{OH}/rest/items/{name}/state", timeout=10) as r:
        return r.read().decode()


def num(name):
    try:
        return float(item(name))
    except ValueError:
        return float("nan")


def set_item(name, value):
    http("PUT", f"{OH}/rest/items/{name}/state", str(value), "text/plain")


def command(name, value):
    http("POST", f"{OH}/rest/items/{name}", str(value), "text/plain")


def sim(path, body=None):
    return http("POST", f"{SIM}{path}", body if body is not None else {})


def sim_get(path):
    return http("GET", f"{SIM}{path}")


def wait(cond, timeout=15, step=0.5):
    """Чекає, поки cond() поверне truthy; повертає (значення, секунд очікування)."""
    t0 = time.time()
    while True:
        try:
            v = cond()
        except Exception:  # noqa: BLE001
            v = None
        if v:
            return v, time.time() - t0
        if time.time() - t0 > timeout:
            return v, time.time() - t0
        time.sleep(step)


# ---------------------------------------------------------------- MQTT
class Bus:
    """MQTT-клієнт тестів: публікація і запис усіх повідомлень з потрібних топіків."""

    def __init__(self, topics=("parking/#",), client_id=None):
        self.msgs = []
        self.lock = threading.Lock()
        self.c = mqtt.Client(client_id=client_id or f"tests-{os.getpid()}-{time.time():.0f}", clean_session=True)
        self.c.on_message = self._on
        self.c.connect(BROKER, 1883, 30)
        for t in topics:
            self.c.subscribe(t, 1)
        self.c.loop_start()
        time.sleep(0.5)

    def _on(self, c, u, m):
        with self.lock:
            self.msgs.append((time.time(), m.topic, m.payload.decode(errors="replace")))

    def pub(self, topic, payload, qos=1, retain=False):
        self.c.publish(topic, payload if isinstance(payload, str) else json.dumps(payload), qos=qos, retain=retain).wait_for_publish()

    def find(self, topic, since=0, contains=None):
        with self.lock:
            return [(t, p) for (t, tp, p) in self.msgs if tp == topic and t >= since and (contains is None or contains in p)]

    def close(self):
        self.c.loop_stop()
        self.c.disconnect()


# ---------------------------------------------------------------- результати
class Report:
    def __init__(self, name, title):
        self.name, self.title = name, title
        self.rows = []
        self.started = datetime.now()

    def check(self, tc, scenario, expected, actual, ok, kind="", seconds=None):
        status = "PASS" if ok else "FAIL"
        self.rows.append({"id": tc, "kind": kind, "scenario": scenario, "expected": expected, "actual": str(actual),
                          "status": status, "seconds": round(seconds, 1) if seconds is not None else None})
        print(f"[{status}] {tc} {scenario}: {actual}" + (f" ({seconds:.1f} с)" if seconds is not None else ""), flush=True)
        return ok

    def save(self, notes=""):
        RESULTS.mkdir(exist_ok=True)
        passed = sum(r["status"] == "PASS" for r in self.rows)
        (RESULTS / f"{self.name}.json").write_text(json.dumps(self.rows, ensure_ascii=False, indent=1), encoding="utf-8")
        lines = [f"# {self.title}", "",
                 f"Запуск: {self.started:%Y-%m-%d %H:%M}, тривалість {(datetime.now() - self.started).seconds} с. "
                 f"Результат: **{passed} з {len(self.rows)} PASS**.", ""]
        if notes:
            lines += [notes, ""]
        lines += ["| ID | Тип | Сценарій | Очікувано | Фактично | Час, с | Статус |", "|---|---|---|---|---|---|---|"]
        for r in self.rows:
            esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ")  # noqa: E731
            lines.append(f"| {r['id']} | {esc(r['kind'])} | {esc(r['scenario'])} | {esc(r['expected'])} | {esc(r['actual'])} | "
                         f"{'' if r['seconds'] is None else r['seconds']} | {'✅' if r['status'] == 'PASS' else '❌'} {r['status']} |")
        (RESULTS / f"{self.name}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\n{passed}/{len(self.rows)} PASS -> results/{self.name}.md")
        return passed == len(self.rows)
