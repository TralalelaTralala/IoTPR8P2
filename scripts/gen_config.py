"""Генерує openHAB-конфігурацію для 30 місць, 3 пристроїв шлюзу і 50 пристроїв стрес-тесту (items і things),
щоб вона збігалася з симулятором.

python scripts/gen_config.py
"""
from pathlib import Path

ZONES = {"A": ("Загальна", 16), "B": ("Загальна (накриття)", 8), "E": ("Електромобілі", 4), "D": ("Для людей з інвалідністю", 2)}
GATEWAY = {"GATE_IN": "В'їзний шлагбаум", "GATE_OUT": "Виїзний шлагбаум", "DISPLAY": "Табло на в'їзді"}
STRESS_DEVICES = 50
ROOT = Path(__file__).resolve().parents[1] / "openhab" / "conf"

items = ["// Згенеровано scripts/gen_config.py - стан кожного місця (датчик на місці, MQTT parking/lot1/spot/<id>/state)", ""]
for z, (name, n) in ZONES.items():
    items.append(f'Group gSpots{z} "Зона {z}: {name}" <parking> (gSpots)')
items.append("")
for z, (name, n) in ZONES.items():
    for i in range(1, n + 1):
        s = f"{z}{i:02d}"
        items += [
            f'Switch   Spot_{s}          "{s} [MAP(spot.map):%s]"           <parking> (gSpots{z}, gSpotState)',
            f'Number   Spot_{s}_Battery  "{s}: батарея [%.2f V]"           <battery> (gSpotBattery)',
            f'Number   Spot_{s}_RSSI     "{s}: RSSI [%d dBm]"             <network> (gSpotRSSI)',
            f'Switch   Spot_{s}_Online   "{s}: на зв\'язку [MAP(online.map):%s]" <network> (gSpotOnline, gDevOnline)',
            f'String   Spot_{s}_Res      "{s}: бронь [%s]"                 <lock>    (gSpotRes)',
            f'DateTime Spot_{s}_LastSeen "{s}: остання активність [%1$tH:%1$tM:%1$tS]" <time> (gDevLastSeen)',
            f'String   Spot_{s}_FW       "{s}: прошивка [%s]"              <settings> (gDevFW)',
        ]
items.append("")
items.append("// пристрої шлюзу: шлагбауми і табло (heartbeat parking/lot1/device/<id>/status)")
for d, name in GATEWAY.items():
    items += [
        f'Switch   Dev_{d}_Online   "{name}: на зв\'язку [MAP(online.map):%s]" <network> (gDevOnline, gGatewayOnline)',
        f'DateTime Dev_{d}_LastSeen "{name}: остання активність [%1$tH:%1$tM:%1$tS]" <time> (gDevLastSeen, gGatewayLastSeen)',
        f'String   Dev_{d}_FW       "{name}: прошивка [%s]"            <settings> (gDevFW, gGatewayFW)',
        f'Number   Dev_{d}_Uptime   "{name}: uptime [%d с]"            <time>',
    ]
(ROOT / "items" / "parking_spots.items").write_text("\n".join(items) + "\n", encoding="utf-8")

stress = ["// Згенеровано scripts/gen_config.py - віртуальні пристрої стрес-тесту (MQTT parking/stress/<n>/telemetry)", ""]
for i in range(1, STRESS_DEVICES + 1):
    stress.append(f'Number Stress_Dev_{i:02d} "Стрес-пристрій {i:02d} [%.1f]" (gStress)')
(ROOT / "items" / "stress.items").write_text("\n".join(stress) + "\n", encoding="utf-8")

things = '''// MQTT: брокер Mosquitto і "віртуальні пристрої" парковки.
// Датчики місць, шлагбауми, табло, OTA і стрес-пристрої читаються trigger-каналами з шаблонами топіків;
// розбір JSON і логіка - у правилах automation/js/parking.js і monitoring.js.
Bridge mqtt:broker:mosquitto "Mosquitto" [ host="mosquitto", port=1883, clientID="openhab-parking", secure=false, lwtTopic="parking/lot1/openhab/status", lwtMessage="offline", lwtRetain=true, birthTopic="parking/lot1/openhab/status", birthMessage="online", birthRetain=true ] {
    Thing topic parking "Парковка lot1" {
        Channels:
            Type string  : spotEvents   "Датчики місць"       [ stateTopic="parking/lot1/spot/+/state", trigger=true ]
            Type string  : deviceStatus "Heartbeat пристроїв" [ stateTopic="parking/lot1/device/+/status", trigger=true ]
            Type string  : otaStatus    "Статус OTA"          [ stateTopic="parking/lot1/device/+/ota/status", trigger=true ]
            Type string  : entryRequest "Запит на в'їзд"      [ stateTopic="parking/lot1/gate/entry/request", trigger=true ]
            Type string  : exitEvent    "Виїзд"               [ stateTopic="parking/lot1/gate/exit", trigger=true ]
            Type string  : clock        "Час парковки"        [ stateTopic="parking/lot1/clock" ]
            Type number  : turnedAway   "Не знайшли місця"    [ stateTopic="parking/lot1/stats/turned_away" ]
            Type string  : simStatus    "Стан симулятора"     [ stateTopic="parking/lot1/sim/status" ]
            Type string  : display      "Табло на в'їзді"     [ stateTopic="parking/lot1/display", commandTopic="parking/lot1/display", retained=true ]
            Type string  : stressEvents "Стрес-тест"          [ stateTopic="parking/stress/+/telemetry", trigger=true ]
    }
}
'''
(ROOT / "things" / "mqtt.things").write_text(things, encoding="utf-8")
n_spots = sum(n for _, n in ZONES.values())
print(f"items: {n_spots * 7} spot items, {len(GATEWAY) * 4} gateway items, {STRESS_DEVICES} stress items; things: mqtt.things")
