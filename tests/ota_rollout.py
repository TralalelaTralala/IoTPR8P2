"""Поетапне OTA-розгортання (rollout) прошивки з перевірками здоров'я між хвилями.

docker compose --profile tools run --rm tools python tests/ota_rollout.py --version 2.0.0
docker compose --profile tools run --rm tools python tests/ota_rollout.py --version 1.0.0 --devices E01 --tag rollback

Хвилі (для повного розгортання):
  1. canary  - 3 датчики (по одному з зон A, B, E), допустимо 0 % збоїв
  2. wave-2  - половина решти датчиків, допустимо <= 20 % збоїв
  3. wave-3  - решта датчиків + шлагбауми і табло, допустимо <= 20 % збоїв
Усередині хвилі оновлюється не більше 5 пристроїв одночасно (щоб у зоні не "зникало" багато місць).
Після хвилі - 30 с спостереження: пристрій на зв'язку, звітує нову версію, немає нових аномалій "некоректні дані".
Якщо поріг збоїв перевищено - розгортання зупиняється (решта пристроїв лишається на старій версії).
"""
import argparse
import json
import time
from datetime import datetime
from pathlib import Path

from common import BASE, RESULTS, SIM, Bus, item, num, sim_get

ap = argparse.ArgumentParser()
ap.add_argument("--version", required=True)
ap.add_argument("--devices", help="кома-розділений список (без хвиль)")
ap.add_argument("--tag", default="")
ap.add_argument("--parallel", type=int, default=5)
args = ap.parse_args()

OTA = Path(__file__).resolve().parents[1] / "ota"
manifest = json.loads((OTA / f"v{args.version[:3]}" / "manifest.json").read_text(encoding="utf-8"))
campaign = f"fw-{args.version}-{datetime.now():%Y%m%d-%H%M}" + (f"-{args.tag}" if args.tag else "")
devices = sim_get("/api/devices")
fw_item = lambda d: f"Spot_{d}_FW" if devices[d]["type"] == "spot" else f"Dev_{d}_FW"  # noqa: E731
on_item = lambda d: f"Spot_{d}_Online" if devices[d]["type"] == "spot" else f"Dev_{d}_Online"  # noqa: E731
bus = Bus(topics=[f"{BASE}/device/+/ota/status"])
log_lines = []


def log(s):
    line = f"{datetime.now():%H:%M:%S} {s}"
    print(line, flush=True)
    log_lines.append(line)


def plan():
    if args.devices:
        return [("manual", args.devices.split(","), 0.0)]
    spots = [d for d, v in devices.items() if v["type"] == "spot"]
    gw = [d for d, v in devices.items() if v["type"] != "spot"]
    canary = ["A01", "B01", "E01"]
    rest = [d for d in spots if d not in canary]
    half = len(rest) // 2
    # друга хвиля - кожен другий датчик, щоб у кожній зоні частина місць лишалась на старій, перевіреній версії
    w2 = rest[::2][:half]
    w3 = [d for d in rest if d not in w2] + gw
    return [("canary", canary, 0.0), ("wave-2", w2, 0.2), ("wave-3", w3, 0.2)]


def update(dev):
    pkg = manifest["packages"][devices[dev]["type"]]
    cmd = {"version": args.version, "url": f"http://parking-sim:8098/ota/{pkg['file']}", "sha256": pkg["sha256"],
           "config": manifest["config"], "campaign": campaign}
    t0 = time.time()
    bus.pub(f"{BASE}/device/{dev}/ota/cmd", cmd)
    return t0


def final_state(dev, since, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for t, p in reversed(bus.find(f"{BASE}/device/{dev}/ota/status", since)):
            st = json.loads(p)
            if st["state"] in ("done", "failed", "rolled_back", "skipped"):
                return st, t - since
        time.sleep(0.5)
    return {"state": "timeout", "reason": f"немає відповіді {timeout} с"}, timeout


report = []
stopped = None
log(f"Кампанія {campaign}: {sum(len(w[1]) for w in plan())} пристроїв, цільова версія {args.version}")
for name, wave, max_fail in plan():
    log(f"--- {name}: {len(wave)} пристроїв, допустимо збоїв {max_fail:.0%}: {', '.join(wave)}")
    inv0 = num("Anomaly_Invalid")
    results = {}
    for i in range(0, len(wave), args.parallel):
        batch = wave[i:i + args.parallel]
        starts = {d: update(d) for d in batch}
        for d in batch:
            st, dur = final_state(d, starts[d])
            results[d] = (st, dur)
            log(f"{d}: {st['state']} за {dur:.0f} с" + (f" ({st.get('reason')})" if st.get("reason") else ""))
    time.sleep(30)                                         # спостереження після хвилі
    health = {}
    for d in wave:
        fw, on = item(fw_item(d)), item(on_item(d))
        health[d] = (fw, on)
    ok = [d for d in wave if results[d][0]["state"] in ("done", "skipped") and health[d] == (args.version, "ON")]
    failed = [d for d in wave if d not in ok]
    new_invalid = num("Anomaly_Invalid") - inv0
    rate = len(failed) / len(wave)
    passed = rate <= max_fail and new_invalid == 0
    durs = [results[d][1] for d in ok]
    report.append({"wave": name, "devices": wave, "ok": ok, "failed": {d: results[d][0].get("state") + (": " + results[d][0].get("reason", "") if results[d][0].get("reason") else "") for d in failed},
                   "fail_rate": round(rate * 100, 1), "max_fail": max_fail * 100, "new_invalid": new_invalid,
                   "avg_s": round(sum(durs) / len(durs), 1) if durs else None, "passed": passed})
    log(f"перевірка {name}: оновлено {len(ok)}/{len(wave)}, збоїв {rate:.0%} (поріг {max_fail:.0%}), нових аномалій даних {new_invalid:.0f}"
        f" -> {'продовжуємо' if passed else 'ЗУПИНКА розгортання'}")
    if not passed:
        stopped = name
        break

summary = item("OTA_Summary")
log(f"Підсумок: {summary}; пристроїв на 2.x: {item('KPI_FW_v2_Pct')} %")
bus.close()

tag = args.tag or f"v{args.version}"
lines = [f"# OTA-розгортання {args.version} ({campaign})", "",
         f"Результат: {'розгортання зупинено на хвилі ' + stopped if stopped else 'усі хвилі пройшли перевірку'}. Версії після кампанії: **{summary}**.", "",
         "| Хвиля | Пристроїв | Оновлено | Збої | Частка збоїв / поріг | Нових аномалій даних | Сер. час оновлення, с | Рішення |",
         "|---|---|---|---|---|---|---|---|"]
for r in report:
    fails = "; ".join(f"{d} - {s}" for d, s in r["failed"].items()) or "-"
    lines.append(f"| {r['wave']} | {len(r['devices'])} | {len(r['ok'])} | {fails} | {r['fail_rate']} % / {r['max_fail']:.0f} % | "
                 f"{r['new_invalid']:.0f} | {r['avg_s']} | {'продовжити' if r['passed'] else 'зупинити'} |")
lines += ["", "## Журнал", "", "```", *log_lines, "```"]
RESULTS.mkdir(exist_ok=True)
(RESULTS / f"ota_{tag}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
(RESULTS / f"ota_{tag}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"-> results/ota_{tag}.md")
