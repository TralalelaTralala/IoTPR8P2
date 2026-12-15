// Логіка розумної парковки (openHAB JS Scripting).
//
//  датчики місць  -> стан місця, батарея, RSSI (лише повідомлення, що пройшли перевірку parking-lib.normalizeSpot)
//  запит на в'їзд -> рішення шлагбаума (відкрити / відмовити), початок сесії
//  виїзд          -> тривалість і оплата за тарифом, статистика доби
//  кожні 5 с      -> вільні місця по зонах, табло, тривоги (заповненість, зв'язок, батарея, довга стоянка)
//  бронювання     -> з застосунку водія (Reserve_Request "місце|номер") або з sitemap; утримання 30 хв часу парковки
// Зв'язок пристроїв (heartbeat, Spot_*_Online), аномалії, алерти і KPI - у monitoring.js.

const lib = require('parking-lib');
const { SPOTS, ZONES } = lib;

const THING = 'mqtt:topic:mosquitto:parking';
const BASE = 'parking/lot1';
const HOLD_MIN = 30;           // утримання броні, хв часу парковки
const LOW_BATTERY = 3.0;       // В
const OVERSTAY_MIN = 8 * 60;   // довга стоянка, хв часу парковки

const sessions = {};           // plate -> { entry_ts, kind, reserved }
const reservations = {};       // spot -> { plate, until (sim ts) }

function mqtt() { return actions.get('mqtt', 'mqtt:broker:mosquitto'); }
function publish(topic, payload, retain) { mqtt().publishMQTT(topic, typeof payload === 'string' ? payload : JSON.stringify(payload), retain === true); }
const upd = (item, v) => items.getItem(item).postUpdate(v);
const num = (item) => { const v = items.getItem(item).numericState; return Number.isFinite(v) ? v : 0; };
const bump = (item, by) => upd(item, num(item) + (by || 1));

function simNow() {
  const s = items.getItem('Sim_Time').state;
  return s && s !== 'NULL' && s !== 'UNDEF' ? s : new Date().toISOString().slice(0, 19);
}

function log(text) {
  const t = simNow().slice(11, 16);
  const prev = items.getItem('Event_Log').state;
  const parts = prev && prev !== 'NULL' && prev !== 'UNDEF' && prev !== '-' ? prev.split(' | ') : [];
  parts.unshift(`${t} ${text}`);
  upd('Event_Log', parts.slice(0, 5).join(' | '));
  console.info(`[parking] ${text}`);
}

function splitEvent(ev) {
  const i = ev.indexOf('#');
  return i < 0 ? { topic: '', payload: ev } : { topic: ev.slice(0, i), payload: ev.slice(i + 1) };
}

function freeSpots() {
  return SPOTS.filter((s) => items.getItem(`Spot_${s}`).state !== 'ON' && !reservations[s] &&
                             items.getItem(`Spot_${s}_Online`).state !== 'OFF');
}

function releaseReservation(spot, why) {
  const r = reservations[spot];
  if (!r) return;
  delete reservations[spot];
  publish(`${BASE}/spot/${spot}/reserved`, { reserved: false, plate: r.plate }, true);
  upd(`Spot_${spot}_Res`, '-');
  log(`бронь ${spot} (${r.plate}) ${why}`);
}

function showReservations() {
  const list = Object.entries(reservations).map(([s, r]) => `${s} ${r.plate} до ${r.until.slice(11, 16)}`);
  upd('Reserve_Active', list.length ? list.join(', ') : 'немає');
}

// ---------------------------------------------------------------- датчики місць
rules.JSRule({
  name: 'Парковка: датчики місць',
  triggers: [triggers.ChannelEventTrigger(`${THING}:spotEvents`)],
  execute: (event) => {
    const { topic, payload } = splitEvent(String(event.receivedEvent));
    const d = lib.normalizeSpot(payload, topic.split('/')[3]);
    if (!d.ok) return;            // некоректне повідомлення: стан не змінюємо, аномалію фіксує monitoring.js
    const spot = d.spot;
    const was = items.getItem(`Spot_${spot}`).state;
    const now = d.occupied ? 'ON' : 'OFF';
    if (was !== now) upd(`Spot_${spot}`, now);
    upd(`Spot_${spot}_Battery`, Math.round(d.battery * 1000) / 1000);
    upd(`Spot_${spot}_RSSI`, d.rssi);
    // заброньоване місце зайняв водій, що бронював
    if (now === 'ON' && reservations[spot]) {
      const plate = reservations[spot].plate;
      if (sessions[plate]) {
        sessions[plate].reserved = true;
        releaseReservation(spot, 'виконана - авто на місці');
        showReservations();
      }
    }
  },
});

// ---------------------------------------------------------------- шлагбаум: в'їзд
rules.JSRule({
  name: 'Парковка: рішення шлагбаума на в\'їзді',
  triggers: [triggers.ChannelEventTrigger(`${THING}:entryRequest`)],
  execute: (event) => {
    let d;
    try { d = JSON.parse(splitEvent(String(event.receivedEvent)).payload); } catch (e) { return; }
    const hasRes = Object.values(reservations).some((r) => r.plate === d.plate);
    // місця, які може зайняти саме це авто: звичайне - A/B, електромобіль - E або A/B, з дозволом - D або A/B
    const zones = { ev: 'EAB', disabled: 'DAB' }[d.kind] || 'AB';
    const free = freeSpots().filter((s) => zones.includes(s[0]));
    let action = 'open';
    let reason = hasRes ? 'бронь' : `підходить вільних ${free.length}`;
    if (!hasRes && free.length === 0) {
      action = 'deny';
      reason = d.kind === 'regular' ? 'загальні місця зайняті' : 'місць немає';
    }
    publish(`${BASE}/gate/entry/cmd`, { plate: d.plate, action, reason, sim_ts: d.sim_ts });
    if (action === 'open') {
      sessions[d.plate] = { entry_ts: d.sim_ts, kind: d.kind, reserved: hasRes };
      bump('Entries_Today');
    } else {
      bump('Denied_Today');
      log(`відмова ${d.plate}: ${reason}`);
    }
  },
});

// ---------------------------------------------------------------- шлагбаум: виїзд і оплата
rules.JSRule({
  name: 'Парковка: виїзд і оплата',
  triggers: [triggers.ChannelEventTrigger(`${THING}:exitEvent`)],
  execute: (event) => {
    let d;
    try { d = JSON.parse(splitEvent(String(event.receivedEvent)).payload); } catch (e) { return; }
    const s = sessions[d.plate] || { entry_ts: d.entry_ts, kind: d.kind, reserved: false };
    delete sessions[d.plate];
    const minutes = lib.minutesBetween(s.entry_ts, d.sim_ts);
    const f = lib.fee(minutes, d.spot, s.kind, s.reserved);
    const n = num('Sessions_Today') + 1;
    upd('Sessions_Today', n);
    upd('Revenue_Today', num('Revenue_Today') + f.total);
    upd('Avg_Duration', Math.round((num('Avg_Duration') * (n - 1) + minutes) / n));
    upd('Last_Fee', f.total);
    const parts = [`паркування ${f.parking}`];
    if (f.charging) parts.push(`зарядка ${f.kwh} кВт·год ${f.charging}`);
    if (f.reservation) parts.push(`бронь ${f.reservation}`);
    upd('Last_Session', `${d.plate}, ${d.spot}, ${Math.floor(minutes / 60)} год ${minutes % 60} хв: ${f.total} грн (${parts.join(' + ')})`);
  },
});

// ---------------------------------------------------------------- бронювання
function reserve(spot, plate) {
  spot = (spot || '').trim().toUpperCase();
  plate = (plate || '').trim().toUpperCase();
  if (!SPOTS.includes(spot) || !plate) {
    log(`бронь відхилено: невірні дані "${spot}" "${plate}"`);
    upd('Reserve_Result', `❌ Не заброньовано: місця "${spot}" немає або не вказано номер авто`);
    return;
  }
  if (!freeSpots().includes(spot)) {
    log(`бронь відхилено: ${spot} зайняте або вже заброньоване`);
    upd('Reserve_Result', `❌ Не заброньовано: ${spot} зайняте або вже заброньоване`);
    return;
  }
  const until = new Date(new Date(simNow()).getTime() + HOLD_MIN * 60000);
  const untilIso = `${until.getFullYear()}-${String(until.getMonth() + 1).padStart(2, '0')}-${String(until.getDate()).padStart(2, '0')}T` +
                   `${String(until.getHours()).padStart(2, '0')}:${String(until.getMinutes()).padStart(2, '0')}:00`;
  reservations[spot] = { plate, until: untilIso };
  publish(`${BASE}/spot/${spot}/reserved`, { reserved: true, plate, until: untilIso }, true);
  upd(`Spot_${spot}_Res`, `${plate} до ${untilIso.slice(11, 16)}`);
  bump('Reservations_Today');
  log(`бронь ${spot} для ${plate} до ${untilIso.slice(11, 16)}`);
  upd('Reserve_Result', `✅ ${spot} заброньовано для ${plate} до ${untilIso.slice(11, 16)}`);
  showReservations();
}

rules.JSRule({
  name: 'Парковка: бронювання із застосунку водія',
  triggers: [triggers.ItemCommandTrigger('Reserve_Request')],
  execute: (event) => {
    const [spot, plate] = String(event.receivedCommand).split('|');
    reserve(spot, plate);
  },
});

rules.JSRule({
  name: 'Парковка: бронювання з sitemap',
  triggers: [triggers.ItemCommandTrigger('Reserve_Go', 'ON')],
  execute: () => {
    reserve(String(items.getItem('Reserve_Spot').state), String(items.getItem('Reserve_Plate').state));
    upd('Reserve_Go', 'OFF');
  },
});

// ---------------------------------------------------------------- кожні 5 с: зведення, табло, тривоги
rules.JSRule({
  name: 'Парковка: вільні місця, табло, тривоги',
  triggers: [triggers.GenericCronTrigger('0/5 * * * * ?')],
  execute: () => {
    const now = simNow();
    upd('Sim_Time_Text', `${now.slice(8, 10)}.${now.slice(5, 7)} ${now.slice(11, 16)}`);
    // прострочені броні
    Object.entries(reservations).forEach(([s, r]) => {
      if (now > r.until) { releaseReservation(s, 'скасована - водій не приїхав'); bump('NoShow_Today'); }
    });
    showReservations();

    // датчики без зв'язку (стан Spot_*_Online веде monitoring.js за heartbeat)
    const offline = SPOTS.filter((s) => items.getItem(`Spot_${s}_Online`).state === 'OFF');

    // вільні місця по зонах (без зайнятих, заброньованих і місць з датчиком без зв'язку)
    const free = freeSpots();
    const byZone = {};
    Object.keys(ZONES).forEach((z) => { byZone[z] = free.filter((s) => s[0] === z).length; upd(`Free_${z}`, byZone[z]); });
    const occupied = SPOTS.filter((s) => items.getItem(`Spot_${s}`).state === 'ON').length;
    upd('Free_Total', free.length);
    upd('Cars_On_Site', occupied);
    const occPct = Math.round((100 * occupied) / SPOTS.length);
    upd('Occupancy_Pct', occPct);

    // табло на в'їзді
    const text = free.length === 0 ? 'МІСЦЬ НЕМАЄ' : `ВІЛЬНО ${free.length} | A:${byZone.A} B:${byZone.B} E:${byZone.E} D:${byZone.D}`;
    if (items.getItem('Entry_Display').state !== text) items.getItem('Entry_Display').sendCommand(text);

    // тривоги
    const lowBat = SPOTS.filter((s) => { const b = items.getItem(`Spot_${s}_Battery`).numericState; return Number.isFinite(b) && b < LOW_BATTERY; });
    const overstay = Object.entries(sessions).filter(([, ss]) => lib.minutesBetween(ss.entry_ts, now) > OVERSTAY_MIN).map(([p]) => p);
    const set = (item, on) => { if (items.getItem(item).state !== (on ? 'ON' : 'OFF')) upd(item, on ? 'ON' : 'OFF'); };
    set('Alert_Full', occPct >= 90);
    set('Alert_Sensor', offline.length > 0);
    set('Alert_Battery', lowBat.length > 0);
    set('Alert_Overstay', overstay.length > 0);
    const details = [];
    if (occPct >= 90) details.push(`заповненість ${occPct} %`);
    if (offline.length) details.push(`без зв'язку: ${offline.join(', ')}`);
    if (lowBat.length) details.push(`низький заряд: ${lowBat.join(', ')}`);
    if (overstay.length) details.push(`довга стоянка: ${overstay.join(', ')}`);
    upd('Alert_Details', details.length ? details.join('; ') : 'немає');

    // нова доба парковки - підсумок і обнулення лічильників
    const day = now.slice(0, 10);
    if (cache.private.get('day') && cache.private.get('day') !== day) {
      upd('Revenue_Prev', num('Revenue_Today'));
      log(`доба ${cache.private.get('day')}: виручка ${num('Revenue_Today')} грн, сесій ${num('Sessions_Today')}`);
      ['Sessions_Today', 'Revenue_Today', 'Avg_Duration', 'Entries_Today', 'Denied_Today', 'Reservations_Today', 'NoShow_Today']
        .forEach((i) => upd(i, 0));
    }
    cache.private.put('day', day);
  },
});

rules.JSRule({
  name: 'Парковка: ініціалізація',
  triggers: [triggers.SystemStartlevelTrigger(100)],
  execute: () => {
    ['Sessions_Today', 'Revenue_Today', 'Revenue_Prev', 'Avg_Duration', 'Entries_Today', 'Denied_Today', 'Reservations_Today', 'NoShow_Today']
      .forEach((i) => { if (!Number.isFinite(items.getItem(i).numericState)) upd(i, 0); });
    upd('Event_Log', '-');
    upd('Reserve_Active', 'немає');
    upd('Last_Session', '-');
    upd('Reserve_Result', '-');
    if (['NULL', 'UNDEF'].includes(String(items.getItem('Reserve_Plate').state))) upd('Reserve_Plate', 'AA7777PP');
    if (['NULL', 'UNDEF'].includes(String(items.getItem('Reserve_Spot').state))) upd('Reserve_Spot', 'E01');
    SPOTS.forEach((s) => upd(`Spot_${s}_Res`, '-'));
  },
});
