"""
Емулятор розумної парковки (30 датчиків місць + 2 шлагбауми + табло) для прототипу в openHAB.

Пристрої (усе через MQTT, брокер Mosquitto):
  * датчик місця (магнітометр, LoRaWAN/NB-IoT у реальному продукті) - стан місця, заряд батареї, RSSI, heartbeat
    прошивка 1.x - JSON схеми v1, heartbeat 30 с; прошивка 2.x - JSON схеми v2 (мВ, температура корпусу), heartbeat 45 с
  * в'їзний шлагбаум з камерою розпізнавання номерів (ANPR) - запит на в'їзд, рішення приймає openHAB
  * виїзний шлагбаум з ANPR - подія виїзду
  * табло на в'їзді - показує текст, який публікує openHAB
  Шлагбауми і табло шлють heartbeat у parking/lot1/device/<id>/status.
  Усі пристрої приймають OTA: parking/lot1/device/<id>/ota/cmd -> статус у parking/lot1/device/<id>/ota/status.

Час прискорено: DAY_MINUTES реальних хвилин = 1 доба парковки. Усі події мають "sim_ts" (час парковки).

HTTP (порт 8098):
  /map, /driver, /survey            - карта, застосунок водія, анкета юзабіліті-тесту
  /api/state, /api/devices          - стан парковки і пристроїв (JSON)
  POST /api/reserve                 - бронювання з екрана водія (пересилається в openHAB)
  POST /api/survey                  - відповідь на анкету (зберігається в /data/survey.jsonl)
  POST /scenario/rush               - "година пік": 12 машин підряд
  POST /fault/<dev>/offline|ok      - пристрій вимкнено / знову працює
  POST /fault/<spot>/badvalue?battery=..&rssi=..  - одне повідомлення з нереалістичними значеннями
  POST /fault/<spot>/jump           - різке падіння напруги батареї на 1.2 В
  POST /fault/<spot>/flap           - "брязкіт" датчика: 10 перемикань за 5 с
  POST /fault/<spot>/garbage        - пошкоджений JSON
  POST /fault/reset                 - усі пристрої знову в нормі
  POST /sim/pause | /sim/resume     - зупинити / відновити рух машин (для детермінованих тестів)
  POST /test/spot/<spot>            - {"occupied","battery","rssi"}: задати стан датчика й опублікувати
  POST /test/arrive                 - {"plate","kind"}: машина під'їжджає до шлагбаума
  POST /test/leave                  - {"plate"}: машина виїжджає
"""
import hashlib
import json
import logging
import math
import os
import random
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import paho.mqtt.client as mqtt

log = logging.getLogger("parking-sim")

BROKER = os.getenv("MQTT_HOST", "mosquitto")
OH = os.getenv("OPENHAB_URL", "http://openhab:8080").rstrip("/")
DAY_MIN = float(os.getenv("DAY_MINUTES", "20"))
OTA_BRICK = set(filter(None, os.getenv("OTA_BRICK", "").split(",")))   # пристрої, на яких нова прошивка "не стартує"
REBOOT_S = float(os.getenv("OTA_REBOOT_S", "8"))
BOOT_FAIL_S = float(os.getenv("OTA_BOOT_FAIL_S", "40"))                # через скільки bootloader повертає стару прошивку
DATA = Path(os.getenv("DATA_DIR", "/data"))
LOT = "lot1"
BASE = f"parking/{LOT}"
SPEED = 24 * 60 / DAY_MIN                     # скільки секунд парковки в одній реальній секунді
SIM_START = datetime(2026, 12, 15, 7, 0, 0)   # перша доба стартує о 07:00

ZONES = {"A": ("Загальна", 16), "B": ("Загальна (накриття)", 8), "E": ("Електромобілі", 4), "D": ("Для людей з інвалідністю", 2)}
SPOTS = [f"{z}{i:02d}" for z, (_, n) in ZONES.items() for i in range(1, n + 1)]
GATEWAY = {"GATE_IN": "gate", "GATE_OUT": "gate", "DISPLAY": "display"}
REGIONS = ["AA", "KA", "AI", "BC", "AX", "BH", "AE", "KE", "BI", "AT"]

# інтенсивність в'їздів (машин за годину парковки) по годинах доби
HOURLY = [1, 1, 0.5, 0.5, 0.5, 1, 4, 10, 16, 14, 10, 9, 10, 9, 8, 9, 11, 14, 12, 8, 5, 3, 2, 1]


def plate():
    return random.choice(REGIONS) + f"{random.randint(0, 9999):04d}" + "".join(random.choice("ABCEHIKMOPTX") for _ in range(2))


class Car:
    def __init__(self, plate, kind, duration_h, reserved_spot=None):
        self.plate, self.kind, self.duration_h, self.reserved_spot = plate, kind, duration_h, reserved_spot
        self.spot = None
        self.entered = None


class Device:
    """Прошивка і зв'язок одного пристрою."""

    def __init__(self, dev_id, kind):
        self.id, self.kind = dev_id, kind
        self.fw, self.schema, self.hb = "1.0.0", 1, 30
        self.offline = False          # вимкнено (несправність або перезавантаження)
        self.booting = False
        self.last_hb = 0.0
        self.boot_time = time.time()
        self.seq = 0
        self.ota = "-"

    def apply(self, version, config):
        self.fw = version
        self.schema = int(config.get("payload_schema", 2 if version.startswith("2") else 1))
        self.hb = int(config.get("heartbeat_s", 45 if self.schema == 2 else 30))


class Parking:
    def __init__(self):
        self.t0 = time.time()
        self.lock = threading.RLock()
        self.paused = False
        self.spot = {s: {"occupied": False, "plate": None, "since": None, "battery": round(random.uniform(3.4, 3.6), 2),
                         "rssi": random.randint(-105, -70), "temp": round(random.uniform(4, 12), 1), "reserved": None,
                         "violation": False}
                     for s in SPOTS}
        self.dev = {s: Device(s, "spot") for s in SPOTS}
        self.dev.update({d: Device(d, k) for d, k in GATEWAY.items()})
        for d in self.dev.values():                 # heartbeat пристроїв рознесено в часі, як у реальній мережі
            d.last_hb = time.time() - random.uniform(0, d.hb)
        self.cars = {}            # plate -> Car (на парковці)
        self.pending = {}         # plate -> Car (чекає рішення шлагбаума)
        self.display = "ВІЛЬНО: -"
        self.events = []
        self.turned_away = 0
        self.client = mqtt.Client(client_id="parking-sim", clean_session=True)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.will_set(f"{BASE}/sim/status", "offline", qos=1, retain=True)

    # ------------------------------------------------------------ час
    def now(self) -> datetime:
        return SIM_START + timedelta(seconds=(time.time() - self.t0) * SPEED)

    def ts(self) -> str:
        return self.now().isoformat(timespec="seconds")

    def event(self, text):
        self.events.insert(0, f"{self.now():%H:%M} {text}")
        del self.events[12:]
        log.info(text)

    # ------------------------------------------------------------ MQTT
    def on_connect(self, client, userdata, flags, rc):
        log.info("MQTT connected rc=%s", rc)
        client.subscribe([(f"{BASE}/gate/entry/cmd", 1), (f"{BASE}/spot/+/reserved", 1), (f"{BASE}/display", 1),
                          (f"{BASE}/device/+/ota/cmd", 1)])
        client.publish(f"{BASE}/sim/status", "online", qos=1, retain=True)
        for d in self.dev:
            self.publish_device(d)

    def on_message(self, client, userdata, msg):
        try:
            if msg.topic == f"{BASE}/display":
                self.display = msg.payload.decode()
                return
            data = json.loads(msg.payload or b"{}")
        except Exception:
            return
        if msg.topic.endswith("/ota/cmd"):
            dev = msg.topic.split("/")[-3]
            if dev in self.dev:
                threading.Thread(target=self.ota_update, args=(dev, data), daemon=True).start()
            return
        with self.lock:
            if msg.topic.endswith("/gate/entry/cmd"):
                car = self.pending.pop(data.get("plate"), None)
                if car is None:
                    return
                if data.get("action") == "open":
                    self.event(f"в'їзд {car.plate}: шлагбаум відкрито")
                    threading.Timer(4 / max(1, SPEED / 72), self.park, args=(car,)).start()
                else:
                    self.turned_away += 1
                    self.event(f"в'їзд {car.plate}: відмовлено ({data.get('reason', '')})")
            elif "/spot/" in msg.topic and msg.topic.endswith("/reserved"):
                s = msg.topic.split("/")[-2]
                if s in self.spot:
                    self.spot[s]["reserved"] = data.get("plate") if data.get("reserved") else None

    def spot_payload(self, s):
        sp, d = self.spot[s], self.dev[s]
        d.seq += 1
        if d.schema == 2:
            return {"v": 2, "spot": s, "occ": 1 if sp["occupied"] else 0, "bat_mv": int(round(sp["battery"] * 1000)),
                    "rssi": sp["rssi"], "temp_c": sp["temp"], "fw": d.fw, "hb": d.hb, "seq": d.seq, "sim_ts": self.ts()}
        return {"spot": s, "zone": s[0], "occupied": sp["occupied"], "battery": sp["battery"], "rssi": sp["rssi"],
                "fw": d.fw, "hb": d.hb, "sim_ts": self.ts()}

    def publish_device(self, dev_id):
        d = self.dev[dev_id]
        if d.offline:
            return
        d.last_hb = time.time()
        if d.kind == "spot":
            self.client.publish(f"{BASE}/spot/{dev_id}/state", json.dumps(self.spot_payload(dev_id)), qos=1, retain=True)
        else:
            d.seq += 1
            status = {"id": dev_id, "type": d.kind, "fw": d.fw, "hb": d.hb, "uptime_s": int(time.time() - d.boot_time),
                      "seq": d.seq, "sim_ts": self.ts()}
            self.client.publish(f"{BASE}/device/{dev_id}/status", json.dumps(status), qos=1, retain=True)

    # ------------------------------------------------------------ OTA
    def ota_status(self, dev_id, state, **extra):
        d = self.dev[dev_id]
        d.ota = state
        payload = {"id": dev_id, "state": state, "fw": d.fw, "sim_ts": self.ts(), **extra}
        self.client.publish(f"{BASE}/device/{dev_id}/ota/status", json.dumps(payload, ensure_ascii=False), qos=1, retain=True)
        log.info("OTA %s: %s %s", dev_id, state, extra or "")

    def ota_update(self, dev_id, cmd):
        """Оновлення з двома банками пам'яті (A/B): нова прошивка пишеться в неактивний банк,
        після перезавантаження bootloader перевіряє, що вона стартувала; якщо ні - повертає стару."""
        d = self.dev[dev_id]
        version, url, sha = cmd.get("version"), cmd.get("url"), cmd.get("sha256")
        campaign = cmd.get("campaign", "-")
        if d.offline:
            return                                     # вимкнений пристрій команду не отримає
        if version == d.fw:
            self.ota_status(dev_id, "skipped", reason="вже на цій версії", campaign=campaign)
            return
        old_fw = d.fw
        self.ota_status(dev_id, "downloading", target=version, campaign=campaign)
        try:
            blob = urllib.request.urlopen(url, timeout=10).read()
        except Exception as exc:
            self.ota_status(dev_id, "failed", reason=f"не вдалося завантажити: {exc}", target=version, campaign=campaign)
            return
        time.sleep(1)
        if hashlib.sha256(blob).hexdigest() != sha:
            self.ota_status(dev_id, "failed", reason="контрольна сума не збігається, образ відкинуто", target=version, campaign=campaign)
            return
        self.ota_status(dev_id, "installing", target=version, campaign=campaign)
        time.sleep(1)
        d.offline, d.booting = True, True               # перезавантаження: пристрій зникає з мережі
        if dev_id in OTA_BRICK and version != "1.0.0":
            time.sleep(BOOT_FAIL_S)                      # нова прошивка не стартує, watchdog -> bootloader
            d.offline, d.booting = False, False
            d.boot_time = time.time()
            self.ota_status(dev_id, "rolled_back", reason="нова прошивка не стартувала, bootloader повернув банк A",
                            target=version, campaign=campaign)
            self.event(f"OTA {dev_id}: {version} не стартувала, повернуто {old_fw}")
            self.publish_device(dev_id)
            return
        time.sleep(REBOOT_S)
        with self.lock:
            d.apply(version, cmd.get("config", {}))
            d.offline, d.booting = False, False
            d.boot_time = time.time()
        self.ota_status(dev_id, "done", target=version, campaign=campaign, previous=old_fw)
        self.event(f"OTA {dev_id}: {old_fw} -> {version}")
        self.publish_device(dev_id)

    # ------------------------------------------------------------ рух машин
    def arrive(self, car: Car):
        if self.dev["GATE_IN"].offline:
            with self.lock:
                self.turned_away += 1
            self.event(f"{car.plate}: в'їзний шлагбаум не працює")
            return
        with self.lock:
            self.pending[car.plate] = car
        self.client.publish(f"{BASE}/gate/entry/request",
                            json.dumps({"plate": car.plate, "kind": car.kind, "sim_ts": self.ts()}), qos=1)
        # якщо openHAB не відповів за 6 с - шлагбаум працює автономно (відкриває, якщо є місце)
        threading.Timer(6, self.entry_timeout, args=(car.plate,)).start()

    def entry_timeout(self, plate):
        with self.lock:
            car = self.pending.pop(plate, None)
        if car is not None:
            self.event(f"в'їзд {plate}: openHAB не відповів, автономний режим")
            self.park(car)

    def choose_spot(self, car: Car):
        free = [s for s, sp in self.spot.items() if not sp["occupied"] and not self.dev[s].offline]
        if car.reserved_spot and car.reserved_spot in free:
            return car.reserved_spot
        free = [s for s in free if self.spot[s]["reserved"] in (None, car.plate)]
        pref = {"ev": ["E"], "disabled": ["D"]}.get(car.kind, [])
        for z in pref:
            zs = [s for s in free if s[0] == z]
            if zs:
                return random.choice(zs)
        general = [s for s in free if s[0] in "AB"]
        return random.choice(general) if general else None

    def park(self, car: Car):
        with self.lock:
            s = self.choose_spot(car)
            if s is None:
                self.turned_away += 1
                self.event(f"{car.plate}: не знайшов вільного місця і виїхав")
                return
            sp = self.spot[s]
            sp.update(occupied=True, plate=car.plate, since=self.now())
            car.spot, car.entered = s, self.now()
            self.cars[car.plate] = car
            if sp["reserved"] == car.plate:
                sp["reserved"] = None
            self.publish_device(s)
            self.event(f"{car.plate} став на {s}")

    def leave(self, car: Car):
        with self.lock:
            sp = self.spot[car.spot]
            sp.update(occupied=False, plate=None, since=None, violation=False)
            self.publish_device(car.spot)
            self.cars.pop(car.plate, None)
            self.event(f"{car.plate} звільнив {car.spot}")
        payload = {"plate": car.plate, "spot": car.spot, "kind": car.kind, "sim_ts": self.ts(),
                   "entry_ts": car.entered.isoformat(timespec="seconds")}
        if not self.dev["GATE_OUT"].offline:
            threading.Timer(2, lambda: self.client.publish(f"{BASE}/gate/exit", json.dumps(payload), qos=1)).start()

    def new_car(self, reserved_spot=None, plate_=None):
        r = random.random()
        kind = "ev" if r < 0.12 else "disabled" if r < 0.16 else "regular"
        hours = min(14.0, random.lognormvariate(math.log(1.4), 0.8))
        return Car(plate_ or plate(), kind, hours, reserved_spot)

    # ------------------------------------------------------------ цикл
    def tick(self, dt):
        if self.paused:
            return
        now = self.now()
        rate = HOURLY[now.hour]                       # машин / годину парковки
        if random.random() < rate * dt * SPEED / 3600:
            self.arrive(self.new_car())
        with self.lock:
            leaving = [c for c in self.cars.values() if (now - c.entered).total_seconds() / 3600 >= c.duration_h]
        for c in leaving:
            self.leave(c)

    def heartbeats(self):
        t = time.time()
        with self.lock:
            for dev_id, d in self.dev.items():
                if d.offline or t - d.last_hb < d.hb:
                    continue
                if d.kind == "spot":
                    sp = self.spot[dev_id]
                    sp["battery"] = round(max(2.6, sp["battery"] - random.uniform(0, 0.0004)), 3)
                    sp["rssi"] = max(-120, min(-60, sp["rssi"] + random.randint(-2, 2)))
                    sp["temp"] = round(max(-20, min(40, sp["temp"] + random.uniform(-0.3, 0.3))), 1)
                self.publish_device(dev_id)

    def run(self):
        while True:
            try:
                self.client.connect(BROKER, 1883, 30)
                break
            except OSError:
                time.sleep(2)
        self.client.loop_start()
        last, n = time.time(), 0
        while True:
            time.sleep(1)
            t = time.time()
            self.tick(t - last)
            last = t
            n += 1
            self.heartbeats()
            if n % 5 == 0:
                self.client.publish(f"{BASE}/clock", self.ts(), qos=0, retain=True)
                self.client.publish(f"{BASE}/stats/turned_away", str(self.turned_away), qos=0, retain=True)

    # ------------------------------------------------------------ сценарії / несправності
    def rush(self, n=12):
        def go():
            for _ in range(n):
                self.arrive(self.new_car())
                time.sleep(1.2)
        threading.Thread(target=go, daemon=True).start()

    def reserved_arrival(self, spot, plate_, delay, always=False):
        """Водій, що забронював, приїздить через delay секунд; кожен п'ятий не приїздить (бронь згорає).
        always=True - гарантований приїзд (для демонстрації)."""
        if not always and random.random() < 0.2:
            self.event(f"{plate_}: забронював {spot}, але не приїде")
            return

        def go():
            time.sleep(delay)
            with self.lock:
                still = self.spot.get(spot, {}).get("reserved") == plate_
            if still:
                car = self.new_car(reserved_spot=spot, plate_=plate_)
                car.kind = "ev" if spot[0] == "E" else "regular"
                self.arrive(car)
        threading.Thread(target=go, daemon=True).start()

    def raw_spot(self, s, payload):
        """Одне "сире" повідомлення від датчика (для тестів і симуляції збоїв)."""
        self.client.publish(f"{BASE}/spot/{s}/state", payload if isinstance(payload, str) else json.dumps(payload), qos=1)

    def flap(self, s):
        def go():
            with self.lock:
                orig = self.spot[s]["occupied"]
            for _ in range(10):
                with self.lock:
                    self.spot[s]["occupied"] = not self.spot[s]["occupied"]
                    self.publish_device(s)
                time.sleep(0.5)
            with self.lock:
                self.spot[s]["occupied"] = orig
                self.publish_device(s)
        threading.Thread(target=go, daemon=True).start()

    def state(self):
        with self.lock:
            spots = {s: {"occupied": sp["occupied"], "plate": sp["plate"], "reserved": sp["reserved"], "offline": self.dev[s].offline,
                         "violation": sp["violation"], "battery": sp["battery"], "rssi": sp["rssi"],
                         "minutes": int((self.now() - sp["since"]).total_seconds() / 60) if sp["since"] else 0}
                     for s, sp in self.spot.items()}
            free = {z: sum(1 for s, v in spots.items() if s[0] == z and not v["occupied"] and not v["reserved"] and not v["offline"]) for z in ZONES}
            return {"sim_time": self.now().strftime("%d.%m %H:%M"), "display": self.display, "spots": spots, "free": free,
                    "zones": {z: {"name": n, "total": c} for z, (n, c) in ZONES.items()}, "paused": self.paused,
                    "on_site": len(self.cars), "turned_away": self.turned_away, "events": self.events,
                    "cars": {p: c.spot for p, c in self.cars.items()}}

    def devices(self):
        with self.lock:
            return {d.id: {"type": d.kind, "fw": d.fw, "schema": d.schema, "hb": d.hb, "offline": d.offline,
                           "booting": d.booting, "ota": d.ota} for d in self.dev.values()}


P = Parking()
HERE = Path(__file__).resolve().parent


class Api(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8" if ctype.startswith(("text", "application/json")) else ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/state":
            return self._send(200, P.state())
        if path == "/api/devices":
            return self._send(200, P.devices())
        if path == "/api/survey":
            f = DATA / "survey.jsonl"
            rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.exists() else []
            return self._send(200, rows)
        if path.startswith("/ota/"):
            root = (HERE / "ota").resolve()
            f = (root / path[5:]).resolve()
            if f.is_file() and root in f.parents:
                return self._send(200, f.read_bytes(), "application/octet-stream")
            return self._send(404, {"error": "no such firmware"})
        page = {"/map": "map.html", "/driver": "driver.html", "/survey": "survey.html", "/": "map.html"}.get(path)
        if page:
            return self._send(200, (HERE / page).read_bytes(), "text/html")
        self._send(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        parts = url.path.strip("/").split("/")
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if parts == ["api", "reserve"]:
            body = self._body()
            spot, plate_ = body.get("spot"), (body.get("plate") or plate()).upper()
            req = urllib.request.Request(f"{OH}/rest/items/Reserve_Request", data=f"{spot}|{plate_}".encode(),
                                         method="POST", headers={"Content-Type": "text/plain"})
            try:
                urllib.request.urlopen(req, timeout=5).read()
            except Exception as exc:
                return self._send(502, {"error": str(exc)})
            P.event(f"застосунок: запит бронювання {spot} для {plate_}")
            always = bool(body.get("arrive"))
            P.reserved_arrival(spot, plate_, random.uniform(3, 5) if always else random.uniform(8, 16), always)
            return self._send(200, {"ok": True, "spot": spot, "plate": plate_})
        if parts == ["api", "survey"]:
            body = self._body()
            body["received"] = datetime.now().isoformat(timespec="seconds")
            DATA.mkdir(parents=True, exist_ok=True)
            with (DATA / "survey.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(body, ensure_ascii=False) + "\n")
            return self._send(200, {"ok": True})
        if parts == ["scenario", "rush"]:
            P.rush()
            return self._send(200, {"ok": True})
        if parts == ["sim", "clear"]:
            with P.lock:
                P.cars.clear()
                P.pending.clear()
                for s in SPOTS:
                    P.spot[s].update(occupied=False, plate=None, since=None, reserved=None)
            for s in SPOTS:
                P.publish_device(s)
            P.event("парковку очищено (тест)")
            return self._send(200, {"ok": True})
        if parts in (["sim", "pause"], ["sim", "resume"]):
            P.paused = parts[1] == "pause"
            P.event("рух машин зупинено (тест)" if P.paused else "рух машин відновлено")
            return self._send(200, {"ok": True, "paused": P.paused})
        if parts == ["fault", "reset"]:
            with P.lock:
                for d in P.dev.values():
                    if not d.booting:
                        d.offline = False
                for s in SPOTS:
                    if P.spot[s]["battery"] < 3.0:
                        P.spot[s]["battery"] = round(random.uniform(3.4, 3.6), 2)
            for d in P.dev:
                P.publish_device(d)
            P.event("усі пристрої знову в нормі")
            return self._send(200, {"ok": True})
        if len(parts) == 3 and parts[0] == "fault" and parts[1] in P.dev:
            dev, kind = parts[1], parts[2]
            if kind in ("offline", "ok"):
                with P.lock:
                    P.dev[dev].offline = kind == "offline"
                P.event(f"пристрій {dev}: {'вимкнено' if kind == 'offline' else 'знову працює'}")
                if kind == "ok":
                    P.publish_device(dev)
                return self._send(200, {"ok": True})
            if dev in P.spot and kind == "badvalue":
                with P.lock:
                    payload = P.spot_payload(dev)
                if "battery" in q:
                    if "bat_mv" in payload:
                        payload["bat_mv"] = int(float(q["battery"]) * 1000)
                    else:
                        payload["battery"] = float(q["battery"])
                if "rssi" in q:
                    payload["rssi"] = float(q["rssi"])
                P.raw_spot(dev, payload)
                return self._send(200, {"ok": True, "sent": payload})
            if dev in P.spot and kind == "jump":
                with P.lock:
                    P.spot[dev]["battery"] = round(P.spot[dev]["battery"] - 1.2, 2)
                    P.publish_device(dev)
                return self._send(200, {"ok": True, "battery": P.spot[dev]["battery"]})
            if dev in P.spot and kind == "flap":
                P.flap(dev)
                return self._send(200, {"ok": True})
            if dev in P.spot and kind == "garbage":
                P.raw_spot(dev, '{"spot": "%s", "occupied": tru' % dev)
                return self._send(200, {"ok": True})
        if len(parts) == 3 and parts[:2] == ["test", "spot"] and parts[2] in P.spot:
            body = self._body()
            with P.lock:
                for k in ("occupied", "battery", "rssi"):
                    if k in body:
                        P.spot[parts[2]][k] = body[k]
                P.publish_device(parts[2])
            return self._send(200, {"ok": True})
        if parts == ["test", "arrive"]:
            body = self._body()
            car = Car(body.get("plate") or plate(), body.get("kind", "regular"), float(body.get("hours", 100)), body.get("spot"))
            P.arrive(car)
            return self._send(200, {"ok": True, "plate": car.plate})
        if parts == ["test", "leave"]:
            body = self._body()
            car = P.cars.get(body.get("plate"))
            if car is None:
                return self._send(404, {"error": "no such car"})
            P.leave(car)
            return self._send(200, {"ok": True, "spot": car.spot})
        self._send(400, {"error": "unknown"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s")
    threading.Thread(target=P.run, daemon=True).start()
    log.info("parking sim: %d spots + %d devices, 1 day = %.0f min (x%.0f)", len(SPOTS), len(GATEWAY), DAY_MIN, SPEED)
    ThreadingHTTPServer(("0.0.0.0", 8098), Api).serve_forever()
