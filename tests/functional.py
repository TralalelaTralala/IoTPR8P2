"""Функціональне тестування: усі use cases, граничні значення датчиків і тарифу, edge cases.

docker compose --profile tools run --rm tools python tests/functional.py

Перед тестами рух машин у симуляторі зупиняється (/sim/pause), щоб стан був детермінованим;
після тестів - відновлюється, несправності знімаються.
"""
import json
import time

from common import BASE, Bus, Report, item, num, set_item, sim, sim_get, wait

R = Report("functional_tests", "Функціональні тести (test scenarios)")
bus = Bus(topics=[f"{BASE}/#"])


def free(z="Total"):
    return num(f"Free_{z}")


def spot_state(s):
    return item(f"Spot_{s}")


def exit_event(plate, spot, kind, minutes, reserved=False):
    """Виїзд машини з відомою тривалістю: шлагбаум публікує подію з часом в'їзду і виїзду (час парковки)."""
    entry = "2026-12-20T08:00:00"
    t = time.strptime(entry, "%Y-%m-%dT%H:%M:%S")
    exit_ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.mktime(t) + minutes * 60))
    before = num("Revenue_Today")
    bus.pub(f"{BASE}/gate/exit", {"plate": plate, "spot": spot, "kind": kind, "entry_ts": entry, "sim_ts": exit_ts})
    v, s = wait(lambda: item("Last_Session").startswith(plate), 10)
    return num("Last_Fee"), num("Revenue_Today") - before, s


def entry_decision(plate, kind, spot=None):
    t0 = time.time()
    sim("/test/arrive", {"plate": plate, "kind": kind, **({"spot": spot} if spot else {})})
    msgs, s = wait(lambda: bus.find(f"{BASE}/gate/entry/cmd", t0, plate), 10, 0.1)
    return (json.loads(msgs[0][1]) if msgs else {}), (msgs[0][0] - t0 if msgs else s)


# ---------------------------------------------------------------- підготовка
sim("/sim/pause")
sim("/fault/reset")
time.sleep(8)                     # машини, що вже під'їхали до шлагбаума, встигають стати на місця
sim("/sim/clear")                 # прибираємо всі машини: старт з порожньої парковки
for s in sim_get("/api/state")["spots"]:
    sim(f"/test/spot/{s}", {"occupied": False, "battery": 3.5, "rssi": -85})
wait(lambda: free() == 30, 15)
q0 = num("Quarantined")

# ---------------------------------------------------------------- UC-1: стан місць і табло
v, s = wait(lambda: free() == 30 and "ВІЛЬНО 30" in item("Entry_Display"), 10)
R.check("TC-01", "Порожня парковка: табло і зведення", "Free_Total=30, табло 'ВІЛЬНО 30 | A:16 B:8 E:4 D:2'",
        f"{free():.0f}, {item('Entry_Display')}", bool(v), "use case UC-1", s)

sim("/test/spot/A01", {"occupied": True})
v, s = wait(lambda: spot_state("A01") == "ON" and free("A") == 15 and free() == 29, 10)
R.check("TC-02", "Машина стає на A01", "Spot_A01=ON, Free_A 16->15, Free_Total 30->29",
        f"A01={spot_state('A01')}, Free_A={free('A'):.0f}, Free_Total={free():.0f}", bool(v), "use case UC-1", s)

sim("/test/spot/A01", {"occupied": False})
v, s = wait(lambda: spot_state("A01") == "OFF" and free() == 30, 10)
R.check("TC-03", "Машина звільняє A01", "Spot_A01=OFF, Free_Total=30", f"A01={spot_state('A01')}, Free_Total={free():.0f}",
        bool(v), "use case UC-1", s)

# ---------------------------------------------------------------- UC-2: в'їзд
d, s = entry_decision("TT0001AA", "regular")
R.check("TC-04", "В'їзд звичайного авто, місця є", "action=open менше ніж за 1 с", f"{d.get('action')} ({d.get('reason')})",
        d.get("action") == "open" and s < 1, "use case UC-2", s)
wait(lambda: "TT0001AA" in sim_get("/api/state")["cars"], 8)
car_spot = sim_get("/api/state")["cars"].get("TT0001AA")
v, s = wait(lambda: car_spot and spot_state(car_spot) == "ON", 10)
R.check("TC-05", "Після в'їзду машина займає місце, openHAB бачить його зайнятим", "Spot_<місце>=ON",
        f"місце {car_spot}: {spot_state(car_spot) if car_spot else '-'}", bool(v), "use case UC-2", s)

# ---------------------------------------------------------------- UC-3: виїзд і оплата (граничні значення тарифу)
sim("/test/leave", {"plate": "TT0001AA"})
v, s = wait(lambda: item("Last_Session").startswith("TT0001AA"), 10)
R.check("TC-06", "Виїзд машини через шлагбаум", "сесія закрита, Last_Session з номером TT0001AA", item("Last_Session"),
        bool(v), "use case UC-3", s)

cases = [
    ("TC-07", "Стоянка рівно 15 хв (межа безкоштовного часу)", 15, "A02", "regular", 0),
    ("TC-08", "Стоянка 16 хв (перша хвилина платного часу)", 16, "A02", "regular", 15),
    ("TC-09", "Стоянка 30 хв (межа першого блоку)", 30, "A02", "regular", 15),
    ("TC-10", "Стоянка 31 хв (початок другого блоку)", 31, "A02", "regular", 30),
    ("TC-11", "Стоянка 10 год (добовий максимум 200 грн)", 600, "B02", "regular", 200),
    ("TC-12", "Стоянка 24 год 30 хв (доба + блок)", 1470, "B02", "regular", 215),
    ("TC-13", "Електромобіль 60 хв на E01 (стоянка + зарядка 7 кВт·год)", 60, "E01", "ev", 30 + 56),
    ("TC-14", "Авто з дозволом на місці D, 3 год (безкоштовно)", 180, "D01", "disabled", 0),
    ("TC-15", "Звичайне авто на місці D, 3 год (платить за тарифом)", 180, "D01", "regular", 90),
]
for i, (tc, name, minutes, spot, kind, expect) in enumerate(cases):
    fee, rev, s = exit_event(f"FE{i:04d}TT", spot, kind, minutes)
    R.check(tc, name, f"{expect} грн, виручка +{expect}", f"{fee:.0f} грн, виручка +{rev:.0f}",
            fee == expect and abs(rev - expect) < 0.01, "межа тарифу", s)

# ---------------------------------------------------------------- UC-4: бронювання
set_item("NoShow_Today", 0)
sim("/test/spot/E02", {"occupied": False})
wait(lambda: free("E") == 4, 8)
set_item("Reserve_Request", "NULL")
from common import command  # noqa: E402
command("Reserve_Request", "E02|AA1234BC")
v, s = wait(lambda: "AA1234BC" in item("Spot_E02_Res") and free("E") == 3, 10)
R.check("TC-16", "Бронювання вільного місця E02", "Spot_E02_Res='AA1234BC до ..', Free_E 4->3, місце жовте на карті",
        f"{item('Spot_E02_Res')}, Free_E={free('E'):.0f}, sim reserved={sim_get('/api/state')['spots']['E02']['reserved']}",
        bool(v) and sim_get("/api/state")["spots"]["E02"]["reserved"] == "AA1234BC", "use case UC-4", s)

d, s = entry_decision("AA1234BC", "ev", "E02")
R.check("TC-17", "Приїзд водія з бронню", "action=open, reason='бронь'", f"{d.get('action')} ({d.get('reason')})",
        d.get("action") == "open" and d.get("reason") == "бронь", "use case UC-4", s)
v, s = wait(lambda: item("Spot_E02_Res") == "-" and "виконана" in item("Event_Log"), 15)
R.check("TC-18", "Бронь виконана, коли водій став на своє місце", "Spot_E02_Res='-', журнал 'виконана'",
        f"{item('Spot_E02_Res')}, журнал: {item('Event_Log')[:60]}", bool(v), "use case UC-4", s)
time.sleep(1)

command("Reserve_Request", "E02|BB0000BB")
time.sleep(2)
R.check("TC-19", "Бронювання зайнятого місця (edge case)", "відхилено, бронь не створена",
        item("Event_Log")[:70], "відхилено" in item("Event_Log") and "BB0000BB" not in item("Spot_E02_Res"), "edge case")

sim("/test/leave", {"plate": "AA1234BC"})        # водій з бронню їде, E02 знову вільне
wait(lambda: spot_state("E02") == "OFF", 8)
command("Reserve_Request", "Z99|BB0000BB")
time.sleep(2)
R.check("TC-20", "Бронювання неіснуючого місця Z99 (edge case)", "відхилено: невірні дані", item("Event_Log")[:70],
        "невірні дані" in item("Event_Log"), "edge case")

sim("/test/spot/E03", {"occupied": False})
command("Reserve_Request", "E03|NS0001NS")
wait(lambda: "NS0001NS" in item("Spot_E03_Res"), 8)
v, s = wait(lambda: item("Spot_E03_Res") == "-" and num("NoShow_Today") >= 1, 60)
R.check("TC-21", "Водій не приїхав: бронь знімається через 30 хв часу парковки (~25 с)", "бронь скасована, NoShow_Today+1",
        f"Spot_E03_Res={item('Spot_E03_Res')}, NoShow={num('NoShow_Today'):.0f}", bool(v), "use case UC-4", s)

# ---------------------------------------------------------------- UC-6: година пік, відмова, поріг заповненості 90 %
sim_get("/api/state")
for s_ in [f"A{i:02d}" for i in range(1, 17)] + [f"B{i:02d}" for i in range(1, 9)]:
    sim(f"/test/spot/{s_}", {"occupied": True})
wait(lambda: free("A") == 0 and free("B") == 0, 15)
d, s = entry_decision("FULL001AA", "regular")
R.check("TC-22", "Загальні місця A/B зайняті, приїздить звичайне авто", "deny 'загальні місця зайняті'",
        f"{d.get('action')} ({d.get('reason')})", d.get("action") == "deny" and "загальні" in d.get("reason", ""), "use case UC-6", s)
d, s = entry_decision("FULLEV1AA", "ev")
R.check("TC-23", "Загальні зайняті, приїздить електромобіль (є місця E)", "open", f"{d.get('action')} ({d.get('reason')})",
        d.get("action") == "open", "use case UC-6", s)
wait(lambda: "FULLEV1AA" in sim_get("/api/state")["cars"], 8)
ev_spot = sim_get("/api/state")["cars"].get("FULLEV1AA")

# зараз зайнято 24 (A,B) + 1 (електромобіль) = 25 з 30 -> 83 %; доводимо до 26 (87 %) і 27 (90 %)
others = [x for x in ["E01", "E03", "E04", "D01", "D02"] if x != ev_spot]
sim(f"/test/spot/{others[0]}", {"occupied": True})
v, s = wait(lambda: num("Occupancy_Pct") == 87, 10)
time.sleep(6)
R.check("TC-24", "Заповненість 26/30 = 87 % (нижче порогу 90 %)", "Alert_Full=OFF",
        f"{num('Occupancy_Pct'):.0f} %, Alert_Full={item('Alert_Full')}", item("Alert_Full") == "OFF", "межа порогу", s)
sim(f"/test/spot/{others[1]}", {"occupied": True})
v, s = wait(lambda: item("Alert_Full") == "ON", 10)
R.check("TC-25", "Заповненість 27/30 = 90 % (рівно поріг)", "Alert_Full=ON, алерт адміністратору",
        f"{num('Occupancy_Pct'):.0f} %, Alert_Full={item('Alert_Full')}", bool(v), "межа порогу", s)
for s_ in [f"A{i:02d}" for i in range(1, 17)] + [f"B{i:02d}" for i in range(1, 9)] + others[:2]:
    sim(f"/test/spot/{s_}", {"occupied": False})
if ev_spot:
    sim("/test/leave", {"plate": "FULLEV1AA"})
v, s = wait(lambda: item("Alert_Full") == "OFF" and free() >= 29, 15)
R.check("TC-26", "Парковка звільнилась", "Alert_Full=OFF", f"Alert_Full={item('Alert_Full')}, вільно {free():.0f}", bool(v),
        "use case UC-6", s)

# ---------------------------------------------------------------- граничні значення датчиків
def battery_case(tc, value, accepted, spot="A05"):
    before_q = num("Quarantined")
    sim(f"/test/spot/{spot}", {"battery": value})
    if accepted:
        v, s = wait(lambda: abs(num(f"Spot_{spot}_Battery") - value) < 0.001, 8)
    else:
        v, s = wait(lambda: num("Quarantined") > before_q, 8)
    R.check(tc, f"Напруга батареї {value} В", "прийнято" if accepted else "відкинуто (карантин), item не змінено",
            f"Battery item={num(f'Spot_{spot}_Battery')}, карантин +{num('Quarantined') - before_q:.0f}", bool(v), "межа датчика", s)


# крок напруги між повідомленнями < 0.3 В, щоб не спрацював детектор різкого стрибка
sim("/test/spot/A05", {"battery": 3.25}); time.sleep(1.5)  # noqa: E702
battery_case("TC-27", 3.0, True)
time.sleep(6)
R.check("TC-28", "Напруга 3.00 В - межа низького заряду (тривога, якщо < 3.0)", "Alert_Battery=OFF",
        f"Alert_Battery={item('Alert_Battery')}", item("Alert_Battery") == "OFF", "межа порогу")
sim("/test/spot/A05", {"battery": 2.99})
v, s = wait(lambda: item("Alert_Battery") == "ON", 10)
R.check("TC-29", "Напруга 2.99 В", "Alert_Battery=ON", f"Alert_Battery={item('Alert_Battery')}", bool(v), "межа порогу", s)
sim("/test/spot/A05", {"battery": 2.8}); time.sleep(1.5)  # noqa: E702
sim("/test/spot/A05", {"battery": 2.6}); time.sleep(1.5)  # noqa: E702
sim("/test/spot/A05", {"battery": 2.4}); time.sleep(1.5)  # noqa: E702
sim("/test/spot/A05", {"battery": 2.2}); time.sleep(1.5)  # noqa: E702
battery_case("TC-30", 2.0, True)
battery_case("TC-31", 1.99, False)
for v_ in (2.3, 2.6, 2.9, 3.2, 3.5, 3.8, 4.1):
    sim("/test/spot/A05", {"battery": v_}); time.sleep(1.2)  # noqa: E702
battery_case("TC-32", 4.2, True)
battery_case("TC-33", 4.21, False)
for v_ in (3.9, 3.6, 3.5):
    sim("/test/spot/A05", {"battery": v_}); time.sleep(1.2)  # noqa: E702


def rssi_case(tc, value, accepted, spot="A06"):
    before_q = num("Quarantined")
    sim(f"/test/spot/{spot}", {"rssi": value})
    if accepted:
        v, s = wait(lambda: num(f"Spot_{spot}_RSSI") == value, 8)
    else:
        v, s = wait(lambda: num("Quarantined") > before_q, 8)
    R.check(tc, f"RSSI {value} dBm", "прийнято" if accepted else "відкинуто (карантин)",
            f"RSSI item={num(f'Spot_{spot}_RSSI'):.0f}, карантин +{num('Quarantined') - before_q:.0f}", bool(v), "межа датчика", s)


for v_ in (-60, -40):
    sim("/test/spot/A06", {"rssi": v_}); time.sleep(1.2)  # noqa: E702
rssi_case("TC-34", -30, True)
rssi_case("TC-35", -29, False)
for v_ in (-50, -70, -90, -110, -130):
    sim("/test/spot/A06", {"rssi": v_}); time.sleep(1.2)  # noqa: E702
rssi_case("TC-36", -140, True)
rssi_case("TC-37", -141, False)
for v_ in (-120, -100, -85):
    sim("/test/spot/A06", {"rssi": v_}); time.sleep(1.2)  # noqa: E702

# ---------------------------------------------------------------- некоректні повідомлення (edge cases)
before_q, st = num("Quarantined"), spot_state("A07")
sim("/fault/A07/garbage")
v, s = wait(lambda: num("Quarantined") > before_q, 8)
R.check("TC-38", "Пошкоджений JSON від датчика A07", "відкинуто, стан місця не змінився, аномалія 'некоректний JSON'",
        f"карантин +{num('Quarantined') - before_q:.0f}, Spot_A07 {st}->{spot_state('A07')}, {item('Anomaly_Last')[:60]}",
        bool(v) and spot_state("A07") == st and "JSON" in item("Anomaly_Last"), "edge case", s)

before_q = num("Quarantined")
bus.pub(f"{BASE}/spot/Z99/state", {"spot": "Z99", "occupied": True, "battery": 3.5, "rssi": -80})
v, s = wait(lambda: num("Quarantined") > before_q, 8)
R.check("TC-39", "Повідомлення від невідомого пристрою Z99", "відкинуто, аномалія 'невідоме місце'", item("Anomaly_Last")[:70],
        bool(v) and "Z99" in item("Anomaly_Last"), "edge case", s)

before_q = num("Quarantined")
bus.pub(f"{BASE}/spot/A08/state", {"spot": "A08", "occupied": "maybe", "battery": 3.5, "rssi": -80})
v, s = wait(lambda: num("Quarantined") > before_q, 8)
R.check("TC-40", "Стан місця не 0/1 ('maybe')", "відкинуто", item("Anomaly_Last")[:70], bool(v), "edge case", s)

bus.pub(f"{BASE}/spot/A10/state", {"v": 2, "spot": "A10", "occ": 1, "bat_mv": 3456, "rssi": -77, "temp_c": 6.5, "fw": "2.0.0",
                                   "hb": 45, "seq": 1, "sim_ts": "2026-12-15T10:00:00"})
v, s = wait(lambda: abs(num("Spot_A10_Battery") - 3.456) < 0.001 and spot_state("A10") == "ON", 8)
R.check("TC-41", "Повідомлення схеми v2 (прошивка 2.0: мВ, occ 0/1)", "Battery=3.456 В, Spot_A10=ON, FW=2.0.0",
        f"{num('Spot_A10_Battery')} В, {spot_state('A10')}, FW={item('Spot_A10_FW')}", bool(v) and item("Spot_A10_FW") == "2.0.0",
        "сумісність v1/v2", s)
sim("/test/spot/A10", {"occupied": False})       # повертаємо v1 від симулятора
time.sleep(2)

before = num("Sessions_Today")
bus.pub(f"{BASE}/gate/exit", {"plate": "GHOST01AA", "spot": "B03", "kind": "regular", "entry_ts": "2026-12-20T10:00:00",
                              "sim_ts": "2026-12-20T09:00:00"})
v, s = wait(lambda: num("Sessions_Today") > before, 8)
R.check("TC-42", "Виїзд з часом раніше за в'їзд (збій годинника)", "тривалість 0 хв, 0 грн, без помилки",
        item("Last_Session"), bool(v) and num("Last_Fee") == 0, "edge case", s)

# ---------------------------------------------------------------- UC-5: датчик без зв'язку (межа 3 x heartbeat)
# поріг береться з інтервалу heartbeat пристрою: 1.0 - 30 с (поріг 90 с), 2.0 - 45 с (поріг 135 с)
hb = sim_get("/api/devices")["A09"]["hb"]
limit = 3 * hb
# відлік - від останнього повідомлення датчика: даємо йому свіжий heartbeat і одразу вимикаємо
sim("/test/spot/A09", {"occupied": False})
sim("/fault/A09/offline")
t_off = time.time()
time.sleep(limit - 15)
R.check("TC-43", f"Датчик A09 (heartbeat {hb} с) мовчить {limit - 15} с - менше порогу {limit} с", "ще на зв'язку (ON)",
        f"Spot_A09_Online={item('Spot_A09_Online')}", item("Spot_A09_Online") == "ON", "межа heartbeat", time.time() - t_off)
v, s = wait(lambda: item("Spot_A09_Online") == "OFF", 30)
R.check("TC-44", f"Датчик A09 мовчить довше порогу {limit} с", f"OFF не пізніше ніж за {limit + 10} с, 'A09' у Dev_Offline_List",
        f"Online={item('Spot_A09_Online')}, offline: {item('Dev_Offline_List')}, через {time.time() - t_off:.0f} с",
        bool(v) and "A09" in item("Dev_Offline_List") and time.time() - t_off <= limit + 10, "use case UC-5", time.time() - t_off)
v, s = wait(lambda: free("A") == 15, 8)
R.check("TC-45", "Місце з датчиком без зв'язку не рахується вільним", "Free_A=15 (A09 не враховано)",
        f"Free_A={free('A'):.0f}", bool(v), "use case UC-5", s)
sim("/fault/A09/ok")
v, s = wait(lambda: item("Spot_A09_Online") == "ON", 10)
R.check("TC-46", "Датчик A09 знову на зв'язку", "ON, алерт 'ВІДНОВЛЕНО'", f"Online={item('Spot_A09_Online')}, {item('Alert_Last')[:60]}",
        bool(v), "use case UC-5", s)

# ---------------------------------------------------------------- прибирання
sim("/fault/reset")
sim("/sim/resume")
bus.close()
ok = R.save("Тести керують пристроями через тестовий API симулятора (пристрій -> MQTT -> openHAB) і перевіряють стан "
            "items через REST openHAB. Рух машин на час тестів зупинено.")
raise SystemExit(0 if ok else 1)
