"""Стрес-тест: N віртуальних пристроїв шлють телеметрію з частотою R повідомлень/с кожен протягом D секунд.

docker compose --profile tools run --rm tools python tests/stress.py --devices 50 --rate 5 --duration 45

Пристрій n публікує parking/stress/<n>/telemetry {"id","seq","value","t"}; правило openHAB перевіряє повідомлення,
оновлює item Stress_Dev_<n> і відповідає в parking/stress/ack. За відповідями рахуються втрати і затримка
"пристрій -> брокер -> openHAB (правило) -> брокер -> тест". Паралельно міряється час відповіді REST openHAB
(те, що бачить диспетчер в інтерфейсі) і стан основних 33 пристроїв.
"""
import argparse
import json
import math
import random
import statistics
import threading
import time
import urllib.request

import paho.mqtt.client as mqtt

from common import BROKER, OH, RESULTS, item, num

ap = argparse.ArgumentParser()
ap.add_argument("--devices", type=int, default=20)
ap.add_argument("--rate", type=float, default=1.0, help="повідомлень/с на один пристрій")
ap.add_argument("--duration", type=float, default=45)
ap.add_argument("--tag", default="")
args = ap.parse_args()

acks = {}
lock = threading.Lock()


def on_ack(c, u, m):
    t = time.time()
    try:
        d = json.loads(m.payload)
    except ValueError:
        return
    with lock:
        acks[(d["id"], d["seq"])] = t


rx = mqtt.Client(client_id=f"stress-rx-{time.time():.0f}", clean_session=True)
rx.on_message = on_ack
rx.connect(BROKER, 1883, 30)
rx.subscribe("parking/stress/ack", 0)
rx.loop_start()

sent = {}
stop = threading.Event()


def device(n):
    """Окремий MQTT-клієнт на кожен пристрій, як у реальній мережі."""
    c = mqtt.Client(client_id=f"stress-dev-{n:02d}-{time.time():.0f}", clean_session=True)
    c.connect(BROKER, 1883, 30)
    c.loop_start()
    period = 1.0 / args.rate
    nxt = time.time() + random.uniform(0, period)
    seq = 0
    value = random.uniform(10, 30)
    while not stop.is_set():
        now = time.time()
        if now < nxt:
            time.sleep(min(nxt - now, 0.05))
            continue
        seq += 1
        value += random.uniform(-0.2, 0.2)
        t = time.time()
        with lock:
            sent[(n, seq)] = t
        c.publish(f"parking/stress/{n}/telemetry", json.dumps({"id": n, "seq": seq, "value": round(value, 2), "t": t}), qos=0)
        nxt += period
    c.loop_stop()
    c.disconnect()


rest_lat = []


def rest_probe():
    while not stop.is_set():
        t = time.time()
        try:
            urllib.request.urlopen(f"{OH}/rest/items/Free_Total/state", timeout=10).read()
            rest_lat.append((time.time() - t) * 1000)
        except Exception:  # noqa: BLE001
            rest_lat.append(10000)
        time.sleep(1)


online_min = [33]


def health_probe():
    while not stop.is_set():
        try:
            online_min[0] = min(online_min[0], int(num("Dev_Online")))
        except ValueError:
            pass
        time.sleep(5)


rx0 = num("Stress_Received")
threads = [threading.Thread(target=device, args=(n,), daemon=True) for n in range(1, args.devices + 1)]
threads += [threading.Thread(target=rest_probe, daemon=True), threading.Thread(target=health_probe, daemon=True)]
t_start = time.time()
for th in threads:
    th.start()
time.sleep(args.duration)
stop.set()
t_end = time.time()
time.sleep(10)                       # чекаємо хвіст відповідей
rx.loop_stop()

with lock:
    n_sent = len(sent)
    lats = sorted((acks[k] - sent[k]) * 1000 for k in sent if k in acks)
n_ack = len(lats)


def pct(p):
    return lats[min(len(lats) - 1, int(math.ceil(p / 100 * len(lats))) - 1)] if lats else float("nan")


result = {
    "devices": args.devices, "rate_per_device": args.rate, "duration_s": round(t_end - t_start, 1),
    "offered_msg_s": round(args.devices * args.rate, 1),
    "sent": n_sent, "acked": n_ack, "loss_pct": round(100 * (n_sent - n_ack) / n_sent, 2) if n_sent else None,
    "throughput_msg_s": round(n_ack / (t_end - t_start), 1),
    "lat_p50_ms": round(pct(50), 1), "lat_p95_ms": round(pct(95), 1), "lat_p99_ms": round(pct(99), 1),
    "lat_max_ms": round(lats[-1], 1) if lats else None, "lat_mean_ms": round(statistics.mean(lats), 1) if lats else None,
    "rest_p50_ms": round(statistics.median(rest_lat), 1) if rest_lat else None,
    "rest_max_ms": round(max(rest_lat), 1) if rest_lat else None,
    "openhab_counted": int(num("Stress_Received") - rx0),
    "main_devices_online_min": online_min[0],
    "rule_ms_main_sensors": num("KPI_Rule_ms"),
}
print(json.dumps(result, ensure_ascii=False))
RESULTS.mkdir(exist_ok=True)
tag = args.tag or f"{args.devices}x{args.rate:g}"
(RESULTS / f"stress_{tag}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
