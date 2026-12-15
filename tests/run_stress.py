"""Серія стрес-тестів з виміром CPU і пам'яті openHAB (docker stats). Запуск на хості, з папки проєкту:

python tests/run_stress.py

Кожен рівень навантаження запускає tests/stress.py у контейнері tools, а цей скрипт тим часом раз на 2 с
знімає docker stats контейнера iotpr8p2-openhab. Підсумок - results/stress_test.md.
"""
import json
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
LEVELS = [(20, 1), (20, 5), (35, 5), (50, 5), (50, 10), (50, 20)]   # (пристроїв, повідомлень/с на пристрій)
DURATION = 45
CONTAINER = "iotpr8p2-openhab"


def mem_mib(s):
    v, unit = re.match(r"([\d.]+)\s*([KMG]i?B)", s).groups()
    return float(v) * {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024, "KB": 1 / 1000, "MB": 1, "GB": 1000}[unit]


def sample(stop, out):
    while not stop.is_set():
        r = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemUsage}}", CONTAINER],
                           capture_output=True, text=True)
        try:
            cpu, mem = r.stdout.strip().split("|")
            out.append((float(cpu.rstrip("%")), mem_mib(mem.split("/")[0].strip())))
        except (ValueError, AttributeError):
            pass
        time.sleep(2)


def run_level(devices, rate):
    tag = f"{devices}x{rate:g}"
    stats, stop = [], threading.Event()
    th = threading.Thread(target=sample, args=(stop, stats), daemon=True)
    th.start()
    cmd = ["docker", "compose", "--profile", "tools", "run", "--rm", "tools", "python", "tests/stress.py",
           "--devices", str(devices), "--rate", str(rate), "--duration", str(DURATION), "--tag", tag]
    print(">", " ".join(cmd[-8:]), flush=True)
    subprocess.run(cmd, cwd=ROOT, check=False, capture_output=True, text=True, encoding="utf-8")
    stop.set()
    th.join()
    res = json.loads((RESULTS / f"stress_{tag}.json").read_text(encoding="utf-8"))
    if stats:
        res["cpu_avg_pct"] = round(sum(c for c, _ in stats) / len(stats), 1)
        res["cpu_max_pct"] = round(max(c for c, _ in stats), 1)
        res["mem_max_mib"] = round(max(m for _, m in stats))
    (RESULTS / f"stress_{tag}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False), flush=True)
    time.sleep(20)                                    # пауза, щоб openHAB "видихнув" між рівнями
    return res


def baseline():
    stats, stop = [], threading.Event()
    th = threading.Thread(target=sample, args=(stop, stats), daemon=True)
    th.start()
    time.sleep(30)
    stop.set()
    th.join()
    return round(sum(c for c, _ in stats) / len(stats), 1), round(max(m for _, m in stats))


if __name__ == "__main__":
    import sys
    # python tests/run_stress.py 50x40 50x60  - додаткові рівні (пошук межі), звіт у results/stress_limit.md
    extra = [tuple(float(x) for x in a.split("x")) for a in sys.argv[1:]]
    if extra:
        LEVELS = [(int(d), r) for d, r in extra]
    out_name = "stress_limit" if extra else "stress_test"
    started = datetime.now()
    cpu0, mem0 = baseline()
    rows = [run_level(d, r) for d, r in LEVELS]
    lines = [
        "# Стрес-тест openHAB" + (" - пошук межі продуктивності" if extra else ""),
        "",
        f"Запуск: {started:%Y-%m-%d %H:%M}. Кожен рівень - {DURATION} с; кожен віртуальний пристрій - окреме MQTT-підключення, QoS 0. "
        f"Без навантаження openHAB займав у середньому {cpu0} % CPU і {mem0} МіБ пам'яті (основна система - 33 пристрої - працює весь час).",
        "",
        "Затримка - повний шлях «пристрій -> Mosquitto -> openHAB (правило JS: розбір JSON, перевірка, оновлення item) -> Mosquitto -> тест». "
        "REST - час відповіді `GET /rest/items/Free_Total/state` раз на секунду (так інтерфейс диспетчера отримує дані).",
        "",
        "| Пристроїв | Пов./с на пристрій | Подано, пов./с | Оброблено, пов./с | Втрати | Затримка p50 / p95 / p99 / max, мс | REST p50 / max, мс | CPU сер. / макс., % | Пам'ять макс., МіБ | Основні пристрої на зв'язку (мін.) |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(f"| {r['devices']} | {r['rate_per_device']:g} | {r['offered_msg_s']:g} | {r['throughput_msg_s']:g} | {r['loss_pct']} % | "
                     f"{r['lat_p50_ms']} / {r['lat_p95_ms']} / {r['lat_p99_ms']} / {r['lat_max_ms']} | {r['rest_p50_ms']} / {r['rest_max_ms']} | "
                     f"{r.get('cpu_avg_pct', '-')} / {r.get('cpu_max_pct', '-')} | {r.get('mem_max_mib', '-')} | {r['main_devices_online_min']} з 33 |")
    (RESULTS / f"{out_name}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (RESULTS / f"{out_name}_summary.json").write_text(json.dumps({"baseline": {"cpu": cpu0, "mem": mem0}, "levels": rows}, ensure_ascii=False, indent=1),
                                                 encoding="utf-8")
    print(f"-> results/{out_name}.md")
