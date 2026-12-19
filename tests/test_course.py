"""Отрицательные тесты по приёмам курса (пособие «Как использовать опыт работ при ревью»).

Каждый тест называет занятие, на котором приём показывали, и проверяет, что система
ведёт себя так, как там объясняли.
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from prime import external, factor, metrics, pipeline, store
from prime.external import FetchError
from prime.source import Loader
from prime.window import daily_metrics


def _revenue_alert(conn, settings, report_date):
    result = pipeline.compute(conn, settings, Loader(conn, settings), report_date,
                              use_external=False, alert_charts=False)
    return next(a for a in result.alerts if a.name == "revenue_shift")


def _mix_shift_09_06(d, row):
    # Цены прежние, вырос только средний платёж: больше дорогого тарифа (325 → 400 ₽).
    if d == date(2026, 6, 9):
        row["revenue_kop"] = row["payments_ok"] * 40_000


def test_project1_mix_shift_is_not_called_a_price_change(make_store):
    """Проект 1: при неизменных ценах растёт доля дорогого тарифа — средний платёж растёт без повышения цены."""
    conn, settings = make_store(tweak=_mix_shift_09_06)
    text = _revenue_alert(conn, settings, date(2026, 6, 10)).text
    assert "Главный фактор</b> — средний платёж" in text
    assert "изменение цен" not in text
    assert "не менялись" in text and "состава тарифов" in text


def test_project1_new_price_is_taken_from_the_tariff_reference(make_store):
    """Если цена действительно сменилась, это видно в справочнике: называем новую цену и дату."""
    conn, settings = make_store(tweak=_mix_shift_09_06)
    from prime import source
    source._write_tariffs(conn, pd.DataFrame({
        "tariff_id": [1, 2, 2], "tariff_name": ["Базовый", "Расширенный", "Расширенный"],
        "monthly_fee": [249.0, 399.0, 449.0],
        "valid_from": [date(2024, 1, 1), date(2024, 1, 1), date(2026, 6, 8)],
        "valid_to": [date(2030, 12, 31), date(2026, 6, 7), date(2030, 12, 31)],
    }))
    text = _revenue_alert(conn, settings, date(2026, 6, 10)).text
    assert "новые цены: Расширенный 449 ₽ с пн 08.06" in text
    assert "состав тарифов" in text  # цену подтверждает справочник, но состав тоже мог измениться


def test_review_step3_cancellations_are_compared_with_the_base(make_store):
    """Разбор ревью, шаг 3: рост числа отмен сравнивается с размером базы."""
    from tests.conftest import spike_22_23_aug
    conn, settings = make_store(tweak=spike_22_23_aug)
    result = pipeline.compute(conn, settings, Loader(conn, settings), date(2026, 8, 23),
                              use_external=False, alert_charts=False)
    text = next(a for a in result.alerts if a.name == "cancellations_spike").text
    line = next(s for s in text.splitlines() if s.startswith("<b>Относительно базы:</b>"))
    assert "отмены за день" in line and "активных на начало дня" in line and "обычно ~" in line


def _cbr(value: str, nominal: int, vunit: str | None) -> bytes:
    vu = f"<VunitRate>{vunit}</VunitRate>" if vunit is not None else ""
    return ('<ValCurs Date="01.05.2025"><Valute><CharCode>JPY</CharCode>'
            f"<Nominal>{nominal}</Nominal><Value>{value}</Value>{vu}</Valute></ValCurs>").encode("cp1251")


def test_hw4_rate_is_per_unit_of_currency():
    """ДЗ-4 и С10: цену делим на номинал; десятичная запятая ЦБ."""
    rows = external.parse_cbr(_cbr("60,0000", 100, None), date(2025, 5, 1), ("JPY",))
    assert rows[0][3] == 0.6


def test_hw4_vunitrate_must_agree_with_value_and_nominal():
    """ДЗ-4: VunitRate, не равный Value/Nominal, — ошибка источника, а не курс."""
    assert external.parse_cbr(_cbr("60,0000", 100, "0,6"), date(2025, 5, 1), ("JPY",))[0][3] == 0.6
    try:
        external.parse_cbr(_cbr("60,0000", 100, "60,0"), date(2025, 5, 1), ("JPY",))
    except FetchError as error:
        assert "VunitRate" in str(error)
    else:
        raise AssertionError("курс с несогласованным VunitRate принят")


def test_s10_rate_from_the_future_is_rejected():
    """С10: курс с датой позже запрошенной нарушает историческую границу."""
    try:
        external.parse_cbr(_cbr("60,0000", 100, None), date(2025, 4, 30), ("JPY",))
    except FetchError:
        return
    raise AssertionError("курс из будущего принят")


def test_hw1_equal_channel_changes_have_a_fixed_order():
    """ДЗ-1: при равных суммах порядок определён (по названию канала), а не случаен."""
    first, report_day = date(2026, 6, 1), date(2026, 6, 14)
    days = [first + timedelta(days=i) for i in range(14)]
    rows = [{"day": d, "channel": ch, "revenue_kop": 200 if d > report_day - timedelta(days=7) else 100}
            for d in days for ch in ("б", "в", "а")]
    w = SimpleNamespace(day=report_day, channels=pd.DataFrame(rows),
                        week=lambda end: [end - timedelta(days=i) for i in range(6, -1, -1)])
    out = factor.week_channels(w)
    assert list(out["delta"]) == [7.0, 7.0, 7.0]
    assert list(out["channel"]) == ["а", "б", "в"]


# ---------------------------------------------------------------- С5: отток из базы на начало периода
# Отчёт 10.06 → неделя 03.06–09.06, база — активные на конец 02.06. Числа синтетические.

REPORT = date(2026, 6, 10)
# Столбцы кэша со сроком жизни отмен (часть схемы, поэтому перечислены в тесте явно).
AGE_COLUMNS = ["ends_invalid", *(f"ends_age{k}" for k in range(7))]
WEEK = [date(2026, 6, 3) + timedelta(days=i) for i in range(7)]


def _ages_in_week(d, row):
    if d == WEEK[0]:
        row["ends_age1"] = 30      # j = 0: оформлена накануне периода — из базы
    if d == WEEK[-1]:
        row["ends_age3"] = 40      # j = 6: оформлена внутри периода — не из базы
        row["ends_age6"] = 5       # j = 6: оформлена в первый день периода — не из базы


def _rows(conn, settings, report_date=REPORT):
    result = pipeline.compute(conn, settings, Loader(conn, settings), report_date,
                              use_external=False, alert_charts=False)
    return result, {(r["period"], r["metric"]): r for r in result.rows}


def test_s5_week_churn_counts_only_the_opening_base(make_store):
    """С5: числитель — отмены тех, кто был активен на начало недели; новые подписки недели не входят."""
    conn, settings = make_store(tweak=_ages_in_week)
    result, rows = _rows(conn, settings)
    facts = result.window.facts
    ended = facts.loc[WEEK, "subs_ended"].sum()
    base = facts.at[date(2026, 6, 2), "active_end"]
    assert rows[("week", "churn")]["value"] == pytest.approx((ended - 45) / base)
    assert rows[("week", "subs_ended")]["value"] == ended          # все отмены — отдельная метрика нагрузки
    assert "Отток: " in result.summary and "не рассчитан" not in result.summary


def test_s5_day_churn_excludes_same_day_and_invalid_cancellations():
    """С5 для дня: отмена в день оформления и отмена раньше оформления не из базы на начало дня."""
    days = [date(2026, 6, 1), date(2026, 6, 2)]
    facts = pd.DataFrame({"revenue_kop": 1, "payments_ok": 1, "payments_failed": 0, "payments_total": 1,
                          "subs_started": 0, "subs_ended": [10, 100], "active_end": [1000, 900],
                          "ends_invalid": [0, 3], "ends_age0": [0, 7], "ends_age1": [0, 20],
                          **{f"ends_age{k}": 0 for k in range(2, 7)}}, index=days)
    churn = daily_metrics(facts)["churn"]
    assert churn[days[1]] == pytest.approx((100 - 7 - 3) / 1000)   # возраст 1 — из базы, остаётся


def test_s5_unknown_ages_are_not_replaced_with_zeros(make_store):
    """Старый кэш без срока жизни отмен: отток не считается и отчёт говорит почему."""
    conn, settings = make_store()
    with store.transaction(conn):
        conn.execute("update daily_facts set ends_age0 = null where day = ?", (WEEK[2].isoformat(),))
    result, rows = _rows(conn, settings)
    assert pd.isna(rows[("week", "churn")]["value"])
    assert "Отток: не рассчитан — в кэше нет срока жизни отмен" in result.summary
    assert not pd.isna(rows[("week", "subs_ended")]["value"])       # остальные метрики на месте


def test_s5_base_from_an_unreliable_day_is_not_used(make_store):
    """Окно без надёжной базы: день перед периодом не прошёл проверки — отток не определён."""
    def partial_base_day(d, row):
        if d == date(2026, 6, 2):
            row["payments_total"] //= 2
            row["payments_ok"] //= 2
            row["revenue_kop"] //= 2
    conn, settings = make_store(tweak=partial_base_day)
    result, rows = _rows(conn, settings)
    assert not result.window.reliable(date(2026, 6, 2))
    value, reason = metrics.cohort_churn(result.window, WEEK)
    assert pd.isna(value) and "02.06" in reason and "не прошедшего проверки" in reason
    assert pd.isna(rows[("week", "churn")]["value"])


def test_s5_migration_adds_unknown_ages_to_an_old_store(tmp_path):
    """Миграция кэша: старая таблица получает столбцы срока жизни отмен со значением NULL, а не 0."""
    import sqlite3
    path = tmp_path / "old.sqlite"
    from prime import source
    from tests.conftest import synthetic_frames
    conn = store.connect(path)
    day = date(2026, 6, 1)
    source._write_range(conn, *synthetic_frames(day, day), day, day)
    ended = conn.execute("select subs_ended from daily_facts").fetchone()[0]
    with store.transaction(conn):
        for column in AGE_COLUMNS:
            conn.execute(f"alter table daily_facts drop column {column}")
    conn.close()
    assert not {c for (_, c, *_) in sqlite3.connect(path).execute("pragma table_info(daily_facts)")} & set(AGE_COLUMNS)
    conn = store.connect(path)
    row = conn.execute(f"select subs_ended, {', '.join(AGE_COLUMNS)} from daily_facts").fetchone()
    conn.close()
    assert row[0] == ended and all(v is None for v in row[1:])


def test_s5_cancellation_alert_still_counts_every_cancellation(make_store):
    """Алерт нагрузки — по всем отменам: всплеск из новых подписок тоже виден, порог не меняется."""
    from tests.conftest import spike_22_23_aug

    def same_day_spike(d, row):
        spike_22_23_aug(d, row)
        if d == date(2026, 8, 22):
            row["ends_age0"] = row["subs_ended"]          # все отмены — в день оформления
    conn, settings = make_store(tweak=same_day_spike)
    result = pipeline.compute(conn, settings, Loader(conn, settings), date(2026, 8, 23),
                              use_external=False, alert_charts=False)
    alert = next(a for a in result.alerts if a.name == "cancellations_spike")
    base = result.window.value("active_end", date(2026, 8, 21))
    share = f"{14_000 / base * 100:.2f}".replace(".", ",")
    assert share in alert.text
