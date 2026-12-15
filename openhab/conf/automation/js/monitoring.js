// Моніторинг пристроїв, аномалії, алерти, KPI, OTA і стрес-тест (openHAB JS Scripting).
//
//  heartbeat         -> Spot_*/Dev_* _Online, _LastSeen, _FW; поріг "без зв'язку" = 3 x інтервал heartbeat пристрою
//  аномалії          -> некоректний JSON / нереалістичні значення (карантин), різкі стрибки, брязкіт датчика,
//                       відсутність даних довше норми, відсутність даних від усіх пристроїв
//  алерти            -> HTTP POST в alert-gateway (email / Telegram / Pushover), без повторів, з повідомленням про відновлення
//  KPI               -> uptime, повідомлення/хв, події, середні значення, тренди, частка прошивки 2.x
//  OTA               -> статуси оновлення пристроїв, журнал кампанії
//  стрес-тест        -> обробка parking/stress/<n>/telemetry і відповідь parking/stress/ack для виміру затримки

const lib = require('parking-lib');
const { SPOTS, GATEWAY_DEVICES, DEVICES, LIMITS } = lib;

const THING = 'mqtt:topic:mosquitto:parking';
const BRIDGE = 'mqtt:broker:mosquitto';
const ALERT_URL = 'http://alert-gateway:8095/alert';
const HB_FACTOR = 3;              // без зв'язку, якщо немає повідомлень довше 3 інтервалів heartbeat
const STARTUP_GRACE_MS = 120000;  // після старту openHAB даємо пристроям 2 хв вийти на зв'язок
const NO_DATA_ALL_MS = 60000;     // жодного повідомлення від жодного пристрою 60 с - критична подія
const JUMP_BATTERY_V = 0.3;       // різкий стрибок напруги між двома повідомленнями
const JUMP_RSSI_DB = 25;          // різкий стрибок радіосигналу
const FLAP_WINDOW_MS = 60000;     // брязкіт: більше 6 перемикань стану за 60 с
const FLAP_MAX = 6;
const ANOMALY_REPEAT_MS = 300000; // одна й та сама аномалія одного пристрою - не частіше ніж раз на 5 хв
const BROKER_CONFIRM_MS = 15000;  // брокер OFFLINE довше 15 с - алерт (див. правило "зв'язок з брокером")

const nanoTime = Java.type('java.lang.System').nanoTime;
const started = Date.now();
const dev = {};                   // id -> { seen, hb, battery, rssi, flips[], occ }
DEVICES.forEach((d) => { dev[d] = { seen: 0, hb: 30, battery: null, rssi: null, flips: [], occ: null }; });
let lastAnyMsg = Date.now();
const msgTimes = [];              // час кожного повідомлення від пристроїв (для "повідомлень за хвилину")
const eventTimes = [];            // час подій системи (в'їзд, виїзд, бронь, аномалія, алерт)
const anomalySent = {};           // "пристрій|тип" -> час останньої фіксації
const activeAlerts = {};          // code -> { severity, text }
let ruleNs = 0;
let ruleCount = 0;
let uptimeOnline = 0;
let uptimeTotal = 0;
let stressRx = 0;
let stressRejected = 0;
let stressLastRx = 0;
let stressLastT = Date.now();

const upd = (item, v) => items.getItem(item).postUpdate(v);
const num = (item) => { const v = items.getItem(item).numericState; return Number.isFinite(v) ? v : 0; };
const bump = (item) => upd(item, num(item) + 1);
// час беремо з Java (часовий пояс JVM - Europe/Kyiv); js-joda у скриптах працює в UTC з поясом "SYSTEM"
const JZDT = Java.type('java.time.ZonedDateTime');
const JFMT = Java.type('java.time.format.DateTimeFormatter');
const nowIso = () => JZDT.now().format(JFMT.ISO_OFFSET_DATE_TIME);
const hhmmss = () => JZDT.now().format(JFMT.ofPattern('HH:mm:ss'));
const hhmm = () => JZDT.now().format(JFMT.ofPattern('HH:mm'));
// trigger-канал з шаблоном топіку передає лише вміст повідомлення, тому пристрій визначаємо за полем у JSON;
// для пошкодженого JSON - шукаємо "spot"/"id" регулярним виразом
const idFromRaw = (raw) => { const m = /"(?:spot|id)"\s*:\s*"([A-Z_0-9]+)"/.exec(raw || ''); return m ? m[1] : null; };
const onlineItem = (d) => (SPOTS.includes(d) ? `Spot_${d}_Online` : `Dev_${d}_Online`);
const seenItem = (d) => (SPOTS.includes(d) ? `Spot_${d}_LastSeen` : `Dev_${d}_LastSeen`);
const fwItem = (d) => (SPOTS.includes(d) ? `Spot_${d}_FW` : `Dev_${d}_FW`);

function mqtt() { return actions.get('mqtt', BRIDGE); }

function pushLog(item, text, keep) {
  const prev = String(items.getItem(item).state);
  const parts = prev && !['NULL', 'UNDEF', '-', 'немає'].includes(prev) ? prev.split(' | ') : [];
  parts.unshift(`${hhmmss()} ${text}`);
  upd(item, parts.slice(0, keep || 5).join(' | '));
}

function splitEvent(ev) {
  const i = ev.indexOf('#');
  return i < 0 ? { topic: '', payload: ev } : { topic: ev.slice(0, i), payload: ev.slice(i + 1) };
}

function sysEvent() { eventTimes.push(Date.now()); bump('KPI_Events_Total'); }

// ---------------------------------------------------------------- алерти
// Черга недоставлених алертів: якщо шлюз алертів недоступний, алерт не губиться, а повторюється кожні 5 с
// (до 200 алертів; у черзі зберігається час виникнення, тож адміністратор бачить, коли саме сталася подія).
const ALERT_QUEUE_MAX = 200;
const alertQueue = [];

function post(alert) {
  try {
    return !!actions.HTTP.sendHttpPostRequest(ALERT_URL, 'application/json', JSON.stringify(alert), 3000);
  } catch (e) {
    return false;
  }
}

function deliver(alert) {
  if (alertQueue.length === 0 && post(alert)) {
    upd('Alert_Gateway', `ok, ${hhmmss()}`);
    return;
  }
  if (alertQueue.length >= ALERT_QUEUE_MAX) alertQueue.shift();
  alertQueue.push(alert);
  upd('Alert_Gateway', `шлюз недоступний, у черзі ${alertQueue.length}, ${hhmmss()}`);
}

function flushAlerts() {
  if (!alertQueue.length) return;
  while (alertQueue.length && post({ ...alertQueue[0], delayed: true })) alertQueue.shift();
  upd('Alert_Gateway', alertQueue.length ? `шлюз недоступний, у черзі ${alertQueue.length}, ${hhmmss()}` : `ok (чергу доставлено), ${hhmmss()}`);
}

const MARK = { critical: '🔴', warning: '🟠', info: '🔵', resolved: '✅' };

/**
 * Алерт адміністратору.
 *  state "firing"   - проблема почалась і триває (рахується в "активних", доки не прийде "resolved");
 *  state "resolved" - проблема зникла;
 *  state "event"    - разова подія (аномалія, збій OTA): надсилається, але не висить в "активних".
 * Повтор того самого активного алерту не надсилається.
 */
function alert(severity, code, text, state) {
  state = state || 'firing';
  if (state === 'firing') {
    if (activeAlerts[code]) return;
    activeAlerts[code] = { severity, text };
  } else if (state === 'resolved') {
    if (!activeAlerts[code]) return;
    severity = activeAlerts[code].severity;
    delete activeAlerts[code];
  }
  if (state !== 'resolved') {
    bump('Alerts_Total');
    if (severity === 'critical') bump('Alerts_Critical');
    sysEvent();
  }
  const active = Object.values(activeAlerts);
  upd('Alerts_Active', active.length);
  upd('Alerts_Active_List', active.length ? active.map((a) => `${MARK[a.severity]} ${a.text}`).join(' | ') : 'немає');
  const mark = state === 'resolved' ? MARK.resolved : MARK[severity];
  upd('Alert_Last', `${hhmm()} ${mark} ${text}`);
  pushLog('Alert_Log', `${mark} ${text}`, 6);
  console.warn(`[alert] ${state === 'resolved' ? 'RESOLVED' : severity.toUpperCase()} ${code}: ${text}`);
  deliver({ severity, code, state: state === 'event' ? 'firing' : state, text, lot: 'lot1', ts: nowIso() });
}

// ---------------------------------------------------------------- аномалії
// Спільна причина: коли лежить брокер, шлюз або немає даних від усіх пристроїв, 33 окремі листи "пристрій без зв'язку"
// нічого не додають - адміністратор отримує один алерт про причину (придушення шквалу алертів).
const ROOT_CAUSES = ['nodata:all', 'broker', 'sim'];
const rootCause = () => ROOT_CAUSES.find((c) => activeAlerts[c]);

// Кожна аномалія рахується і пишеться в журнал; адміністратору - не частіше ніж раз на 5 хв на пару "пристрій + тип".
function anomaly(device, type, text, counter) {
  bump('Anomaly_Total');
  if (counter) bump(counter);
  const msg = `${device}: ${text}`;
  upd('Anomaly_Last', `${hhmm()} ${msg}`);
  pushLog('Anomaly_Log', msg, 6);
  console.warn(`[anomaly] ${type} ${msg}`);
  sysEvent();
  if (type === 'nodata') return;         // "без зв'язку" - окремий алерт firing/resolved у перевірці зв'язку
  const key = `${device}|${type}`;
  const t = Date.now();
  if (anomalySent[key] && t - anomalySent[key] < ANOMALY_REPEAT_MS) return;
  anomalySent[key] = t;
  alert('warning', `anomaly:${type}:${device}`, `${device}: ${text.replace(/ \(повідомлення відкинуто\)$/, '')} (аномалія)`, 'event');
}

// ---------------------------------------------------------------- heartbeat і "на зв'язку"
function seen(d, hb, fw) {
  const t = Date.now();
  lastAnyMsg = t;
  msgTimes.push(t);
  const st = dev[d];
  st.seen = t;
  if (hb) st.hb = hb;
  upd(seenItem(d), nowIso());
  if (fw && String(items.getItem(fwItem(d)).state) !== fw) upd(fwItem(d), fw);
  const on = items.getItem(onlineItem(d)).state;
  if (on !== 'ON') {
    upd(onlineItem(d), 'ON');
    if (on === 'OFF') {
      console.info(`[monitor] ${d} знову на зв'язку`);
      alert('info', `offline:${d}`, `${d} знову на зв'язку`, 'resolved');
    }
  }
  bump('KPI_Msgs_Total');
}

rules.JSRule({
  name: 'Моніторинг: датчики місць (heartbeat, перевірка, аномалії)',
  triggers: [triggers.ChannelEventTrigger(`${THING}:spotEvents`)],
  execute: (event) => {
    const t0 = nanoTime();
    const { topic, payload } = splitEvent(String(event.receivedEvent));
    const topicSpot = topic ? topic.split('/')[3] : undefined;
    const d = lib.normalizeSpot(payload, topicSpot);
    const claimed = topicSpot || d.spot || idFromRaw(payload);
    const id = SPOTS.includes(claimed) ? claimed : null;
    if (id) seen(id, d.hb, d.fw);
    if (!d.ok) {
      bump('Quarantined');
      anomaly(id || claimed || 'невідомий пристрій', 'invalid', `${d.errors.join('; ')} (повідомлення відкинуто)`, 'Anomaly_Invalid');
      return;
    }
    const st = dev[d.spot];
    // різкі стрибки показників між двома сусідніми повідомленнями
    if (st.battery !== null && Math.abs(d.battery - st.battery) > JUMP_BATTERY_V) {
      anomaly(d.spot, 'jump', `стрибок напруги ${st.battery.toFixed(2)} -> ${d.battery.toFixed(2)} В`, 'Anomaly_Jump');
    }
    if (st.rssi !== null && Math.abs(d.rssi - st.rssi) > JUMP_RSSI_DB) {
      anomaly(d.spot, 'jump-rssi', `стрибок RSSI ${st.rssi} -> ${d.rssi} dBm`, 'Anomaly_Jump');
    }
    st.battery = d.battery;
    st.rssi = d.rssi;
    // брязкіт: стан місця перемикається частіше, ніж фізично можливо
    if (st.occ !== null && st.occ !== d.occupied) {
      const t = Date.now();
      st.flips.push(t);
      while (st.flips.length && t - st.flips[0] > FLAP_WINDOW_MS) st.flips.shift();
      if (st.flips.length > FLAP_MAX) {
        anomaly(d.spot, 'flapping', `${st.flips.length} перемикань за ${FLAP_WINDOW_MS / 1000} с (несправний датчик або перешкоди)`, 'Anomaly_Flapping');
      }
    }
    st.occ = d.occupied;
    ruleNs += nanoTime() - t0;
    ruleCount += 1;
  },
});

rules.JSRule({
  name: 'Моніторинг: heartbeat шлагбаумів і табло',
  triggers: [triggers.ChannelEventTrigger(`${THING}:deviceStatus`)],
  execute: (event) => {
    const { topic, payload } = splitEvent(String(event.receivedEvent));
    let d;
    try { d = JSON.parse(payload); } catch (e) {
      anomaly(idFromRaw(payload) || 'невідомий пристрій', 'invalid', 'некоректний JSON heartbeat', 'Anomaly_Invalid');
      return;
    }
    const id = d.id || (topic ? topic.split('/')[3] : null);
    if (!GATEWAY_DEVICES.includes(id)) return;
    seen(id, Number(d.hb) || 30, d.fw);
    if (Number.isFinite(Number(d.uptime_s))) upd(`Dev_${id}_Uptime`, Number(d.uptime_s));
  },
});

// ---------------------------------------------------------------- перевірка зв'язку, uptime, KPI кожні 5 с
rules.JSRule({
  name: 'Моніторинг: перевірка зв\'язку і KPI',
  triggers: [triggers.GenericCronTrigger('0/5 * * * * ?')],
  execute: () => {
    flushAlerts();
    const t = Date.now();
    const offline = [];
    DEVICES.forEach((d) => {
      const st = dev[d];
      const limit = HB_FACTOR * st.hb * 1000;
      const isOff = st.seen ? t - st.seen > limit : t - started > STARTUP_GRACE_MS;
      if (isOff) offline.push(d);
      const on = items.getItem(onlineItem(d)).state;
      if (isOff && on !== 'OFF') {
        upd(onlineItem(d), 'OFF');
        const ago = st.seen ? `${Math.round((t - st.seen) / 1000)} с без даних` : 'жодного повідомлення після старту';
        anomaly(d, 'nodata', `${ago} (норма до ${HB_FACTOR * st.hb} с)`, 'Anomaly_NoData');
        const sev = GATEWAY_DEVICES.includes(d) ? 'critical' : 'warning';
        if (!rootCause()) alert(sev, `offline:${d}`, `${d} без зв'язку: ${ago}`);
      }
    });
    // на зв'язку - лише пристрої з підтвердженим heartbeat; ті, від кого після старту ще нічого не було, - "очікуємо"
    const waiting = DEVICES.filter((d) => !dev[d].seen && !offline.includes(d));
    const online = DEVICES.length - offline.length - waiting.length;
    upd('Dev_Total', DEVICES.length);
    upd('Dev_Online', online);
    const parts = [];
    if (offline.length) parts.push(offline.join(', '));
    if (waiting.length) parts.push(`очікуємо першого повідомлення: ${waiting.length}`);
    upd('Dev_Offline_List', parts.length ? parts.join('; ') : 'немає');
    uptimeOnline += online;
    uptimeTotal += DEVICES.length - waiting.length;
    if (uptimeTotal) upd('KPI_Uptime_Pct', Math.round((10000 * uptimeOnline) / uptimeTotal) / 100);

    // жодного повідомлення від жодного пристрою - проблема не в датчику, а в брокері, мережі або шлюзі
    if (t - lastAnyMsg > NO_DATA_ALL_MS) alert('critical', 'nodata:all', `Жодного повідомлення від пристроїв ${Math.round((t - lastAnyMsg) / 1000)} с (брокер, мережа або шлюз)`);
    else alert('info', 'nodata:all', 'Дані від пристроїв знову надходять', 'resolved');

    while (msgTimes.length && t - msgTimes[0] > 60000) msgTimes.shift();
    upd('KPI_Msgs_Min', msgTimes.length);
    while (eventTimes.length && t - eventTimes[0] > 3600000) eventTimes.shift();
    upd('KPI_Events_Hour', eventTimes.length);
    if (ruleCount) { upd('KPI_Rule_ms', Math.round(ruleNs / ruleCount / 10000) / 100); ruleNs = 0; ruleCount = 0; }

    // середні значення по датчиках
    const bats = SPOTS.map((s) => items.getItem(`Spot_${s}_Battery`).numericState).filter(Number.isFinite);
    const rssis = SPOTS.map((s) => items.getItem(`Spot_${s}_RSSI`).numericState).filter(Number.isFinite);
    if (bats.length) upd('KPI_Avg_Battery', Math.round((1000 * bats.reduce((a, b) => a + b, 0)) / bats.length) / 1000);
    if (rssis.length) upd('KPI_Avg_RSSI', Math.round((10 * rssis.reduce((a, b) => a + b, 0)) / rssis.length) / 10);

    // версії прошивок
    const fws = {};
    DEVICES.forEach((d) => { const v = String(items.getItem(fwItem(d)).state); if (!['NULL', 'UNDEF'].includes(v)) fws[v] = (fws[v] || 0) + 1; });
    upd('OTA_Summary', Object.keys(fws).sort().map((v) => `${v}: ${fws[v]}`).join(', ') || '-');
    const v2 = Object.entries(fws).filter(([v]) => v.startsWith('2.')).reduce((a, [, n]) => a + n, 0);
    upd('KPI_FW_v2_Pct', Math.round((100 * v2) / DEVICES.length));

    // стрес-тест: швидкість обробки
    const dt = (t - stressLastT) / 1000;
    upd('Stress_Received', stressRx);
    upd('Stress_Rejected', stressRejected);
    upd('Stress_Rate', Math.round((10 * (stressRx - stressLastRx)) / dt) / 10);
    stressLastRx = stressRx;
    stressLastT = t;
  },
});

// ---------------------------------------------------------------- середні значення і тренди з persistence (щохвилини)
function persisted(item, fn, ts) {
  try {
    const r = items.getItem(item).persistence[fn](ts, 'rrd4j');
    if (r === null || r === undefined) return NaN;
    if (typeof r === 'number') return r;
    if (Number.isFinite(r.numericState)) return r.numericState;
    return parseFloat(String(r.state !== undefined ? r.state : r));
  } catch (e) { return NaN; }
}

function trend(item, minutes, unit) {
  const ago = time.toZDT().minusMinutes(minutes);
  const fn = typeof items.getItem(item).persistence.persistedState === 'function' ? 'persistedState' : 'historicState';
  const before = persisted(item, fn, ago);
  const now = num(item);
  if (!Number.isFinite(before)) return 'недостатньо історії';
  const delta = Math.round((now - before) * 10) / 10;
  const arrow = delta > 0.5 ? 'зростає' : delta < -0.5 ? 'спадає' : 'стабільно';
  return `${arrow} (${delta > 0 ? '+' : ''}${delta} ${unit} за ${minutes} хв)`;
}

rules.JSRule({
  name: 'Моніторинг: середні значення і тренди',
  triggers: [triggers.GenericCronTrigger('30 * * * * ?')],
  execute: () => {
    const avg = persisted('Occupancy_Pct', 'averageSince', time.toZDT().minusHours(1));
    if (Number.isFinite(avg)) upd('KPI_Avg_Occupancy', Math.round(avg * 10) / 10);
    upd('KPI_Occ_Trend', trend('Occupancy_Pct', 15, 'п.п.'));
    upd('KPI_Msg_Trend', trend('KPI_Msgs_Min', 15, 'пов./хв'));
  },
});

// ---------------------------------------------------------------- події бізнес-логіки для KPI "події системи"
rules.JSRule({
  name: 'Моніторинг: лічильник подій',
  triggers: ['Entries_Today', 'Sessions_Today', 'Denied_Today', 'Reservations_Today', 'NoShow_Today']
    .map((i) => triggers.ItemStateChangeTrigger(i)),
  execute: (event) => {
    if (Number(event.newState) > Number(event.oldState)) sysEvent();
  },
});

// ---------------------------------------------------------------- пороги бізнес-показників -> алерти
rules.JSRule({
  name: 'Моніторинг: алерти за порогами',
  triggers: ['Alert_Full', 'Alert_Battery', 'Alert_Overstay'].map((i) => triggers.ItemStateChangeTrigger(i)),
  execute: (event) => {
    const item = event.itemName;
    const on = String(event.newState) === 'ON';
    const details = String(items.getItem('Alert_Details').state);
    const text = {
      Alert_Full: `Заповненість ${num('Occupancy_Pct')} % (поріг 90 %)`,
      Alert_Battery: `Низький заряд батарей датчиків (< 3.0 В): ${details}`,
      Alert_Overstay: `Довга стоянка понад 8 год: ${details}`,
    }[item];
    if (on) alert(item === 'Alert_Overstay' ? 'info' : 'warning', `threshold:${item}`, text);
    else alert('info', `threshold:${item}`, `${item}: показник повернувся в норму`, 'resolved');
  },
});

// ---------------------------------------------------------------- брокер і симулятор
rules.JSRule({
  name: 'Моніторинг: зв\'язок з брокером MQTT',
  triggers: [triggers.ThingStatusChangeTrigger(BRIDGE)],
  execute: (event) => {
    const st = String(event.newStatus);
    upd('MQTT_Broker_Status', `${st} з ${hhmmss()}`);
    // UNINITIALIZED / INITIALIZING / UNKNOWN - це запуск або зупинка самого openHAB, а не збій брокера
    if (st === 'ONLINE') alert('info', 'broker', 'Брокер MQTT знову доступний', 'resolved');
    // OFFLINE підтверджуємо через 15 с: під час зупинки openHAB з'єднання теж на мить стає OFFLINE, але таймер уже не спрацює;
    // так само не реагуємо на короткий розрив, після якого binding сам перепідключився
    else if (st === 'OFFLINE') {
      setTimeout(() => {
        if (String(things.getThing(BRIDGE).status) === 'OFFLINE') {
          alert('critical', 'broker', 'Брокер MQTT недоступний понад 15 с: дані від пристроїв не надходять');
        }
      }, BROKER_CONFIRM_MS);
    }
  },
});

rules.JSRule({
  name: 'Моніторинг: емулятор пристроїв (LWT)',
  triggers: [triggers.ItemStateChangeTrigger('Sim_Status')],
  execute: (event) => {
    if (String(event.newState) === 'offline') alert('critical', 'sim', 'Шлюз пристроїв (емулятор) відключився від брокера (LWT)');
    else if (String(event.newState) === 'online') alert('info', 'sim', 'Шлюз пристроїв знову підключений', 'resolved');
  },
});

// ---------------------------------------------------------------- OTA
rules.JSRule({
  name: 'Моніторинг: статус OTA',
  triggers: [triggers.ChannelEventTrigger(`${THING}:otaStatus`)],
  execute: (event) => {
    let d;
    try { d = JSON.parse(splitEvent(String(event.receivedEvent)).payload); } catch (e) { return; }
    if (!DEVICES.includes(d.id)) return;
    const text = `${d.id}: ${d.state}${d.target ? ` -> ${d.target}` : ''}${d.reason ? ` (${d.reason})` : ''}`;
    upd('OTA_Last', `${hhmmss()} ${text}`);
    if (d.campaign && d.campaign !== '-') upd('OTA_Campaign', d.campaign);
    if (['done', 'failed', 'rolled_back'].includes(d.state)) pushLog('OTA_Log', text, 6);
    if (d.state === 'done') { bump('OTA_Done'); if (d.fw) upd(fwItem(d.id), d.fw); }
    if (d.state === 'failed' || d.state === 'rolled_back') {
      bump('OTA_Failed');
      alert('warning', `ota:${d.id}:${d.target}`, `OTA ${text}`, 'event');
    }
  },
});

// ---------------------------------------------------------------- стрес-тест
rules.JSRule({
  name: 'Стрес-тест: обробка телеметрії',
  triggers: [triggers.ChannelEventTrigger(`${THING}:stressEvents`)],
  execute: (event) => {
    const { topic, payload } = splitEvent(String(event.receivedEvent));
    let d;
    try { d = JSON.parse(payload); } catch (e) { stressRejected += 1; return; }
    const n = Number(d.id !== undefined ? d.id : (topic ? topic.split('/')[2] : NaN));
    const v = Number(d.value);
    if (!(n >= 1 && n <= 50) || !Number.isFinite(v)) { stressRejected += 1; return; }
    stressRx += 1;
    upd(`Stress_Dev_${String(n).padStart(2, '0')}`, v);
    mqtt().publishMQTT('parking/stress/ack', JSON.stringify({ id: n, seq: d.seq, t: d.t }), false);
  },
});

// ---------------------------------------------------------------- ініціалізація
rules.JSRule({
  name: 'Моніторинг: ініціалізація',
  triggers: [triggers.SystemStartlevelTrigger(100)],
  execute: () => {
    ['Anomaly_Total', 'Anomaly_Invalid', 'Anomaly_Jump', 'Anomaly_Flapping', 'Anomaly_NoData', 'Quarantined',
      'Alerts_Total', 'Alerts_Critical', 'Alerts_Active', 'KPI_Msgs_Total', 'KPI_Events_Total', 'OTA_Done', 'OTA_Failed']
      .forEach((i) => { if (!Number.isFinite(items.getItem(i).numericState)) upd(i, 0); });
    upd('Alerts_Active_List', 'немає');
    ['Anomaly_Last', 'Anomaly_Log', 'Alert_Last', 'Alert_Log', 'OTA_Last', 'OTA_Log']
      .forEach((i) => { if (['NULL', 'UNDEF'].includes(String(items.getItem(i).state))) upd(i, 'немає'); });
    if (['NULL', 'UNDEF'].includes(String(items.getItem('OTA_Campaign').state))) upd('OTA_Campaign', 'немає');
    upd('Alert_Gateway', '-');
    upd('MQTT_Broker_Status', String(things.getThing(BRIDGE).status));
    // restoreOnStartup повернув би старе значення "33 на зв'язку" з бази - а насправді стан пристроїв ще невідомий
    upd('Dev_Online', 0);
    upd('Dev_Offline_List', `очікуємо першого повідомлення: ${DEVICES.length}`);
  },
});
