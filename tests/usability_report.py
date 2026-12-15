"""Юзабіліті-тест: заносить відповіді учасників через анкету (/api/survey) і рахує результати.

python tests/usability_report.py --submit     # надіслати відповіді персон з usability_personas.json через анкету
python tests/usability_report.py              # звіт за всіма відповідями анкети -> results/usability.md

Рахується: SUS (System Usability Scale, 0-100), успішність кожного завдання, середній час і складність,
зміна між раундами v1 (до виправлень) і v2 (після).
"""
import json
import statistics
import sys
import urllib.request
from pathlib import Path

SIM = "http://127.0.0.1:8099"
ROOT = Path(__file__).resolve().parents[1]
DATA = json.loads((ROOT / "tests" / "usability_personas.json").read_text(encoding="utf-8"))
TASKS = ["Т1 вільні місця зони E", "Т2 бронювання E02", "Т3 пристрої без зв'язку", "Т4 шлагбаум: last seen і прошивка",
         "Т5 останній алерт"]


def sus(answers):
    """SUS: непарні питання (позитивні) - відповідь-1, парні (негативні) - 5-відповідь, сума x 2.5."""
    return sum((a - 1) if i % 2 == 0 else (5 - a) for i, a in enumerate(answers)) * 2.5


def grade(score):
    return "відмінно" if score >= 85 else "добре" if score >= 72 else "прийнятно (OK)" if score >= 68 else "нижче середнього" if score >= 51 else "погано"


def submit():
    for rnd, people in DATA["rounds"].items():
        for code, r in people.items():
            p = DATA["personas"][code]
            body = {"participant": f"{code} ({p['name']}, персона)", "round": rnd, "role": p["role"], "experience": p["experience"],
                    "liked": r["liked"], "problems": r["problems"], "suggestions": r["suggestions"]}
            for i, (res, sec, diff, note) in enumerate(r["t"], 1):
                body.update({f"t{i}_result": res, f"t{i}_time": str(sec), f"t{i}_difficulty": str(diff), f"t{i}_note": note})
            for i, a in enumerate(r["sus"], 1):
                body[f"sus{i}"] = str(a)
            req = urllib.request.Request(f"{SIM}/api/survey", data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
            print("надіслано", rnd, code)


def report():
    rows = json.loads(urllib.request.urlopen(f"{SIM}/api/survey", timeout=5).read())
    by_round = {}
    for r in rows:
        by_round.setdefault(r.get("round", "v1"), {})[r["participant"]] = r      # остання відповідь учасника в раунді
    out = ["# Юзабіліті-тестування диспетчерської", "",
           DATA["note"], "",
           "Методика: 5 учасників (персони Н1-П2-А3-О4-С5 з різним досвідом), 5 типових завдань оператора / власника / адміністратора, "
           "фіксуються результат (сам / з підказкою / не виконав), час і суб'єктивна складність 1-5; після завдань - анкета SUS "
           "(10 стандартних тверджень, шкала 1-5) і відкриті питання. Анкета: http://localhost:8099/survey. "
           "Раунд v1 - інтерфейс до виправлень, v2 - після виправлень за результатами v1 (ті самі персони, тому частина покращення - "
           "ефект навчання).", "",
           "## Учасники", "", "| Код | Ім'я | Вік | Роль | Досвід з подібними панелями | Профіль |", "|---|---|---|---|---|---|"]
    for code, p in DATA["personas"].items():
        out.append(f"| {code} | {p['name']} | {p['age']} | {p['role']} | {p['experience']} | {p['profile']} |")
    summary = {}
    for rnd in sorted(by_round):
        people = by_round[rnd]
        out += ["", f"## Раунд {rnd}", "", "### Завдання", "",
                "| Завдання | Сам | З підказкою | Не виконав | Успішність | Сер. час, с | Сер. складність (1-5) |", "|---|---|---|---|---|---|---|"]
        task_stats = []
        for i, name in enumerate(TASKS, 1):
            res = [p[f"t{i}_result"] for p in people.values()]
            times = [float(p[f"t{i}_time"]) for p in people.values() if p.get(f"t{i}_time")]
            diffs = [float(p[f"t{i}_difficulty"]) for p in people.values() if p.get(f"t{i}_difficulty")]
            ok = res.count("success")
            task_stats.append((ok / len(res), statistics.mean(times)))
            out.append(f"| {name} | {ok} | {res.count('hint')} | {res.count('fail')} | {100 * ok / len(res):.0f} % | "
                       f"{statistics.mean(times):.0f} | {statistics.mean(diffs):.1f} |")
        out += ["", "### SUS", "", "| Учасник | Відповіді 1-10 | SUS | Оцінка |", "|---|---|---|---|"]
        scores = []
        for name, p in people.items():
            ans = [int(p[f"sus{i}"]) for i in range(1, 11)]
            s = sus(ans)
            scores.append(s)
            out.append(f"| {name} | {' '.join(map(str, ans))} | {s:.1f} | {grade(s)} |")
        avg = statistics.mean(scores)
        out.append(f"| **Середнє** | | **{avg:.1f}** | **{grade(avg)}** |")
        summary[rnd] = (avg, sum(x for x, _ in task_stats) / len(task_stats), sum(t for _, t in task_stats))
        out += ["", "### Спостереження і відгуки", "", "| Учасник | Завдання | Що сталося |", "|---|---|---|"]
        for name, p in people.items():
            for i in range(1, 6):
                if p.get(f"t{i}_note"):
                    out.append(f"| {name.split(' ')[0]} | Т{i} | {p[f't{i}_note']} |")
        out += ["", "| Учасник | Сподобалось | Заважало | Пропозиції |", "|---|---|---|---|"]
        for name, p in people.items():
            out.append(f"| {name.split(' ')[0]} | {p.get('liked', '')} | {p.get('problems', '')} | {p.get('suggestions', '')} |")
    if "v1" in summary and "v2" in summary:
        (s1, k1, t1), (s2, k2, t2) = summary["v1"], summary["v2"]
        out += ["", "## Порівняння v1 -> v2", "",
                "| Показник | v1 | v2 |", "|---|---|---|",
                f"| Середній SUS | {s1:.1f} ({grade(s1)}) | {s2:.1f} ({grade(s2)}) |",
                f"| Завдань виконано самостійно | {100 * k1:.0f} % | {100 * k2:.0f} % |",
                f"| Сумарний середній час на 5 завдань | {t1:.0f} с | {t2:.0f} с |"]
    (ROOT / "results").mkdir(exist_ok=True)
    (ROOT / "results" / "usability.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    print("-> results/usability.md", {k: round(v[0], 1) for k, v in summary.items()})


if __name__ == "__main__":
    if "--submit" in sys.argv:
        submit()
    report()
