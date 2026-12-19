"""MCC по двум независимым источникам: справочник стандарта и сервис операции в самой базе.

Источник 1 — справочник (`mcc_reference.csv`): код допустим, только если он есть и в официальном
списке ISO 18245, и в списках платёжных систем (Visa, Mastercard). Кода нет ни в одном списке —
значение недопустимо как MCC. Что стояло на его месте, справочник не говорит.

Источник 2 — учебная база: `transactions.service_id → services`. Он независим от справочника
и нужен для случая, который справочник не видит: допустимый код вместо другого допустимого.

Критерий без придуманного соответствия «категория → код». Недопустимые коды задают фон
перемаркировки: с какой частотой операция сервиса получает чужой код. Ожидаемый фон одного
кода в сервисе — λ = q · N_s, где q — частота одного недопустимого кода на операцию в именованных
сервисах, N_s — операций сервиса. Допустимый код на уровне этого фона похож на подмену «кое-где».
Код намного выше фона — код сервиса. Промежуточный уровень — «проверить строки».
Перемаркированная операция сохраняет чек своего сервиса, поэтому чек сравнивается отдельно.

Операции без сервиса (`service_id` пуст) — не сервис: согласованность кода с сервисом для них
проверить нельзя. Они выводятся отдельной группой, в фон и в критерий не входят.

Запуск (только стандартная библиотека):
    python3 -I analysis/mcc_crosscheck.py analysis/mcc_reference.csv <выгрузка>.csv [<по месяцам>.csv]

Выгрузка — результат первого запроса из README (раздел «Проверка замены допустимого кода»):
service_id, service_name, category, mcc_code, operations, successful, amount_ok. Помесячная —
второго: service_id, mcc_code, month, operations. Подозрительные значения сценарий не исправляет.
"""

from __future__ import annotations

import csv
import math
import sys
from collections import defaultdict

NOISE_MAX = 3.0      # не больше 3 фонов — на уровне перемаркировки
NATIVE_MIN = 30.0    # от 30 фонов — код сервиса
NO_SERVICE = ""      # ключ группы операций без сервиса


def poisson_upper(lam: float, z: float = 3.0) -> float:
    """Верхняя граница числа операций, совместимая с фоном λ (нормальное приближение, z = 3)."""
    return lam + z * math.sqrt(lam) + 1


def chi2_sf(x: float, k: int) -> float:
    """P(χ²_k ≥ x), приближение Уилсона — Хилферти (достаточно для k ≥ 3)."""
    z = ((x / k) ** (1 / 3) - (1 - 2 / (9 * k))) / math.sqrt(2 / (9 * k))
    return 0.5 * math.erfc(z / math.sqrt(2))


def load_reference(path: str) -> dict[int, bool]:
    with open(path, encoding="utf-8") as f:
        return {int(r["mcc"]): all(r[k] == "1" for k in ("iso18245", "visa", "mastercard"))
                for r in csv.DictReader(f)}


def load_cross(path: str) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append({
                "service": r["service_id"] or NO_SERVICE,
                "name": r.get("service_name") or "",
                "category": r.get("category") or "",
                "mcc": int(r["mcc_code"]) if r["mcc_code"] not in ("", None) else None,
                "ops": int(r["operations"]),
                "ok": int(r.get("successful") or 0),
                "amount": float(r.get("amount_ok") or 0),
            })
    return rows


def _check(ok: int, amount: float) -> float:
    return amount / ok if ok else float("nan")


def analyse(reference: dict[int, bool], rows: list[dict]) -> dict:
    total = sum(r["ops"] for r in rows)
    empty = sum(r["ops"] for r in rows if r["mcc"] is None)
    codes = {r["mcc"] for r in rows if r["mcc"] is not None}
    unknown = sorted(c for c in codes if c not in reference)          # нет даже в таблице справочника
    invalid = sorted(c for c in codes if c in reference and not reference[c])
    valid = sorted(c for c in codes if reference.get(c))
    noise_codes = set(invalid + unknown)

    groups: dict[str, dict] = defaultdict(lambda: {"ops": 0, "codes": {}, "noise": [0, 0, 0.0]})
    for r in rows:
        g = groups[r["service"]]
        g["ops"] += r["ops"]
        g["name"], g["category"] = r["name"], r["category"]
        if r["mcc"] in noise_codes:
            g["noise"][0] += r["ops"]; g["noise"][1] += r["ok"]; g["noise"][2] += r["amount"]
        elif r["mcc"] is not None:
            g["codes"][r["mcc"]] = r
    named = {sid: g for sid, g in groups.items() if sid != NO_SERVICE}
    named_ops = sum(g["ops"] for g in named.values())
    named_noise = sum(g["noise"][0] for g in named.values())
    q = named_noise / named_ops / len(noise_codes) if noise_codes and named_ops else 0.0

    cells, native = [], defaultdict(list)
    for sid, g in sorted(named.items(), key=lambda x: int(x[0]) if x[0].isdigit() else x[0]):
        lam = q * g["ops"]
        own_ok = sum(r["ok"] for r in g["codes"].values())
        own_amount = sum(r["amount"] for r in g["codes"].values())
        for code, r in sorted(g["codes"].items()):
            ratio = r["ops"] / lam if lam else math.inf
            if r["ops"] <= max(NOISE_MAX * lam, poisson_upper(lam)):
                verdict = "на уровне фона — вероятно, лишний код в этом сервисе"
            elif ratio >= NATIVE_MIN:
                verdict = "код сервиса"
                native[code].append(sid)
            else:
                verdict = "выше фона, но мало — проверить строки"
            cells.append((sid, g["name"], g["category"], code, r["ops"], lam, ratio,
                          _check(r["ok"], r["amount"]), verdict))
        g["service_check"] = _check(own_ok, own_amount)
        g["noise_check"] = _check(g["noise"][1], g["noise"][2])
    # Недопустимые коды по именованным сервисам: согласуется ли число с объёмом сервиса.
    spread = []
    for code in sorted(noise_codes):
        observed = {sid: sum(r["ops"] for r in rows if r["service"] == sid and r["mcc"] == code) for sid in named}
        n = sum(observed.values())
        chi2 = sum((observed[sid] - n * g["ops"] / named_ops) ** 2 / (n * g["ops"] / named_ops)
                   for sid, g in named.items() if n and g["ops"])
        df = max(len(named) - 1, 1)
        spread.append((code, n, chi2, df, chi2_sf(chi2, df) if n else float("nan")))
    # Один и тот же допустимый код в сервисе и без сервиса: совпадает ли чек.
    two_profiles = []
    loose = groups.get(NO_SERVICE)
    if loose:
        for code, r in sorted(loose["codes"].items()):
            inside = [(sid, c) for sid, g in named.items() for k, c in g["codes"].items() if k == code]
            if inside:
                ok = sum(c["ok"] for _, c in inside); amount = sum(c["amount"] for _, c in inside)
                two_profiles.append((code, _check(ok, amount), _check(r["ok"], r["amount"])))
    return {"total": total, "empty": empty, "unknown": unknown, "invalid": invalid, "valid": valid,
            "q": q, "cells": cells, "native": dict(native), "spread": spread, "named": named,
            "loose": loose, "two_profiles": two_profiles,
            "never_native": [c for c in valid if c not in native]}


def onset(month_path: str, cells: list[tuple]) -> list[tuple]:
    """Коды сервиса (именованные сервисы), которые появились позже первого месяца этого сервиса."""
    service_codes = {(c[0], str(c[3])) for c in cells if c[-1] == "код сервиса"}
    first_service, first_pair = {}, {}
    with open(month_path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            sid = r["service_id"]
            if not sid or not int(r["operations"]):
                continue
            month = r["month"][:7]
            first_service[sid] = min(first_service.get(sid, month), month)
            key = (sid, r["mcc_code"])
            if key in service_codes:
                first_pair[key] = min(first_pair.get(key, month), month)
    return sorted((sid, code, m, first_service[sid]) for (sid, code), m in first_pair.items()
                  if m > first_service[sid])


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    res = analyse(load_reference(argv[1]), load_cross(argv[2]))
    loose = res["loose"]
    print(f"Операций {res['total']}; пустой MCC: {res['empty']}; "
          f"без сервиса: {loose['ops'] if loose else 0} ({(loose['ops'] if loose else 0) / res['total']:.2%})")
    print(f"Источник 1 (справочник): допустимых кодов {len(res['valid'])}, недопустимых {res['invalid']}, "
          f"вне таблицы справочника {res['unknown']}")
    print(f"Фон перемаркировки в именованных сервисах: {res['q'] * 1e5:.1f} операций на 100 тыс. на один код")
    print("Недопустимые коды по именованным сервисам (χ² к распределению пропорционально объёму; "
          "согласие не доказывает случайность замены):")
    for code, n, chi2, df, p in res["spread"]:
        print(f"  {code}: {n} операций, χ² = {chi2:.1f} при {df} ст. св., p ≈ {p:.2f}")
    print("Источник 2 (сервис операции). Коды сервисов:")
    for sid, name, category, code, ops, lam, ratio, check, verdict in res["cells"]:
        if verdict == "код сервиса":
            print(f"  сервис {sid} {name} ({category}): {code} — {ops} операций, чек {check:.0f} ₽")
    print("Допустимые коды не на своём месте в именованных сервисах:")
    odd = [c for c in res["cells"] if c[-1] != "код сервиса"]
    for sid, name, category, code, ops, lam, ratio, check, verdict in odd:
        print(f"  сервис {sid} {name}: {code} — {ops} операций при фоне {lam:.1f}; чек {check:.0f} ₽; {verdict}")
    if not odd:
        print("  нет")
    print("Недопустимые коды внутри сервиса: доля и чек против чека кода сервиса")
    for sid, g in sorted(res["named"].items(), key=lambda x: int(x[0]) if x[0].isdigit() else x[0]):
        print(f"  сервис {sid} {g['name']}: {g['noise'][0]} операций ({g['noise'][0] / g['ops'] * 1e5:.1f} на 100 тыс.), "
              f"чек {g['noise_check']:.0f} ₽ против {g['service_check']:.0f} ₽ ({g['noise_check'] / g['service_check']:.2f})")
    if loose:
        print("Операции без сервиса — проверка согласованности с сервисом невозможна:")
        for code, r in sorted(loose["codes"].items(), key=lambda x: -x[1]["ops"]):
            print(f"  {code}: {r['ops']} операций, чек {_check(r['ok'], r['amount']):.0f} ₽")
        print(f"  недопустимых: {loose['noise'][0]} ({loose['noise'][0] / loose['ops'] * 1e5:.1f} на 100 тыс.), "
              f"чек {_check(loose['noise'][1], loose['noise'][2]):.0f} ₽")
        for code, inside, outside in res["two_profiles"]:
            print(f"  {code} встречается и в сервисах, и без сервиса: чек {inside:.0f} ₽ и {outside:.0f} ₽")
    print("Допустимые коды, которые ни в одном именованном сервисе не код сервиса:", res["never_native"] or "нет")
    if len(argv) > 3:
        print("Коды сервиса, появившиеся позже начала сервиса:", onset(argv[3], res["cells"]) or "нет")
    print("Вывод — кандидаты на проверку строк, а не доказательство. Значения не исправлялись.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
