"""Аналіз економічної доцільності "Розумної парковки" для одного майданчика на 100 місць.

Усі допущення - у словниках нижче; скрипт рахує CAPEX, OPEX, вигоду, окупність, ROI і NPV за трьома сценаріями
та записує таблиці в docs/economics_tables.md (вставляються в docs/economics.md).

python scripts/economics.py
"""
from pathlib import Path

SPOTS = 100
HOURS = 12            # платні години на добу
DAYS = 30             # днів на місяць
TARIFF = 20           # грн/год - фактичний середній чек з урахуванням 15 хв безкоштовно і добового ліміту
BASE_OCC = 0.55       # середня заповненість зараз (водії не знають, де вільно, частина їде деінде)
DISCOUNT = 0.15       # ставка дисконтування для NPV, річна

CAPEX_HW = [  # (стаття, кількість, ціна за од., грн)
    ("Датчик місця (магнітометр, LoRaWAN, батарея 5 років)", SPOTS, 2400),
    ("Монтаж датчиків", SPOTS, 400),
    ("LoRaWAN-шлюз з антеною", 1, 16000),
    ("ANPR-камера (в'їзд, виїзд)", 2, 18000),
    ("Контролер шлагбаума (реле, ввід-вивід)", 2, 6000),
    ("LED-табло на в'їзді", 1, 22000),
    ("Платіжний термінал (картка, Apple/Google Pay)", 1, 35000),
    ("Сервер на майданчику (міні-ПК, openHAB, брокер MQTT)", 1, 18000),
    ("Мережа, кабелі, монтаж обладнання", 1, 15000),
]
CAPEX_DEV = [  # (робота, годин, ставка грн/год)
    ("Backend: правила openHAB, інтеграції, тариф, звіти", 160, 900),
    ("Застосунок водія (PWA): карта, бронювання, оплата", 200, 900),
    ("Тестування (функціональне, навантажувальне, польове)", 60, 700),
    ("Аналітика, дизайн, керування проєктом", 40, 900),
]
OPEX = [  # (стаття, грн/міс)
    ("Інтернет на майданчику, SIM для камер і термінала", 800),
    ("Хмара: резервні копії, моніторинг, домен", 1500),
    ("Технічна підтримка (0.25 ставки техніка)", 6000),
    ("Заміна батарей датчиків (100 x 300 грн раз на 5 років)", round(SPOTS * 300 / 60)),
    ("Резерв на ремонт (2 % CAPEX обладнання на рік)", None),          # рахується нижче
    ("Комісія еквайрингу 1.5 % на 70 % безготівкових оплат", None),   # рахується нижче
]

SCENARIOS = {  # приріст заповненості (в. п.), економія на касирах (ставок), втрати каси, що зникають (частка виручки)
    "Песимістичний": {"occ": 0.03, "cashiers": 0.0, "leak": 0.01},
    "Базовий":       {"occ": 0.06, "cashiers": 1.0, "leak": 0.03},
    "Оптимістичний": {"occ": 0.10, "cashiers": 1.5, "leak": 0.04},
}
CASHIER = 22000        # грн/міс за ставку касира разом з ЄСВ
EXTRA = {"reservations": 6 * 20 * DAYS, "charging": 4 * 0.5 * 25 * 8 * 0.3 * DAYS}   # бронь: 6/день x 20 грн; маржа зарядки 30 % з 4 місць


def money(v):
    return f"{v:,.0f}".replace(",", " ")


def main():
    hw = sum(q * p for _, q, p in CAPEX_HW)
    dev = sum(h * r for _, h, r in CAPEX_DEV)
    capex = hw + dev
    base_rev = SPOTS * HOURS * BASE_OCC * TARIFF * DAYS

    lines = ["<!-- згенеровано scripts/economics.py -->", "", "### CAPEX: обладнання (100 місць)", "",
             "| Стаття | К-сть | Ціна, грн | Сума, грн |", "|---|---:|---:|---:|"]
    lines += [f"| {n} | {q} | {money(p)} | {money(q * p)} |" for n, q, p in CAPEX_HW]
    lines += [f"| **Разом обладнання** | | | **{money(hw)}** |", "", f"На одне місце: **{money(hw / SPOTS)} грн**.", "",
              "### CAPEX: розробка MVP", "", "| Робота | Годин | Ставка, грн/год | Сума, грн |", "|---|---:|---:|---:|"]
    lines += [f"| {n} | {h} | {r} | {money(h * r)} |" for n, h, r in CAPEX_DEV]
    lines += [f"| **Разом розробка** | {sum(h for _, h, _ in CAPEX_DEV)} | | **{money(dev)}** |", "",
              f"**CAPEX усього: {money(capex)} грн** (розробка - разова; на наступних майданчиках лишається лише обладнання й налаштування).", ""]

    results = []
    for name, sc in SCENARIOS.items():
        extra_occ = SPOTS * HOURS * sc["occ"] * TARIFF * DAYS
        new_rev = base_rev + extra_occ
        benefit = {
            "Приріст заповненості": extra_occ,
            "Економія на касирах": sc["cashiers"] * CASHIER,
            "Менше втрат каси (загублені талони, помилки)": sc["leak"] * base_rev,
            "Бронювання": EXTRA["reservations"],
            "Маржа зарядки електромобілів": EXTRA["charging"],
        }
        opex = {n: v for n, v in OPEX if v is not None}
        opex["Резерв на ремонт (2 % CAPEX обладнання на рік)"] = round(hw * 0.02 / 12)
        opex["Комісія еквайрингу 1.5 % на 70 % безготівкових оплат"] = round(new_rev * 0.7 * 0.015)
        b, o = sum(benefit.values()), sum(opex.values())
        net = b - o
        payback = capex / net if net > 0 else float("inf")
        npv = -capex + sum(net / (1 + DISCOUNT / 12) ** m for m in range(1, 37))
        roi = (net * 36 - capex) / capex
        results.append((name, benefit, opex, b, o, net, payback, npv, roi))

    base = results[1]
    lines += ["### OPEX (базовий сценарій), грн/міс", "", "| Стаття | грн/міс |", "|---|---:|"]
    lines += [f"| {n} | {money(v)} |" for n, v in base[2].items()]
    lines += [f"| **Разом** | **{money(base[4])}** |", "",
              "### Вигода (базовий сценарій), грн/міс", "", "| Джерело | грн/міс |", "|---|---:|"]
    lines += [f"| {n} | {money(v)} |" for n, v in base[1].items()]
    lines += [f"| **Разом** | **{money(base[3])}** |", "",
              "### Сценарії", "",
              f"Поточна виручка: {SPOTS} місць x {HOURS} год x {BASE_OCC:.0%} x {TARIFF} грн x {DAYS} днів = **{money(base_rev)} грн/міс**.", "",
              "| Сценарій | Приріст заповненості | Вигода, грн/міс | OPEX, грн/міс | Чистий ефект, грн/міс | Окупність, міс | ROI за 3 роки | NPV за 3 роки (15 %), грн |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for (name, _, _, b, o, net, pb, npv, roi), sc in zip(results, SCENARIOS.values()):
        lines.append(f"| {name} | +{sc['occ'] * 100:.0f} в. п. | {money(b)} | {money(o)} | {money(net)} | {pb:.1f} | {roi:.0%} | {money(npv)} |")
    out = Path(__file__).resolve().parents[1] / "docs" / "economics_tables.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"CAPEX {money(capex)}; base net {money(base[5])}/mo; payback {base[6]:.1f} mo; ROI3y {base[8]:.0%}")
    for name, *_, net, pb, npv, roi in results:
        print(f"  {name}: net {money(net)}/mo, payback {pb:.1f} mo, NPV {money(npv)}, ROI {roi:.0%}")


if __name__ == "__main__":
    main()
