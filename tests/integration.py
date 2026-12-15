"""Інтеграційне тестування: взаємодія пристроїв, брокера, openHAB, шлюзу алертів і persistence.

docker compose --profile tools run --rm tools python tests/integration.py
"""
import json
import time
import urllib.parse

from common import ALERTS, BASE, MAILPIT, OH, Bus, Report, http, item, num, sim, sim_get, wait

R = Report("integration_tests", "Інтеграційні тести")
bus = Bus(topics=[f"{BASE}/#"])

sim("/sim/pause")
sim("/fault/reset")
time.sleep(8)
sim("/sim/clear")
wait(lambda: num("Free_Total") == 30, 15)

# ---------------------------------------------------------------- IT-01 повний цикл машини через усі компоненти
t0 = time.time()
plate = "IT0001AA"
sim("/test/arrive", {"plate": plate, "kind": "regular"})
req, _ = wait(lambda: bus.find(f"{BASE}/gate/entry/request", t0, plate), 5, 0.05)
cmd, _ = wait(lambda: bus.find(f"{BASE}/gate/entry/cmd", t0, plate), 5, 0.05)
spot, _ = wait(lambda: sim_get("/api/state")["cars"].get(plate), 10)
on, _ = wait(lambda: spot and item(f"Spot_{spot}") == "ON", 10, 0.2)
t_on = time.time()
disp, _ = wait(lambda: "ВІЛЬНО 29" in sim_get("/api/state")["display"], 10, 0.2)
t_disp = time.time()
lat_gate = (cmd[0][0] - req[0][0]) * 1000 if req and cmd else None
R.check("IT-01a", "Шлагбаум -> MQTT -> openHAB (рішення) -> MQTT -> шлагбаум", "рішення 'open' < 500 мс",
        f"{json.loads(cmd[0][1])['action'] if cmd else '-'}, затримка {lat_gate:.0f} мс" if lat_gate is not None else "немає відповіді",
        bool(cmd) and lat_gate < 500, "пристрій-openHAB-пристрій")
R.check("IT-01b", "Датчик місця -> openHAB: місце зайняте", f"Spot_{spot}=ON", f"Spot_{spot}={item(f'Spot_{spot}') if spot else '-'}",
        bool(on), "пристрій-openHAB", t_on - t0)
R.check("IT-01c", "openHAB -> табло на в'їзді (команда через MQTT, retained)", "табло 'ВІЛЬНО 29 ...' на пристрої",
        sim_get("/api/state")["display"], bool(disp), "openHAB-пристрій", t_disp - t0)
rev0 = num("Revenue_Today")
t1 = time.time()
sim("/test/leave", {"plate": plate})
ex, _ = wait(lambda: bus.find(f"{BASE}/gate/exit", t1, plate), 6, 0.05)
ses, s = wait(lambda: item("Last_Session").startswith(plate), 10, 0.2)
R.check("IT-01d", "Виїзний шлагбаум -> openHAB: сесія і оплата", "Last_Session з номером, Sessions/Revenue оновлені",
        item("Last_Session"), bool(ex) and bool(ses), "пристрій-openHAB", time.time() - t1)

# ---------------------------------------------------------------- IT-02 застосунок водія -> openHAB -> датчик/карта -> приїзд
t0 = time.time()
r = sim("/api/reserve", {"spot": "E04", "plate": "IT0002EV", "arrive": True})
res, _ = wait(lambda: bus.find(f"{BASE}/spot/E04/reserved", t0, "IT0002EV"), 8, 0.1)
on_map, _ = wait(lambda: sim_get("/api/state")["spots"]["E04"]["reserved"] == "IT0002EV", 5, 0.2)
R.check("IT-02a", "Застосунок водія -> REST openHAB -> правило -> MQTT retained -> карта", "E04 заброньоване на карті",
        f"MQTT: {'так' if res else 'ні'}, карта: {sim_get('/api/state')['spots']['E04']['reserved']}", bool(res) and bool(on_map),
        "застосунок-openHAB-пристрій", time.time() - t0)
done, s = wait(lambda: "виконана" in item("Event_Log") and item("Spot_E04") == "ON", 20)
R.check("IT-02b", "Водій з бронню приїхав: шлагбаум пускає, бронь закривається", "Spot_E04=ON, 'бронь ... виконана'",
        f"Spot_E04={item('Spot_E04')}, {item('Event_Log')[:55]}", bool(done), "наскрізний сценарій", s)
sim("/test/leave", {"plate": "IT0002EV"})

# ---------------------------------------------------------------- IT-03 retained-стан: новий клієнт одразу бачить стан
b2 = Bus(topics=[f"{BASE}/spot/+/state", f"{BASE}/openhab/status", f"{BASE}/display"], client_id="it-late-subscriber")
time.sleep(1.5)
with b2.lock:
    topics = {tp for _, tp, _ in b2.msgs}
spots = [t for t in topics if t.endswith("/state")]
R.check("IT-03", "Retained-повідомлення: новий клієнт отримує стан 30 місць, статус openHAB і табло", "30 + birth 'online' + табло",
        f"місць {len(spots)}, openhab/status={'так' if f'{BASE}/openhab/status' in topics else 'ні'}, табло={'так' if f'{BASE}/display' in topics else 'ні'}",
        len(spots) == 30 and f"{BASE}/openhab/status" in topics and f"{BASE}/display" in topics, "MQTT")
b2.close()

# ---------------------------------------------------------------- IT-04 прошивки і heartbeat: openHAB бачить те, що звітують пристрої
devs = sim_get("/api/devices")
mism = [d for d, v in devs.items() if item(f"Spot_{d}_FW" if v["type"] == "spot" else f"Dev_{d}_FW") != v["fw"]]
R.check("IT-04", "Версії прошивок 33 пристроїв в openHAB = версіям на пристроях", "0 розбіжностей", f"розбіжностей {len(mism)} {mism[:5]}",
        not mism, "моніторинг")
online = num("Dev_Online")
R.check("IT-05", "Усі 33 пристрої на зв'язку за heartbeat", "Dev_Online=33", f"{online:.0f}, offline: {item('Dev_Offline_List')}",
        online == 33, "моніторинг")

# ---------------------------------------------------------------- IT-06 persistence
def series(name, minutes=30):
    start = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - minutes * 60))
    d = http("GET", f"{OH}/rest/persistence/items/{name}?serviceId=rrd4j&starttime={urllib.parse.quote(start)}")
    return [(p["time"], float(p["state"])) for p in d.get("data", [])]


for i, name in enumerate(["Occupancy_Pct", "Free_Total", "Revenue_Today", "KPI_Uptime_Pct", "KPI_Msgs_Min", "Dev_Online"]):
    pts = series(name)
    gaps = [b[0] - a[0] for a, b in zip(pts, pts[1:])]
    R.check(f"IT-06{'abcdef'[i]}", f"RRD4j зберігає {name} щохвилини", "точки кожні 60 с, без пропусків > 2 хв",
            f"{len(pts)} точок за 30 хв, найбільший інтервал {max(gaps) / 1000 if gaps else 0:.0f} с",
            len(pts) >= 5 and (max(gaps) if gaps else 0) <= 120000, "persistence")

time.sleep(61)   # ще одна точка everyMinute
pts = series("Free_Total", 3)
cur = num("Free_Total")
R.check("IT-06g", "Остання точка RRD4j збігається з поточним станом item", f"Free_Total={cur:.0f}",
        f"остання точка {pts[-1][1] if pts else '-'}", bool(pts) and abs(pts[-1][1] - cur) <= 1, "persistence")

# ---------------------------------------------------------------- IT-07 алерт: openHAB -> шлюз -> email
t0 = time.time()
sim("/fault/B05/badvalue?battery=7.5")
a, s = wait(lambda: [x for x in http("GET", f"{ALERTS}/alerts") if "B05" in x.get("text", "") and x.get("received", "") >= time.strftime("%Y-%m-%dT%H:%M", time.localtime(t0 - 60))], 15)
R.check("IT-07a", "Аномалія -> правило openHAB -> HTTP POST у шлюз алертів", "алерт про B05 у шлюзі", a[0]["text"][:70] if a else "немає",
        bool(a), "openHAB-шлюз", s)
m, s = wait(lambda: [x for x in http("GET", f"{MAILPIT}/api/v1/messages?limit=50")["messages"] if "B05" in x["Subject"]], 15)
R.check("IT-07b", "Шлюз -> SMTP -> поштова скринька адміністратора (Mailpit)", "лист з темою про B05",
        m[0]["Subject"][:80] if m else "немає листа", bool(m), "шлюз-email", s)
R.check("IT-07c", "Канали Telegram і Pushover без токенів не ламають доставку email", "telegram: 'не налаштовано', email: ok",
        json.dumps(a[0]["delivery"], ensure_ascii=False) if a else "-", bool(a) and a[0]["delivery"].get("email") == "ok", "шлюз")

sim("/fault/reset")
sim("/sim/resume")
bus.close()
ok = R.save("Перевіряється взаємодія компонентів: емулятор пристроїв (датчики, шлагбауми, табло) <-> Mosquitto <-> openHAB "
            "(правила, persistence RRD4j) <-> шлюз алертів <-> SMTP (Mailpit).")
raise SystemExit(0 if ok else 1)
