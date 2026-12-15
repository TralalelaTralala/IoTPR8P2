"""Збирає репозиторій OTA: образи прошивок 1.0.0 і 2.0.0 для кожного типу пристрою, конфігурації і маніфести з SHA-256.

python scripts/build_ota.py      ->  ota/v1.0/, ota/v2.0/ (manifest.json, config.json, *.bin)

"Прошивка" - псевдовипадковий образ фіксованого розміру (відтворюваний з seed), щоб пристрій міг
завантажити його і перевірити контрольну суму так само, як справжній образ.
"""
import hashlib
import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "ota"

CONFIG = {
    "1.0.0": {
        "version": "1.0.0",
        "released": "2026-10-01",
        "payload_schema": 1,
        "heartbeat_s": 30,
        "detection": {"threshold_uT": 40, "debounce_s": 2},
        "radio": {"tx_power_dbm": 14, "adaptive_data_rate": False},
        "report": ["occupied", "battery (V)", "rssi"],
    },
    "2.0.0": {
        "version": "2.0.0",
        "released": "2026-12-15",
        "payload_schema": 2,
        "heartbeat_s": 45,
        "detection": {"threshold_uT": 35, "debounce_s": 5},
        "radio": {"tx_power_dbm": 14, "adaptive_data_rate": True},
        "report": ["occ (0/1)", "bat_mv (mV)", "rssi", "temp_c", "seq"],
        "changes": [
            "компактніший JSON схеми v2: occ 0/1, напруга в мілівольтах (ціле число)",
            "температура корпусу temp_c - для діагностики (перегрів, замерзання)",
            "лічильник seq - сервер бачить втрачені повідомлення",
            "heartbeat 30 -> 45 с і adaptive data rate - на ~30 % менше радіоефіру, довше живе батарея",
            "debounce 2 -> 5 с - менше хибних перемикань (брязкоту) від машин, що проїжджають повз",
        ],
    },
}
PACKAGES = {"spot": ("parking-sensor", 96 * 1024), "gate": ("gate-controller", 192 * 1024), "display": ("display-controller", 128 * 1024)}

for version, cfg in CONFIG.items():
    folder = ROOT / f"v{version[:3]}"
    folder.mkdir(parents=True, exist_ok=True)
    pkgs = {}
    for kind, (name, size) in PACKAGES.items():
        rnd = random.Random(f"{name}-{version}")
        blob = bytes(rnd.getrandbits(8) for _ in range(size))
        fname = f"{name}-{version}.bin"
        (folder / fname).write_bytes(blob)
        pkgs[kind] = {"file": f"v{version[:3]}/{fname}", "size": size, "sha256": hashlib.sha256(blob).hexdigest()}
    (folder / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest = {"version": version, "packages": pkgs, "config": {"payload_schema": cfg["payload_schema"], "heartbeat_s": cfg["heartbeat_s"]},
                "min_server": "openHAB rules з підтримкою схеми v1 і v2 (parking-lib.normalizeSpot)"}
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(version, {k: v["sha256"][:12] for k, v in pkgs.items()})
