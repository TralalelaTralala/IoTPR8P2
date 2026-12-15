# Архітектура системи «Паркуйся»

![Архітектурна діаграма](architecture.png)

## Рівні системи

```mermaid
flowchart LR
    subgraph DEV["Пристрої на майданчику"]
        S["30 датчиків місць<br/>магнітометр, батарея<br/>LoRaWAN / NB-IoT"]
        GIN["Шлагбаум в'їзду<br/>ANPR-камера + контролер"]
        GOUT["Шлагбаум виїзду<br/>ANPR-камера"]
        DSP["LED-табло на в'їзді"]
    end
    subgraph GW["Gateway"]
        LGW["LoRaWAN-шлюз<br/>(у прототипі - емулятор)"]
        MQ["MQTT-брокер<br/>Mosquitto"]
    end
    subgraph BE["Backend: openHAB 4.2"]
        MB["MQTT binding<br/>trigger-канали з шаблонами топіків"]
        R["Правила JS<br/>в'їзд · виїзд і тариф · бронювання ·<br/>вільні місця · тривоги · статистика доби"]
        IT["Items: 150 для місць +<br/>зони, сесії, гроші, тривоги"]
        PE[("RRD4j<br/>історія")]
    end
    subgraph UI["Інтерфейси"]
        OP["Диспетчерська<br/>Basic UI sitemap"]
        MAP["Карта майданчика"]
        APP["Застосунок водія (PWA)<br/>вільні місця, бронювання"]
    end
    S -- радіо --> LGW --> MQ
    GIN <-- "запит / рішення" --> MQ
    GOUT -- "подія виїзду" --> MQ
    MQ -- "текст табло" --> DSP
    MQ <--> MB <--> IT
    IT <--> R
    IT --> PE
    IT --> OP
    MAP --- OP
    APP -- "REST: бронювання" --> IT
```

| Рівень | Компонент | Прототип | Продукт |
|---|---|---|---|
| Пристрої | датчик місця | емулятор у `parking_sim.py` | магнітометричний датчик, LoRaWAN (наприклад, клас Nwave / Bosch PLS) |
| | шлагбауми з ANPR | емулятор: запит на в'їзд, подія виїзду | IP-камера з розпізнаванням номерів + реле шлагбаума |
| | табло | показ у карті і на `Entry_Display` | LED-табло з MQTT-контролером |
| Gateway | LoRaWAN-шлюз, MQTT | Mosquitto у Docker | LoRaWAN-шлюз + network server, Mosquitto з TLS |
| Backend | openHAB | Docker, правила JS, RRD4j | міні-ПК на майданчику, резервні копії в хмару |
| Інтерфейси | диспетчерська, карта, застосунок | Basic UI + сторінки `/map`, `/driver` | Basic UI / Main UI, PWA водія |

## Потоки

```mermaid
sequenceDiagram
    participant C as Камера в'їзду
    participant M as MQTT
    participant O as openHAB
    participant S as Датчик місця
    participant D as Табло
    C->>M: gate/entry/request {plate, kind}
    M->>O: trigger entryRequest
    O->>O: є бронь? є місце для цього типу авто?
    O->>M: gate/entry/cmd {action: open / deny, reason}
    M->>C: шлагбаум відкрито
    S->>M: spot/A05/state {occupied: true}
    M->>O: trigger spotEvents
    O->>M: display "ВІЛЬНО 6 | A:2 B:2 E:1 D:1"
    M->>D: нове значення
    Note over O: на виїзді gate/exit -> тривалість, тариф, статистика
```
