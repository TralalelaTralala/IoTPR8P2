# Модель даних

## Що збирається і як часто

| Дані | Джерело | Частота | Формат | Зберігання |
|---|---|---|---|---|
| Стан місця (зайняте / вільне) | датчик місця | при зміні + heartbeat кожні 30 с | JSON, retained | item `Spot_<id>`, історія зон у RRD4j |
| Напруга батареї, RSSI | датчик місця | з кожним повідомленням | JSON | `Spot_<id>_Battery`, `Spot_<id>_RSSI` |
| Запит на в'їзд | ANPR-камера в'їзду | при під'їзді авто | JSON | пам'ять правила (сесія) |
| Рішення шлагбаума | openHAB | у відповідь на запит, < 1 с | JSON | лічильники `Entries_Today`, `Denied_Today` |
| Подія виїзду | ANPR-камера виїзду | при виїзді | JSON | `Last_Session`, виручка, статистика доби |
| Бронювання | застосунок водія / диспетчер | за запитом | текст `місце\|номер` -> JSON | `Spot_<id>_Res`, `Reserve_Active` |
| Текст табло | openHAB | при зміні, перевірка кожні 5 с | текст, retained | `Entry_Display` |
| Час майданчика | годинник (у прототипі - прискорений) | кожні 5 с | ISO 8601 | `Sim_Time` |
| Зведення (вільні по зонах, заповненість, виручка) | openHAB | кожні 5 с | число | RRD4j, щохвилини + при зміні |

## MQTT-топіки

Корінь `parking/<lot>/`, у прототипі `parking/lot1/`.

| Топік | Напрям | QoS | Retained | Payload |
|---|---|---|---|---|
| `spot/<id>/state` | датчик -> | 1 | так | `{"spot":"A05","zone":"A","occupied":true,"battery":3.47,"rssi":-86,"sim_ts":"2026-12-15T09:12:00"}` |
| `spot/<id>/reserved` | openHAB -> | 1 | так | `{"reserved":true,"plate":"AA7777PP","until":"2026-12-15T09:42:00"}` |
| `gate/entry/request` | камера в'їзду -> | 1 | ні | `{"plate":"KA0797CA","kind":"ev","sim_ts":"..."}`; `kind`: `regular`, `ev`, `disabled` |
| `gate/entry/cmd` | openHAB -> | 1 | ні | `{"plate":"KA0797CA","action":"open","reason":"підходить вільних 3"}` або `"action":"deny"` |
| `gate/exit` | камера виїзду -> | 1 | ні | `{"plate":"KA0797CA","spot":"E02","kind":"ev","entry_ts":"...","sim_ts":"..."}` |
| `display` | openHAB -> табло | 1 | так | `ВІЛЬНО 6 \| A:2 B:2 E:1 D:1` |
| `clock` | годинник -> | 0 | так | `2026-12-15T09:12:00` |
| `stats/turned_away` | емулятор -> | 0 | так | кількість відмов |
| `sim/status`, `openhab/status` | LWT | 1 | так | `online` / `offline` |

## Сутності

```mermaid
erDiagram
    LOT ||--|{ ZONE : має
    ZONE ||--|{ SPOT : має
    SPOT ||--o| RESERVATION : "може мати"
    SPOT ||--o{ SESSION : "приймає"
    VEHICLE ||--o{ SESSION : "здійснює"
    VEHICLE ||--o{ RESERVATION : "робить"
    SESSION ||--|| PAYMENT : "закінчується"
    LOT { string id "lot1" }
    ZONE { string code "A, B, E, D" string name int capacity }
    SPOT { string id "A01..D02" bool occupied float battery int rssi bool online }
    VEHICLE { string plate "AA1234BC" string kind "regular, ev, disabled" }
    RESERVATION { string spot string plate datetime until string status "active, fulfilled, no-show" }
    SESSION { string plate string spot datetime entry_ts datetime exit_ts int minutes bool reserved }
    PAYMENT { int parking int charging int reservation int total float kwh }
```

| Зона | Призначення | Місць | Хто може стати |
|---|---|---|---|
| A | загальна | 16 | усі |
| B | загальна під накриттям | 8 | усі |
| E | з зарядкою для електромобілів | 4 | електромобілі |
| D | для людей з інвалідністю | 2 | авто з дозволом |

## Items openHAB

| Група | Items | Опис |
|---|---|---|
| Місця (генеруються `scripts/gen_config.py`) | `Spot_<id>`, `_Battery`, `_RSSI`, `_Online`, `_Res` | 30 x 5 = 150 items |
| Зведення | `Free_Total`, `Free_A/B/E/D`, `Occupancy_Pct`, `Cars_On_Site`, `Entry_Display` | кожні 5 с |
| Гроші й сесії | `Sessions_Today`, `Revenue_Today`, `Revenue_Prev`, `Avg_Duration`, `Entries_Today`, `Denied_Today`, `Last_Session`, `Last_Fee` | за подіями |
| Бронювання | `Reserve_Request`, `Reserve_Spot`, `Reserve_Plate`, `Reserve_Go`, `Reserve_Active`, `Reservations_Today`, `NoShow_Today` | |
| Тривоги | `Alert_Full`, `Alert_Sensor`, `Alert_Battery`, `Alert_Overstay`, `Alert_Details`, `Event_Log` | кожні 5 с |

Обсяг: 30 датчиків x (подія + heartbeat раз на 30 с) - близько 1 повідомлення на секунду на майданчик; історія RRD4j - фіксованого розміру (кілька МБ), номери авто не зберігаються в історії.
