"""Тесты ядра без учебной базы: синтетические факты в окне."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date, timedelta

import pandas as pd
import pytest

from prime import anomalies, checks, factor, pipeline, store
from prime.config import load_settings
from prime.external import ExternalContext
from prime.log import HideSecrets
from prime.source import FACT_COLUMNS, calendar
from prime.window import Window

DAY = date(2026, 6, 9)  # вторник


@pytest.fixture(autouse=True)
def isolate_local_profile(monkeypatch):
    from contextlib import nullcontext
    from prime import route
    monkeypatch.setattr(route, "local_route", lambda root: nullcontext())


def make_window(days: int = 60, tweak=None, report_date: date = DAY + timedelta(days=1)) -> Window:
    settings = load_settings()
    first = report_date - timedelta(days=days)
    rows = []
    active = 150_000
    for d in calendar(first, report_date - timedelta(days=1)):
        weekend = d.weekday() >= 5
        row = dict(
            payments_total=6000 + (d.day % 5) * 10, payments_ok=5800 + (d.day % 5) * 10, payments_failed=150,
            payments_refunded=50, revenue_kop=(5800 + (d.day % 5) * 10) * 32_500,
            bad_amount=0, bad_status=0, orphan_payments=0, dup_charges=10,
            subs_started=360 + d.day % 7, subs_ended=(360 if weekend else 200) + d.day % 5,
            tx_count=14000, unknown_mcc=0, tx_ok_kop=10**9, usage_count=15000, usage_bad=30, tickets=330,
        )
        if tweak:
            tweak(d, row)
        active += row["subs_started"] - row["subs_ended"]
        row["active_end"] = active
        rows.append({"day": d, **row})
    facts = pd.DataFrame(rows).set_index("day")[FACT_COLUMNS].astype("float64")
    channels = pd.DataFrame([
        {"day": d, "channel": "organic", "payments_ok": r["payments_ok"], "revenue_kop": r["revenue_kop"],
         "subs_started": r["subs_started"], "subs_ended": r["subs_ended"], "active_end": r["active_end"]}
        for d, r in facts.iterrows()
    ])
    tariffs = pd.DataFrame({"tariff_id": [1], "tariff_name": ["Базовый"], "monthly_fee": [249.0],
                            "valid_from": [date(2024, 1, 1)], "valid_to": [date(2030, 12, 31)]})
    return Window(settings, report_date, facts, channels, tariffs)


def test_factor_effects_sum_to_change():
    w = make_window()
    wf = factor.week_abc(w)
    assert sum(v for _, v in wf.steps) == pytest.approx(wf.total_change, abs=1e-6)
    day = factor.day_pq(w)
    assert sum(v for _, v in day.steps) == pytest.approx(day.total_change, abs=1e-6)


def test_normal_day_has_no_alerts():
    w = make_window()
    results = checks.run_checks(w, w.day)
    assert all(c.status in ("ok", "skip") for c in results), results
    assert not any(e.fired for e in anomalies.evaluate_all(w))


def test_missing_day_is_data_problem_not_revenue_drop():
    def tweak(d, row):
        if d == DAY:
            for col in ("payments_total", "payments_ok", "payments_failed", "payments_refunded", "revenue_kop",
                        "tx_count", "usage_count", "usage_bad", "dup_charges"):
                row[col] = 0
    w = make_window(tweak=tweak)
    results = {c.name: c for c in checks.run_checks(w, w.day)}
    assert results["calendar"].status == "fail"
    assert not w.reliable(w.day)
    evaluations = anomalies.evaluate_all(w)
    assert all(e.status == "skipped" for e in evaluations)  # бизнес-правила не запускались
    alerts = anomalies.data_alerts(w, list(results.values()))
    assert [a.name for a in alerts] == ["calendar"]


def test_partial_day_fails_volume():
    def tweak(d, row):
        if d == DAY:
            row["payments_total"] //= 2
            row["payments_ok"] //= 2
            row["revenue_kop"] //= 2
    w = make_window(tweak=tweak)
    volume = checks.check_volume(w, w.day)
    assert volume.status == "fail"
    assert not w.reliable(w.day)


def test_cancellation_spike_is_one_incident():
    spike = {DAY - timedelta(days=1), DAY}

    def tweak(d, row):
        if d in spike:
            row["subs_ended"] = 14_000

    rule = next(r for r in load_settings().rules if r.name == "cancellations_spike")
    first = make_window(tweak=tweak, report_date=DAY)  # день 1 инцидента
    second = make_window(tweak=tweak)                  # день 2 инцидента
    k1 = anomalies.business_alerts(first, [anomalies.evaluate(first, rule, first.day)], ExternalContext())
    k2 = anomalies.business_alerts(second, [anomalies.evaluate(second, rule, second.day)], ExternalContext())
    assert k1 and k2
    assert k1[0].key == k2[0].key  # один ключ — одно сообщение
    assert k1[0].is_new and not k2[0].is_new


def test_threshold_has_relative_floor():
    rule = next(r for r in load_settings().rules if r.name == "revenue_shift")
    flat = replace(rule, k=6.0, min_rel=0.10)

    def tweak(d, row):
        row["revenue_kop"] = 5800 * 32_500  # абсолютно ровный ряд: MAD = 0
        if d == DAY:
            row["revenue_kop"] = int(5800 * 32_500 * 1.05)
    w = make_window(tweak=tweak)
    assert not anomalies.evaluate(w, flat, w.day).fired  # +5 % — не тревога, хотя MAD = 0


def test_save_twice_does_not_duplicate(tmp_path, monkeypatch):
    monkeypatch.setenv("PRIME_DB_PATH", str(tmp_path / "t.sqlite"))
    settings = load_settings()
    conn = store.connect(settings.db_path)
    w = make_window()
    results = checks.run_checks(w, w.day)
    from prime import metrics, report
    rows = metrics.build(w)
    for r in rows:
        r["reliable"] = True
    wf = factor.week_abc(w)
    ctx = ExternalContext()
    evaluations = anomalies.evaluate_all(w)
    summary = report.summary(w, rows, results, wf, True, ctx, [])
    result = pipeline.DayResult(w, results, rows, evaluations, [], True, wf, factor.week_channels(w), ctx,
                                summary, "", None)
    for _ in range(2):
        pipeline.save(conn, result, "report", enqueue=True, telegram_on=False, mark_replay=True)
    counts = {t: conn.execute(f"select count(*) from {t}").fetchone()[0]
              for t in ("reports", "report_metrics", "report_checks", "outbox")}
    assert counts == {"reports": 1, "report_metrics": 16, "report_checks": 7, "outbox": 1}


    # Локальная сводка не должна мешать первой реальной доставке.
    pipeline.save(conn, result, "report", enqueue=True, telegram_on=True, mark_replay=False)
    assert conn.execute("select status from outbox").fetchone()[0] == "pending"
    conn.execute("update outbox set status='sent'")
    pipeline.save(conn, result, "report", enqueue=True, telegram_on=True, mark_replay=False)
    assert conn.execute("select status from outbox").fetchone()[0] == "sent"
    conn.close()


def test_crash_leaves_nothing_written(tmp_path, monkeypatch):
    monkeypatch.setenv("PRIME_DB_PATH", str(tmp_path / "t.sqlite"))
    settings = load_settings()
    conn = store.connect(settings.db_path)
    w = make_window()
    from prime import metrics, report
    rows = metrics.build(w)
    for r in rows:
        r["reliable"] = True
    wf = factor.week_abc(w)
    ctx = ExternalContext()
    result = pipeline.DayResult(w, checks.run_checks(w, w.day), rows, anomalies.evaluate_all(w), [], True, wf,
                                factor.week_channels(w), ctx, "текст", "", None)
    with pytest.raises(RuntimeError):
        pipeline.save(conn, result, "replay", enqueue=True, telegram_on=False, mark_replay=True, crash=True)
    assert conn.execute("select count(*) from reports").fetchone()[0] == 0
    assert store.last_done(conn) is None


def test_secrets_are_masked_in_log(caplog):
    record = logging.LogRecord("x", logging.ERROR, "", 0, "url https://api.telegram.org/bot123:SECRET/send", None, None)
    HideSecrets(["123:SECRET"]).filter(record)
    assert "SECRET" not in record.getMessage()


def test_reset_replay_keeps_backup_and_other_dates(tmp_path):
    conn = store.connect(tmp_path / "t.sqlite")
    with store.transaction(conn):
        store.set_state(conn, "replay_last_done", "2026-08-20")
        for key, d in (("summary:2026-08-20", "2026-08-20"), ("summary:2026-03-02", "2026-03-02")):
            conn.execute("insert into outbox (key, report_date, kind, text, status, created_at) "
                         "values (?, ?, 'summary', 'т', 'sent', 'x')", (key, d))
    copy = store.backup(conn, tmp_path / "backups")
    removed = store.reset_replay(conn, date(2026, 8, 17), date(2026, 8, 31))
    assert removed == 1 and store.last_done(conn) is None
    assert [r[0] for r in conn.execute("select key from outbox")] == ["summary:2026-03-02"]
    import sqlite3
    old = sqlite3.connect(copy)
    assert old.execute("select value from state").fetchone()[0] == "2026-08-20"
    old.close()


def test_markup_escapes_data_and_strips_for_console():
    from prime.markup import bold, plain, table
    text = bold("канал <a&b>") + "\n" + table([("Выручка", "1 ₽", "+1%"), ("Отмены", "13 967", "×55")])
    assert "<a&b>" not in text and "&lt;a&amp;b&gt;" in text   # данные не ломают разметку
    lines = plain(text).splitlines()
    assert lines[0] == "канал <a&b>"                             # в консоли — исходный текст
    assert len({len(line) for line in lines[1:]}) == 1           # колонки выровнены


def test_alert_chart_marks_fired_days(tmp_path):
    from prime import charts

    def tweak(d, row):
        if d == DAY:
            row["subs_ended"] = 14_000

    w = make_window(tweak=tweak)
    rule = next(r for r in load_settings().rules if r.name == "cancellations_spike")
    history = anomalies.history(w, rule, w.day)
    assert len(history) == 35 and history[-1].day == w.day
    assert [e.day for e in history if e.fired] == [DAY]   # красная точка только в день всплеска
    path = charts.save_alert(history, rule.title, rule.metric, DAY, tmp_path / "alert.png")
    assert path.stat().st_size > 10_000


def test_verify_marks_mismatch():
    from prime.verify import Line, render
    lines = [Line("Выручка за день, ₽", 100.0, 100.004, 0.01), Line("Активных на конец дня", 10, 11)]
    assert lines[0].ok and not lines[1].ok
    assert "расхождений 1" in render(DAY + timedelta(days=1), lines)


def test_moex_cooldown_and_cache(tmp_path, monkeypatch):
    from prime import external
    from prime.fetch import FetchError
    settings = load_settings()
    conn = store.connect(tmp_path / "t.sqlite")
    calls = []

    def down(*args):
        calls.append(args)
        raise FetchError("ReadTimeout", attempts=3)

    monkeypatch.setattr(external, "fetch_moex", down)
    day = date(2026, 6, 9)
    for _ in range(2):
        with pytest.raises(FetchError):
            external.ensure_moex(conn, settings, day)
    assert len(calls) == 1                        # второй раз в сеть не пошли: пауза 30 минут
    with store.transaction(conn):                 # в хранилище есть закрытия — сеть не нужна вовсе
        conn.executemany("insert into index_history values (?, ?, ?)",
                         [(settings.moex_index, d.isoformat(), 2700.0) for d in (day, day - timedelta(days=7))])
    external.ensure_moex(conn, settings, day)
    assert len(calls) == 1


def test_unknown_mcc_is_visible_without_revenue_alert():
    from prime import metrics, report

    def tweak(d, row):
        if d == DAY:
            row["unknown_mcc"] = 7

    w = make_window(tweak=tweak)
    results = checks.run_checks(w, DAY)
    check = checks.check_mcc(w, DAY)
    assert check.status == "warn" and "7 из 14000" in check.value
    assert w.reliable(DAY) and not anomalies.data_alerts(w, results)
    msg = report.summary(w, metrics.build(w), results, factor.week_abc(w), True,
                         ExternalContext(), [])
    assert "Неизвестные MCC: 7 из 14000" in msg
    w.facts.at[DAY, "unknown_mcc"] = float("nan")
    assert checks.check_mcc(w, DAY).status == checks.SKIP
    w.facts.at[DAY, "tx_count"] = 0
    assert checks.check_mcc(w, DAY).status == checks.SKIP


def test_mcc_old_cache_updates_only_matching_counts(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import nullcontext
    from unittest.mock import Mock
    from prime import source

    path = tmp_path / "old.sqlite"
    old = sqlite3.connect(path)
    old.execute("create table daily_facts (day text primary key, tx_count integer)")
    old.executemany("insert into daily_facts values (?, ?)", [("2026-06-08", 99), ("2026-06-09", 100)])
    old.commit()
    old.close()
    conn = store.connect(path)
    loader = source.Loader(conn, load_settings())
    monkeypatch.setattr(loader, "_refresh_ages", lambda *a: None, raising=False)  # срок жизни отмен — свой тест
    loader._engine = Mock()
    loader._engine.connect.return_value = nullcontext()
    frame = pd.DataFrame([dict(day=DAY, tx_count=100, unknown_mcc=1),
                          dict(day=DAY - timedelta(days=1), tx_count=98, unknown_mcc=2)])
    monkeypatch.setattr(source, "_frame", lambda *args: frame)
    loader.ensure_facts(DAY - timedelta(days=1), DAY)
    assert [tuple(r) for r in conn.execute("select tx_count, unknown_mcc from daily_facts order by day")] == [
        (99, None), (100, 1)]
    loader.ensure_facts(DAY, DAY)
    loader._engine.connect.assert_called_once()
    conn.close()


def test_only_moex_uses_local_proxy(monkeypatch):
    from unittest.mock import Mock
    from prime import external, fetch

    proxy = "http://127.0.0.1:18080"
    monkeypatch.setenv("MOEX_PROXY", proxy)
    monkeypatch.delenv("MOEX_URL", raising=False)
    direct = Mock(return_value=Mock(ok=True, content=b"direct"))
    monkeypatch.setattr(fetch.requests, "get", direct)
    pages = [b'{"history":{"data":[["2026-06-09",2600]]}}', b'{"history":{"data":[]}}']
    routed = Mock(side_effect=[Mock(ok=True, is_redirect=False, content=p) for p in pages])
    monkeypatch.setattr(fetch.requests.Session, "get", routed)
    assert external.fetch_moex("IMOEX", DAY, DAY) == [("IMOEX", DAY.isoformat(), 2600.0)]
    assert routed.call_count == 2
    for call in routed.call_args_list:
        assert call.kwargs["proxies"] == {"https": proxy}
        assert not call.kwargs["allow_redirects"]
    direct.assert_not_called()
    assert fetch.get(external.CBR_URL) == b"direct"
    assert "proxies" not in direct.call_args.kwargs
    monkeypatch.setenv("MOEX_PROXY", "http://example.org:8080")
    with pytest.raises(fetch.FetchError):
        external.fetch_moex("IMOEX", DAY, DAY)
    direct.assert_called_once()


def test_moex_proxy_failure_never_goes_direct(monkeypatch):
    from unittest.mock import Mock
    from prime import external, fetch

    monkeypatch.setenv("MOEX_PROXY", "http://127.0.0.1:18080")
    monkeypatch.delenv("MOEX_URL", raising=False)
    direct = Mock()
    monkeypatch.setattr(fetch.requests, "get", direct)
    monkeypatch.setattr(fetch.time, "sleep", lambda _: None)
    routed = Mock(side_effect=fetch.requests.exceptions.ProxyError("private_detail"))
    monkeypatch.setattr(fetch.requests.Session, "get", routed)
    with pytest.raises(fetch.FetchError) as exc:
        external.fetch_moex("IMOEX", DAY, DAY)
    assert "private_detail" not in exc.value.reason
    assert routed.call_count == fetch.ATTEMPTS
    direct.assert_not_called()


def test_moex_archive_import_without_network_keeps_holidays_unconfirmed(tmp_path, monkeypatch):
    # Аудит, D5: архив без строки за будний день не доказывает праздник. Раньше ensure_moex
    # считал такой день покрытым архивом и в сеть не шёл; теперь пробел остаётся неподтверждённым.
    from prime import external
    from prime.fetch import FetchError

    s = replace(load_settings(), first_day=date(2026, 1, 1), last_report_date=date(2026, 1, 6))
    archive = tmp_path / "market.csv"
    header = "SECID,TRADEDATE,CLOSE\n"
    body = "IMOEX,2025-12-25,100\nIMOEX,2025-12-30,110\nIMOEX,2026-01-05,120\n"
    archive.write_text(header + body, encoding="utf-8")
    conn = store.connect(tmp_path / "test.sqlite")
    monkeypatch.setattr(external, "get", lambda *a, **k: pytest.fail("Импорт архива не должен ходить в сеть"))
    for _ in range(2):
        assert external.import_moex(conn, s, archive) == 3
    assert conn.execute("select count(*) from index_history").fetchone()[0] == 3
    assert external.weekday_gaps(conn, "IMOEX", date(2025, 12, 31), date(2026, 1, 4)) == [
        date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 2)]

    def unavailable(*args, **kwargs):
        raise FetchError("нет ответа", attempts=3)

    monkeypatch.setattr(external, "get", unavailable)
    monkeypatch.delenv("MOEX_PROXY", raising=False)
    with pytest.raises(FetchError):
        external.ensure_moex(conn, s, date(2026, 1, 4))
    assert external.index_close(conn, "IMOEX", date(2026, 1, 4)) == (date(2025, 12, 30), 110)
    for broken in (body.replace("110", "nan"), body.replace("110", "0"), body[:21],
                   body.replace("2025-12-30", "2025-12-25"), body.replace("IMOEX", "OTHER")):
        archive.write_text(header + broken, encoding="utf-8")
        with pytest.raises(ValueError):
            external.import_moex(conn, s, archive)
    assert conn.execute("select sum(close) from index_history").fetchone()[0] == 330
    conn.close()


def test_both_sources_down_still_save_day(tmp_path, monkeypatch):
    from prime import external
    from prime.fetch import FetchError

    def unavailable(*args, **kwargs):
        raise FetchError("нет ответа", attempts=3)

    monkeypatch.setattr(external, "get", unavailable)
    monkeypatch.delenv("MOEX_PROXY", raising=False)
    s = replace(load_settings(), external_enabled=True)
    conn = store.connect(tmp_path / "test.sqlite")
    ctx = external.context(conn, s, DAY)
    assert len(ctx.errors) == 2
    w = make_window()
    result = pipeline.DayResult(w, checks.run_checks(w, DAY), [], [], [], True,
                                factor.week_abc(w), factor.week_channels(w), ctx, "тест", "", None)
    for _ in range(2):
        pipeline.save(conn, result, "replay", enqueue=True, telegram_on=False, mark_replay=True)
    assert store.last_done(conn) == w.report_date
    assert conn.execute("select count(*) from outbox").fetchone()[0] == 1
    note = conn.execute("select note from report_external where item='error'").fetchone()[0]
    assert all(error in note for error in ctx.errors)
    conn.close()


def test_week_comparison_needs_previous_week():
    def tweak(day, row):
        if day == DAY - timedelta(days=9):
            row["tx_count"] = 0

    w = make_window(tweak=tweak)
    assert w.reliable(DAY)
    assert not checks.week_is_reliable(w, DAY)
    first = make_window(days=1)
    assert not checks.week_is_reliable(first, DAY)
    assert factor.week_abc(first).base == 0


def test_refresh_window_rolls_back_all_tables(tmp_path, monkeypatch):
    from prime import source
    from unittest.mock import Mock

    w = make_window(days=2)
    conn = store.connect(tmp_path / "cache.sqlite")
    loader = source.Loader(conn, w.settings)
    loader._engine = Mock()
    first = DAY - timedelta(days=1)
    daily = w.facts.reset_index()
    monkeypatch.setattr(source, "load_range", lambda *args: (daily, w.channels))
    monkeypatch.setattr(source, "load_tariffs", lambda *args: w.tariffs)
    loader.refresh_window(first, DAY)
    previous = conn.execute("select sum(revenue_kop) from daily_facts").fetchone()[0]
    daily["revenue_kop"] = 0
    monkeypatch.setattr(source, "load_tariffs", lambda *args: pd.concat([w.tariffs, w.tariffs]))
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        loader.refresh_window(first, DAY)
    assert conn.execute("select sum(revenue_kop) from daily_facts").fetchone()[0] == previous > 0
    assert conn.execute("select count(*) from tariffs").fetchone()[0] == 1
    conn.close()


def test_cbr_rejects_future_rate():
    from prime import external, fetch

    with pytest.raises(fetch.FetchError, match="будущую"):
        external.parse_cbr(b'<ValCurs Date="10.06.2026"/>', DAY, ("USD",))


def test_live_uses_both_apis_despite_cache_and_cooldown(tmp_path, monkeypatch):
    from prime import external, fetch

    s = replace(load_settings(), root=tmp_path, external_enabled=True)
    conn = store.connect(tmp_path / "live.sqlite")
    previous = DAY - timedelta(days=7)
    for d in [previous, DAY, DAY + timedelta(days=1)]:
        conn.execute("insert into index_history values (?, ?, ?)", (s.moex_index, d.isoformat(), 99))
        for currency in s.currencies:
            conn.execute("insert into fx_rates values (?, ?, ?, ?)", (d.isoformat(), currency, d.isoformat(), 99))
    store.set_state(conn, "moex_failed_at", store.now())
    calls = []

    def request(url, params, **kwargs):
        calls.append(params)
        if "date_req" in params:
            stamp = params["date_req"].replace("/", ".")
            return (f'<ValCurs Date="{stamp}"><Valute><CharCode>USD</CharCode><VunitRate>81</VunitRate>'
                    '</Valute><Valute><CharCode>CNY</CharCode><VunitRate>11</VunitRate></Valute></ValCurs>').encode()
        assert params["till"] == DAY.isoformat()
        if params["start"]:
            return b'{"history":{"data":[]}}'
        return b'{"history":{"data":[["2026-06-02",200],["2026-06-09",210]]}}'

    monkeypatch.setattr(external, "get", request)
    ctx = external.context(conn, s, DAY, live=True)
    assert ctx.ok and len(calls) == 4
    assert [i.value for i in ctx.items] == [81, 11, 210]
    assert ctx.items[-1].prev_value == 200 and all("API" in i.note for i in ctx.items)
    assert external.index_close(conn, s.moex_index, DAY + timedelta(days=1))[1] == 99

    def down(*args, **kwargs):
        raise fetch.FetchError("test outage", 3)

    monkeypatch.setattr(external, "get", down)
    fallback = external.context(conn, s, DAY, live=True)
    assert not fallback.ok and len(fallback.errors) == 3
    assert [i.value for i in fallback.items] == [81, 11, 210]
    assert all("резерв SQLite" in i.note for i in fallback.items)
    conn.close()


def test_report_and_market_date_limits(monkeypatch):
    from argparse import Namespace
    from prime import cli

    s = load_settings()
    pipeline.check_date(s, s.last_report_date)
    with pytest.raises(pipeline.OutOfHistory):
        pipeline.check_date(s, s.last_report_date + timedelta(days=1))
    assert cli.cmd_market(None, s, None, Namespace(date=date.max)) == 2
    with pytest.raises(SystemExit):
        cli._parser().parse_args(["report", "--date", "2026-06-10", "--live", "--no-external"])
