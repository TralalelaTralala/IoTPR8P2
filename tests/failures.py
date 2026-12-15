"""Симуляція збоїв і перевірка resilience / recovery. Запуск на хості з папки проєкту (потрібен docker CLI):

python tests/failures.py

Для кожного збою міряється: за скільки система його виявила (MTTD), чи дійшов алерт адміністратору (лист у Mailpit),
як система поводилась під час збою і за скільки відновилась після усунення причини (MTTR).
"""
import json
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

OH = "http://127.0.0.1:8089"
SIM = "http://127.0.0.1:8099"
MAILPIT = "http://127.0.0.1:8025"
ALERTS = "http://127.0.0.1:8095"
ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
rows = []


def http(method, url, body=None, ctype="application/json", timeout=10):
    data = None if body is None else (body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode())
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": ctype} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return raw.decode()


def item(name):
    try:
        with urllib.request.urlopen(f"{OH}/rest/items/{name}/state", timeout=5) as r:
            return r.read().decode()
    except Exception:  # noqa: BLE001
        return "недоступно"


def num(name):
    try:
        return float(item(name))
    except ValueError:
        return float("nan")


def sim(path):
    return http("POST", f"{SIM}{path}", {})


def docker(*a):
    return subprocess.run(["docker", *a], capture_output=True, text=True, encoding="utf-8").stdout.strip()


def mqtt_pub(topic, payload):
    docker("exec", "iotpr8p2-mosquitto", "mosquitto_pub", "-t", topic, "-m", payload if isinstance(payload, str) else json.dumps(payload), "-q", "1")


def wait(cond, timeout, step=1.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            v = cond()
        except Exception:  # noqa: BLE001
            v = None
        if v:
            return v, time.time() - t0
        time.sleep(step)
    return None, time.time() - t0


def mails_since(t0, text):
    try:
        msgs = http("GET", f"{MAILPIT}/api/v1/messages?limit=100")["messages"]
    except Exception:  # noqa: BLE001
        return []
    since = datetime.fromtimestamp(t0 - 2).astimezone()
    return [m["Subject"] for m in msgs if text in m["Subject"] and datetime.fromisoformat(m["Created"].replace("Z", "+00:00")) >= since]


def mail_wait(t0, text, timeout=20):
    v, _ = wait(lambda: mails_since(t0, text), timeout)
    return v[0] if v else None


def record(fid, fault, how, detect, behaviour, alert, recovery, ok):
    rows.append({"id": fid, "fault": fault, "how": how, "detect": detect, "behaviour": behaviour, "alert": alert,
                 "recovery": recovery, "status": "PASS" if ok else "FAIL"})
    print(f"[{'PASS' if ok else 'FAIL'}] {fid} {fault}: виявлено {detect}; {behaviour}; алерт: {alert}; відновлення: {recovery}", flush=True)


def wait_healthy(timeout=180):
    """Система в нормі: усі 33 пристрої з підтвердженим heartbeat, список "без зв'язку" порожній, брокер ONLINE."""
    return wait(lambda: num("Dev_Online") == 33 and item("Dev_Offline_List") == "немає"
                and item("MQTT_Broker_Status").startswith("ONLINE"), timeout, 2)


# ---------------------------------------------------------------- підготовка
sim("/fault/reset")
_, _ = wait_healthy()
print("система в нормі, починаємо", flush=True)

# ---------------------------------------------------------------- F-01 вимкнення датчика місця
http("POST", f"{SIM}/test/spot/A12", {"occupied": False})       # свіжий heartbeat, відлік - від останнього повідомлення
t0 = time.time()
sim("/fault/A12/offline")
v, td = wait(lambda: item("Spot_A12_Online") == "OFF", 150)
free_ok, _ = wait(lambda: "A12" in item("Dev_Offline_List") and item("Alert_Sensor") == "ON", 10)   # список оновлюється в тому ж циклі
mail = mail_wait(t0, "A12")
t1 = time.time()
sim("/fault/A12/ok")
r, tr = wait(lambda: item("Spot_A12_Online") == "ON", 60)
mail_r = mail_wait(t1, "ВІДНОВЛЕНО: A12")
record("F-01", "Датчик місця A12 вимкнувся (розряд, поломка)", "POST /fault/A12/offline - датчик перестає слати heartbeat",
       f"{td:.0f} с (поріг 3 x heartbeat)", "A12 у списку без зв'язку, місце не рахується вільним, табло показує на 1 менше",
       mail or "немає", f"{tr:.0f} с після увімкнення, лист «ВІДНОВЛЕНО»: {'так' if mail_r else 'ні'}",
       bool(v) and bool(mail) and bool(r) and bool(free_ok) and bool(mail_r))

# ---------------------------------------------------------------- F-02 вимкнення в'їзного шлагбаума
t0 = time.time()
ta0 = int(json.loads(urllib.request.urlopen(f"{SIM}/api/state").read())["turned_away"])
sim("/fault/GATE_IN/offline")
http("POST", f"{SIM}/test/arrive", {"plate": "GATEDN1AA"})
v, td = wait(lambda: item("Dev_GATE_IN_Online") == "OFF", 150)
ta1 = int(json.loads(urllib.request.urlopen(f"{SIM}/api/state").read())["turned_away"])
mail = mail_wait(t0, "GATE_IN")
t1 = time.time()
sim("/fault/GATE_IN/ok")
r, tr = wait(lambda: item("Dev_GATE_IN_Online") == "ON", 60)
record("F-02", "В'їзний шлагбаум (контролер з камерою) вимкнувся", "POST /fault/GATE_IN/offline",
       f"{td:.0f} с", f"машини не можуть заїхати (відмов +{ta1 - ta0}), CRITICAL-алерт", mail or "немає",
       f"{tr:.0f} с", bool(v) and bool(mail) and "CRITICAL" in (mail or "") and bool(r))

# ---------------------------------------------------------------- F-03 некоректні і нереалістичні значення
q0, st0, bat0 = num("Quarantined"), item("Spot_B02"), item("Spot_B02_Battery")
t0 = time.time()
sim("/fault/B02/badvalue?battery=9.9")
sim("/fault/B03/badvalue?rssi=5")
sim("/fault/B04/garbage")
v, td = wait(lambda: num("Quarantined") - q0 >= 3, 20, 0.5)
mail = mail_wait(t0, "B0")
record("F-03", "Некоректні значення: 9.9 В, RSSI +5 dBm, пошкоджений JSON", "POST /fault/<місце>/badvalue, /garbage",
       f"{td:.1f} с", f"3 повідомлення в карантині, стан і показники не змінились (B02 {st0}, батарея {bat0} -> {item('Spot_B02_Battery')})",
       mail or "немає", "не потрібне: наступний коректний heartbeat приймається",
       bool(v) and item("Spot_B02_Battery") == bat0 and bool(mail))

# ---------------------------------------------------------------- F-04 різкий стрибок показника
j0 = num("Anomaly_Jump")
t0 = time.time()
sim("/fault/B06/jump")
v, td = wait(lambda: num("Anomaly_Jump") > j0, 20, 0.5)
mail = mail_wait(t0, "B06")
time.sleep(1)
sim("/fault/reset")
record("F-04", "Різкий стрибок: напруга батареї B06 впала на 1.2 В за один інтервал", "POST /fault/B06/jump",
       f"{td:.1f} с", item("Anomaly_Last")[9:90], mail or "немає", "після заміни батареї (reset) - норма", bool(v) and bool(mail))

# ---------------------------------------------------------------- F-05 брязкіт датчика
f0 = num("Anomaly_Flapping")
t0 = time.time()
sim("/fault/B08/flap")
v, td = wait(lambda: num("Anomaly_Flapping") > f0, 20, 0.5)
mail = mail_wait(t0, "B08")
record("F-05", "Брязкіт: датчик B08 перемикає стан 10 разів за 5 с (перешкоди / несправність)", "POST /fault/B08/flap",
       f"{td:.1f} с", "аномалія «перемикань за 60 с», алерт один раз (без шквалу листів)", mail or "немає", "-",
       bool(v) and bool(mail) and len(mails_since(t0, "B08")) == 1)

# ---------------------------------------------------------------- F-06 відсутність даних від усіх пристроїв (шлюз завис)
t0 = time.time()
docker("pause", "iotpr8p2-parking-sim")
v_all, td_all = wait(lambda: mails_since(t0, "Жодного повідомлення"), 120, 2)
v_lwt, td_lwt = wait(lambda: item("Sim_Status") == "offline", 60, 2)
mail = mail_wait(t0, "Жодного повідомлення", 5)
mail_lwt = mail_wait(t0, "LWT", 5)
t1 = time.time()
docker("unpause", "iotpr8p2-parking-sim")
r, tr = wait(lambda: num("Dev_Online") == 33 and item("Sim_Status") == "online", 180, 2)
record("F-06", "Зник зв'язок з усім майданчиком (шлюз / мережа завис)", "docker pause iotpr8p2-parking-sim",
       f"{td_all:.0f} с - «жодного повідомлення», LWT шлюзу через {td_lwt + td_all:.0f} с",
       "CRITICAL «немає даних від пристроїв» замість 33 окремих листів", f"{mail or 'немає'}; LWT: {'так' if mail_lwt else 'ні'}",
       f"{tr:.0f} с: шлюз перепідключився, усі 33 пристрої на зв'язку; окремих листів про пристрої: {len(mails_since(t0, 'без зв'))}",
       bool(mail) and bool(r) and len(mails_since(t0, "без зв")) == 0)

# ---------------------------------------------------------------- F-07 брокер MQTT недоступний
_, _ = wait_healthy()
rev0 = num("Revenue_Today")
t0 = time.time()
docker("stop", "iotpr8p2-mosquitto")
v, td = wait(lambda: not item("MQTT_Broker_Status").startswith("ONLINE"), 60, 1)
mail = mail_wait(t0, "Брокер MQTT", 40)       # алерт - після підтвердження 15 с
http("POST", f"{SIM}/test/arrive", {"plate": "NOBRK1AA"})
auto, _ = wait(lambda: "NOBRK1AA" in json.loads(urllib.request.urlopen(f"{SIM}/api/state").read())["cars"], 15)
time.sleep(10)
t1 = time.time()
docker("start", "iotpr8p2-mosquitto")
r, tr = wait(lambda: item("MQTT_Broker_Status").startswith("ONLINE"), 120, 1)
r2, tr2 = wait(lambda: num("Dev_Online") == 33, 180, 2)
mail_r = mail_wait(t1, "Брокер MQTT")
record("F-07", "Брокер MQTT Mosquitto впав", "docker stop iotpr8p2-mosquitto на ~30 с",
       f"{td:.0f} с (статус bridge-thing)",
       f"алерт пішов по HTTP в обхід брокера; шлагбаум без відповіді openHAB через 6 с пустив машину в автономному режимі: {'так' if auto else 'ні'}",
       mail or "немає", f"openHAB перепідключився за {tr:.0f} с, усі пристрої на зв'язку через {tr + tr2:.0f} с; «ВІДНОВЛЕНО»: {'так' if mail_r else 'ні'}",
       bool(v) and bool(mail) and bool(auto) and bool(r) and bool(r2))

# ---------------------------------------------------------------- F-08 перезапуск openHAB
_, _ = wait_healthy()
before = {i: item(i) for i in ("Revenue_Today", "Sessions_Today", "KPI_Uptime_Pct", "Anomaly_Total", "Alerts_Total")}
t0 = time.time()
docker("restart", "iotpr8p2-openhab")
http("POST", f"{SIM}/test/arrive", {"plate": "NOOH01AA"})
auto, _ = wait(lambda: "NOOH01AA" in json.loads(urllib.request.urlopen(f"{SIM}/api/state").read())["cars"], 20)
time.sleep(15)                                   # даємо контейнеру зупинитись, щоб не прочитати стан старого процесу
r, tr = wait_healthy(600)
tr += 15
after = {i: item(i) for i in before}
restored = all(after[i] not in ("NULL", "недоступно") for i in before)
false_broker = mails_since(t0, "Брокер MQTT недоступний")
record("F-08", "Перезапуск / падіння openHAB", "docker restart iotpr8p2-openhab",
       "-", f"шлагбаум працював автономно: {'так' if auto else 'ні'}; після старту стан місць прийшов з retained MQTT",
       f"не потрібен (плановий перезапуск); хибних алертів «брокер недоступний»: {len(false_broker)}",
       f"{tr:.0f} с до повної роботи; restoreOnStartup: " + ", ".join(f"{k} {before[k]} -> {after[k]}" for k in ("Revenue_Today", "Anomaly_Total")),
       bool(auto) and bool(r) and restored and not false_broker)

# ---------------------------------------------------------------- F-09 шлюз алертів недоступний
_, _ = wait_healthy()
docker("stop", "iotpr8p2-alert-gateway")
t0 = time.time()
sim("/fault/B01/badvalue?battery=0.5")
v, td = wait(lambda: "черзі" in item("Alert_Gateway"), 30, 1)
queued = item("Alert_Gateway")
rules_ok = num("KPI_Msgs_Min") > 0             # правила і далі обробляють повідомлення пристроїв
time.sleep(20)                                   # шлюз лежить ще 20 с
lost_while_down = not mails_since(t0, "B01")
t1 = time.time()
docker("start", "iotpr8p2-alert-gateway")
mail, tr = wait(lambda: mails_since(t0, "B01"), 60)
record("F-09", "Шлюз алертів недоступний", "docker stop iotpr8p2-alert-gateway на ~25 с",
       f"{td:.0f} с (Alert_Gateway: «{queued[:45]}»)",
       f"правила працюють далі, моніторинг не зупинився: {'так' if rules_ok else 'ні'}; алерт про B01 у черзі openHAB, не втрачено",
       f"після старту шлюзу: {mail[0] if mail else 'немає'}",
       f"черга доставлена за {tr:.0f} с після старту шлюзу; Alert_Gateway: «{item('Alert_Gateway')[:40]}»",
       bool(v) and rules_ok and lost_while_down and bool(mail))

# ---------------------------------------------------------------- F-10 пошкоджений образ прошивки
# цільова версія - не та, що зараз на датчику (інакше пристрій чесно відповість "вже на цій версії")
cur, _ = wait(lambda: item("Spot_D02_FW") if item("Spot_D02_FW") not in ("NULL", "UNDEF", "недоступно") else None, 120, 2)
target = "1.0.0" if cur.startswith("2") else "2.0.0"
manifest = json.loads((ROOT / "ota" / f"v{target[:3]}" / "manifest.json").read_text(encoding="utf-8"))
pkg = manifest["packages"]["spot"]
t0 = time.time()
mqtt_pub("parking/lot1/device/D02/ota/cmd", {"version": target, "url": f"http://parking-sim:8098/ota/{pkg['file']}",
                                             "sha256": "0" * 64, "config": manifest["config"], "campaign": "test-corrupt"})
v, td = wait(lambda: "D02: failed" in item("OTA_Last"), 30, 1)
mail = mail_wait(t0, "D02")
record("F-10", "Пошкоджений / підмінений образ прошивки", f"OTA-команда {cur} -> {target} з невірною SHA-256",
       f"{td:.0f} с", f"датчик відкинув образ, лишився на {item('Spot_D02_FW')}, перезавантаження не було",
       mail or "немає", "не потрібне", bool(v) and item("Spot_D02_FW") == cur and bool(mail))

sim("/fault/reset")

# ---------------------------------------------------------------- звіт
passed = sum(r["status"] == "PASS" for r in rows)
lines = ["# Симуляція збоїв: resilience і recovery", "",
         f"Запуск: {datetime.now():%Y-%m-%d %H:%M}. Результат: **{passed} з {len(rows)} PASS**.", "",
         "MTTD - час від збою до його виявлення системою; MTTR - час від усунення причини до повної роботи.", "",
         "| ID | Збій | Як симулювали | Виявлення (MTTD) | Поведінка системи | Алерт адміністратору (тема листа) | Відновлення (MTTR) | Статус |",
         "|---|---|---|---|---|---|---|---|"]
for r in rows:
    esc = lambda s: str(s).replace("|", "\\|")  # noqa: E731
    lines.append(f"| {r['id']} | {esc(r['fault'])} | {esc(r['how'])} | {esc(r['detect'])} | {esc(r['behaviour'])} | {esc(r['alert'])} | "
                 f"{esc(r['recovery'])} | {'✅' if r['status'] == 'PASS' else '❌'} {r['status']} |")
RESULTS.mkdir(exist_ok=True)
(RESULTS / "failures.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
(RESULTS / "failures.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"\n{passed}/{len(rows)} PASS -> results/failures.md")
sys.exit(0 if passed == len(rows) else 1)
