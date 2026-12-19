"""Дашборд мониторинга ПРАЙМ (Streamlit).

Запуск: uv run prime dashboard  (или uv run streamlit run dashboard/app.py)

Фильтры читают локальное хранилище data/prime.sqlite — то, что уже загрузили
и посчитали report / replay / backfill. В учебную базу при переключении фильтров он не ходит.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from datetime import date, timedelta

import altair as alt
import pandas as pd
import streamlit as st

from prime.charts import DOWN, LINE, waterfall_figure
from prime.checks import CALENDAR_SOURCES
from prime.config import load_settings
from prime.factor import Waterfall
from prime.metrics import BY_NAME
from prime.report import delta, fmt
from prime.window import daily_metrics

st.set_page_config(page_title="ПРАЙМ · мониторинг", page_icon="📊", layout="wide")
settings = load_settings()


@st.cache_resource
def connection(path: str) -> sqlite3.Connection:
    # Только чтение: дашборд ничего не меняет в хранилище.
    uri = path + "?mode=ro"
    return sqlite3.connect(uri, uri=True, check_same_thread=False)


def query(sql: str, params: tuple = ()) -> pd.DataFrame:
    return pd.read_sql_query(sql, connection(settings.db_path.resolve().as_uri()), params=params)


def store_ready() -> bool:
    """Есть ли в файле таблицы хранилища. Пустой или чужой файл — не ошибка, а «ещё не считали»."""
    if not settings.db_path.exists():
        return False
    names = set(query("select name from sqlite_master where type = 'table'")["name"])
    return {"daily_facts", "reports", "report_metrics"} <= names


def columns(table: str) -> set[str]:
    return set(query(f"pragma table_info({table})")["name"])


TIMEOUT_MIN = 15  # отчёт за дату считается секунды–минуты; дольше — зависла база или сеть
# Коды выхода prime (см. prime/cli.py). stderr пользователю не показываем: там могут быть адреса и параметры соединения.
EXIT_MESSAGES = {
    1: "Расчёт завершился ошибкой. Подробности — в журнале logs/prime.log (команда prime status покажет запуск).",
    2: "Дата вне учебной истории или параметры запуска неверны. Выберите другую дату.",
}


with st.sidebar.form("calculate"):
    st.header("Новый расчёт")
    target = st.date_input("Дата отчёта", value=settings.last_report_date,
                           min_value=settings.first_day + timedelta(days=1),
                           max_value=settings.last_report_date, format="DD.MM.YYYY")
    st.caption("Отчёт охватывает предыдущий день и неделю по UTC. "
               "Пересчёт заменит сохранённую сводку за эту дату. Рассылки не будет.")
    market = st.checkbox("Добавить ЦБ и Мосбиржу", value=True)
    calculate = st.form_submit_button("Рассчитать и открыть", type="primary")

if calculate:
    command = [sys.executable, "-c", "from prime.cli import main; main()",
               "report", "--date", target.isoformat(), "--no-send"]
    if not market:
        command.append("--no-external")
    # Отдельный процесс использует тот же журнал и транзакции, что и CLI.
    env = {**os.environ, "PRIME_RUN_SOURCE": "dashboard"}  # в журнале запусков видно, откуда расчёт
    with st.spinner(f"Считаем отчёт на {target:%d.%m.%Y}…"):
        try:
            result = subprocess.run(command, cwd=settings.root, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, env=env, timeout=TIMEOUT_MIN * 60)
        except subprocess.TimeoutExpired:
            result = None
    if result is None:
        st.error(f"Расчёт не завершился за {TIMEOUT_MIN} мин и остановлен. "
                 "Проверьте доступ к учебной базе; подробности — в logs/prime.log.")
        st.stop()
    if result.returncode == 3:
        # Сводка сохранена, но файл отчёта не записался: следующий запуск его восстановит.
        st.warning("Отчёт сохранён в хранилище, но файл в reports/ записать не удалось. "
                   "Следующий запуск восстановит его; подробности — в logs/prime.log.")
    elif result.returncode:
        st.error(EXIT_MESSAGES.get(result.returncode, EXIT_MESSAGES[1]))
        st.stop()
    st.session_state["saved_date"] = target.isoformat()
    st.session_state.pop("period", None)
    if not result.returncode:
        st.success(f"Отчёт на {target:%d.%m.%Y} сохранён без отправки в Telegram.")

if not store_ready():
    st.info("Хранилище пока пустое. Выберите дату в боковой панели и нажмите «Рассчитать и открыть».")
    st.stop()

facts = query("select * from daily_facts order by day")
reports = query("select report_date, day, mode, reliable from reports order by report_date")
if facts.empty:
    st.warning("В хранилище нет загруженных дней.")
    st.stop()
facts["day"] = pd.to_datetime(facts["day"]).dt.date

st.title("📊 ПРАЙМ · мониторинг подписки")

# ------------------------------------------------------------------ фильтры
with st.sidebar:
    st.header("Период")
    lo, hi = facts["day"].min(), facts["day"].max()
    selected = st.session_state.get("saved_date")
    focus = date.fromisoformat(selected) - timedelta(days=1) if selected else hi
    focus = max(lo, min(hi, focus))
    default_lo = max(lo, focus - timedelta(days=90))
    period = st.date_input("Дни (UTC)", value=(default_lo, focus), min_value=lo, max_value=hi, key="period")
    start, end = (period if isinstance(period, tuple) and len(period) == 2 else (default_lo, hi))
    report_dates = list(reports["report_date"]) if not reports.empty else []
    def reset_period():
        st.session_state.pop("period", None)

    chosen = st.selectbox("Сохранённый отчёт", report_dates[::-1], key="saved_date",
                          on_change=reset_period) if report_dates else None
    st.caption(f"Хранилище: {settings.db_path.name} · загружено дней: {len(facts)} · отчётов: {len(reports)}")

# ------------------------------------------------------- главное за дату отчёта
if chosen:
    km = query("select metric, value, prev_value, reliable from report_metrics where report_date = ? and period = 'day'",
               (chosen,)).set_index("metric")
    day_label = (date.fromisoformat(chosen) - timedelta(days=1)).strftime("%d.%m.%Y")
    st.subheader(f"Отчёт на {date.fromisoformat(chosen):%d.%m.%Y} · данные за {day_label}")
    if "stale" in columns("reports") and query("select stale from reports where report_date = ?",
                                               (chosen,))["stale"].sum():
        st.warning("После этого отчёта уточнились исходные данные за дни его окна (report --refresh). "
                   "Показатели ниже — как были рассчитаны тогда; для актуальных пересчитайте дату.")
    if not km.empty and km["reliable"].min() == 0:
        st.error("Данные за этот день не прошли проверки качества: показатели дня недостоверны.")
    elif not km.empty:
        # Рост отмен и доли неуспешных — плохо: для них стрелка «вверх» красная.
        inverse = {"failed_share", "subs_ended"}
        cards = ["revenue", "payments_ok", "avg_payment", "failed_share", "subs_started", "subs_ended", "active_end"]
        for row in (cards[:4], cards[4:]):
            for col, metric in zip(st.columns(4), row):
                r = km.loc[metric]
                # Streamlit рисует стрелку по первому символу: типографский минус «−» он не понимает.
                change = delta(r["value"], r["prev_value"], BY_NAME[metric].unit).replace("−", "-")
                col.metric(BY_NAME[metric].title, fmt(metric, r["value"]), change,
                           delta_color="inverse" if metric in inverse else "normal")
        st.caption("Изменение — к тому же дню неделей раньше.")
    weekly = query("select metric, value, prev_value, reliable from report_metrics "
                   "where report_date=? and period='week'", (chosen,))
    if not weekly.empty and weekly["reliable"].min() == 1:
        with st.expander(f"Семь дней по {day_label} и предыдущая неделя"):
            table = [{"Метрика": BY_NAME[r.metric].title, "За неделю": fmt(r.metric, r.value),
                      "Предыдущая": fmt(r.metric, r.prev_value),
                      "Изменение": delta(r.value, r.prev_value, BY_NAME[r.metric].unit)}
                     for r in weekly.itertuples()]
            st.dataframe(table, hide_index=True, width="stretch")
    elif not weekly.empty:
        st.warning("Сравнение недель недоступно. Для него нужны 14 полных дней с надёжными данными.")
    text = query("select text from reports where report_date = ?", (chosen,))
    if not text.empty:
        with st.expander("Текст сводки"):
            st.code(text["text"].iloc[0], language=None)
            st.download_button("Скачать сводку", text["text"].iloc[0], f"prime-{chosen}.txt", "text/plain")

# ---------------------------------------------------------- динамика метрик
st.subheader("Динамика метрик")
f = facts.set_index("day")
m = daily_metrics(f)
m = m[(m.index >= start) & (m.index <= end)]
unreliable = set(query("select day from reports where reliable = 0")["day"])
# В окне загрузки могут быть дни без отдельного отчёта. Не рисуем нули
# в пропусках и не соединяем линией два раздельных интервала истории.
m = m.reindex(pd.date_range(start, end).date)
missing = f[list(CALENDAR_SOURCES)].reindex(m.index).fillna(0).eq(0).any(axis=1)
mask = missing | pd.Series([d.isoformat() in unreliable for d in m.index], index=m.index)
# Отток дня делится на базу конца предыдущего дня: если тот день недостоверен, база тоже.
prev_days = [d - timedelta(days=1) for d in m.index]
prev_gap = f[list(CALENDAR_SOURCES)].reindex(prev_days).fillna(0).eq(0).any(axis=1).tolist()
prev_bad = [gap or d.isoformat() in unreliable for gap, d in zip(prev_gap, prev_days)]

titles = {
    "revenue": "Выручка, ₽", "payments_ok": "Успешных платежей", "avg_payment": "Средний платёж, ₽",
    "failed_share": "Доля неуспешных платежей", "subs_started": "Новых подписок", "subs_ended": "Отмен подписок",
    "active_end": "Активных подписок", "churn": "Отток за день (из базы на начало дня, С5)",
}
rule_of = {r.metric: r for r in settings.rules}  # у каких метрик есть правило аномалий
metric = st.selectbox("Метрика", list(titles), format_func=lambda k: titles[k]
                      + ("  · есть правило аномалий" if k in rule_of else ""))

hide = mask | pd.Series(prev_bad, index=m.index) if metric == "churn" else mask
df = pd.DataFrame({"day": pd.to_datetime(m.index), "value": m[metric].where(~hide).values})
if metric in rule_of:
    # Коридор «обычного» и срабатывания — из сохранённых результатов правила (report_anomalies).
    band = query("select day, lower, upper, fired from report_anomalies where rule = ? and day between ? and ?",
                 (rule_of[metric].name, start.isoformat(), end.isoformat()))
    band["day"] = pd.to_datetime(band["day"])
    df = df.merge(band, on="day", how="left")
    if metric != "failed_share":
        df["lower"] = df["lower"].clip(lower=0)
else:
    df["lower"] = df["upper"] = df["fired"] = None

y_format = ".1%" if BY_NAME.get(metric) and BY_NAME[metric].unit == "share" or metric == "churn" else ",.0f"
base = alt.Chart(df).encode(x=alt.X("day:T", title=None, axis=alt.Axis(format="%d.%m", grid=False)))
layers = []
if metric in rule_of:
    # Полупрозрачный синий: коридор виден и на светлой, и на тёмной теме Streamlit.
    layers.append(base.mark_area(color=LINE, opacity=0.18).encode(y=alt.Y("lower:Q", title=None), y2="upper:Q",
                                                    tooltip=[alt.Tooltip("day:T", title="день", format="%d.%m.%Y"),
                                                             alt.Tooltip("lower:Q", title="нижняя граница", format=y_format),
                                                             alt.Tooltip("upper:Q", title="верхняя граница", format=y_format)]))
layers.append(base.mark_line(color=LINE, strokeWidth=2).encode(
    y=alt.Y("value:Q", title=None, scale=alt.Scale(zero=False),
            # Разряды — пробелом, дробная часть — запятой, как принято в русском тексте.
            axis=alt.Axis(labelExpr=f"replace(replace(format(datum.value, '{y_format}'), /,/g, ' '), '.', ',')")),
    tooltip=[alt.Tooltip("day:T", title="день", format="%d.%m.%Y"),
             alt.Tooltip("value:Q", title=titles[metric], format=y_format)]))
if metric in rule_of:
    layers.append(alt.Chart(df[df["fired"] == 1]).mark_circle(color=DOWN, size=80, stroke="white", strokeWidth=1.5,
                                                               opacity=1).encode(
        x="day:T", y="value:Q",
        tooltip=[alt.Tooltip("day:T", title="тревога", format="%d.%m.%Y"),
                 alt.Tooltip("value:Q", title=titles[metric], format=y_format)]))
st.altair_chart(alt.layer(*layers).properties(height=320), width="stretch")
notes = ["Разрыв линии означает пропуск или ошибку качества. Полные проверки доступны за дни с отчётом."]
if metric in rule_of:
    notes.insert(0, "Голубой коридор — обычный диапазон правила (медиана того же дня недели за 4 недели ± порог), "
                    "красные точки — дни, когда правило сработало.")
st.caption(" ".join(notes))

with st.expander("Все метрики сразу"):
    m_plot = m.copy()
    m_plot.index = pd.to_datetime(m_plot.index)
    cols = st.columns(2)
    for i, (name, title) in enumerate(titles.items()):
        with cols[i % 2]:
            st.markdown(f"**{title}**")
            st.line_chart(m_plot[name].where(~mask.values).rename(title), height=160)

# Внешний контекст
def market_chart(frame: pd.DataFrame, value: str, color: str | None = None, digits: int = 0) -> alt.Chart:
    """Линия без оси от нуля: индекс и курсы меняются на проценты, от нуля это была бы прямая."""
    enc = {"x": alt.X("day:T", title=None, axis=alt.Axis(format="%d.%m", grid=False)),
           "y": alt.Y(f"{value}:Q", title=None, scale=alt.Scale(zero=False),
                      axis=alt.Axis(labelExpr=f"replace(replace(format(datum.value, ',.{digits}f'), /,/g, ' '), '.', ',')")),
           "tooltip": [alt.Tooltip("day:T", title="дата", format="%d.%m.%Y"),
                       alt.Tooltip(f"{value}:Q", title="значение", format=f",.{max(digits, 2)}f")]}
    if color:
        enc["color"] = alt.Color(f"{color}:N", title=None, legend=alt.Legend(orient="top"))
        enc["tooltip"].insert(1, alt.Tooltip(f"{color}:N", title="валюта"))
    return alt.Chart(frame).mark_line(strokeWidth=2).encode(**enc).properties(height=200)


ext = query("select trade_date as day, close from index_history where ticker = ? and trade_date between ? and ? "
            "order by trade_date", (settings.moex_index, start.isoformat(), end.isoformat()))
fx = query("select on_date as day, currency, rate from fx_rates where on_date between ? and ? order by on_date",
           (start.isoformat(), end.isoformat()))
if not ext.empty or not fx.empty:
    st.subheader("Рынок: внешний контекст")
    c1, c2 = st.columns(2)
    if not ext.empty:
        ext["day"] = pd.to_datetime(ext["day"])
        c1.markdown(f"**{settings.moex_index}, закрытие**")
        c1.caption("Источник — [ПАО Московская Биржа](https://www.moex.com/ru/indices)")
        c1.altair_chart(market_chart(ext, "close").encode(color=alt.value(LINE)), width="stretch")
    else:
        c1.caption(f"{settings.moex_index}: за выбранный период нет сохранённых данных.")
    if not fx.empty:
        fx["day"] = pd.to_datetime(fx["day"])
        # Каждая валюта — свой график со своей шкалой: на общей оси юань (~11 ₽) рядом с долларом (~80 ₽)
        # превратился бы в плоскую линию.
        for currency, part in fx.groupby("currency"):
            c2.markdown(f"**{currency}, ₽ (курс ЦБ)**")
            c2.altair_chart(market_chart(part, "rate", digits=2).encode(color=alt.value(LINE)).properties(height=90),
                            width="stretch")

# -------------------------------------------------------------- проверки
st.subheader("Проверки качества данных")
if chosen:
    checks = query("select title as Проверка, status as Статус, value as Значение, threshold as Порог, message as Комментарий "
                   "from report_checks where report_date = ?", (chosen,))
    icon = {"ok": "✅", "warn": "⚠️", "fail": "⛔", "skip": "—"}
    checks["Статус"] = checks["Статус"].map(lambda s: f"{icon.get(s, '')} {s}")
    st.markdown(f"Отчёт на **{chosen}**")
    st.dataframe(checks, hide_index=True, width="stretch")

history = query("select report_date, check_name, status from report_checks where report_date between ? and ?",
                ((start + timedelta(days=1)).isoformat(), (end + timedelta(days=1)).isoformat()))
if not history.empty:
    bad = history[history["status"].isin(["warn", "fail"])]
    st.markdown("**Нарушения проверок за период** (дата отчёта × проверка)")
    if bad.empty:
        st.write("Нарушений нет.")
    else:
        st.dataframe(bad.pivot_table(index="report_date", columns="check_name", values="status", aggfunc="first")
                     .fillna("").sort_index(ascending=False), width="stretch")

# ------------------------------------------------------------- аномалии
st.subheader("История аномалий и инцидентов")
anom = query(
    "select report_date, kind, title, incident_start, value, expected, lower, upper, message "
    "from report_anomalies where fired = 1 and report_date between ? and ? order by report_date desc",
    ((start + timedelta(days=1)).isoformat(), (end + timedelta(days=1)).isoformat()),
)
if anom.empty:
    st.write("За период аномалий нет.")
else:
    incidents = (anom.groupby(["kind", "title", "incident_start"])
                 .agg(первый_отчёт=("report_date", "min"), последний_отчёт=("report_date", "max"), дней=("report_date", "count"))
                 .reset_index().sort_values("incident_start", ascending=False))
    st.markdown(f"Инцидентов: **{len(incidents)}** (одно событие — одно сообщение в Telegram)")
    st.dataframe(incidents, hide_index=True, width="stretch")
    with st.expander("Все срабатывания по дням"):
        st.dataframe(anom, hide_index=True, width="stretch")

sent = query("select key, report_date, kind, status, sent_at, error from outbox order by created_at desc limit 50")
with st.expander("Сообщения в Telegram (outbox)"):
    st.dataframe(sent, hide_index=True, width="stretch")

# ------------------------------------------------------------- каскад
st.subheader("Факторный анализ выручки")
if chosen:
    fr = query("select step, value from report_factors where report_date = ? and model = 'week_abc' order by position", (chosen,))
    if fr.empty:
        st.info("Нет факторного анализа за выбранную дату. Для сравнения нужны две полные недели.")
    if len(fr) >= 3:
        rows = list(fr.itertuples(index=False))
        rd = date.fromisoformat(chosen)
        wf = Waterfall(
            f"Неделя по {(rd - timedelta(days=1)):%d.%m} против предыдущей", rows[0].step, rows[0].value,
            [(r.step, r.value) for r in rows[1:-1]], rows[-1].value,
        )
        week_ok = query("select min(reliable) as ok from report_metrics where report_date = ? and period = 'week'",
                        (chosen,))["ok"].iloc[0]
        if not week_ok:
            st.warning("В неделе этого отчёта есть дни с неполными данными: каскад показан для справки, "
                       "в Telegram он не отправлялся.")
        c1, c2 = st.columns([3, 2])
        c1.pyplot(waterfall_figure(wf))
        ch = query("select step as Канал, value as 'Изменение, ₽' from report_factors "
                   "where report_date = ? and model = 'channel' order by position", (chosen,))
        c2.markdown("**Изменение выручки по каналам привлечения**")
        c2.dataframe(ch, hide_index=True, width="stretch")

# ------------------------------------------------------------- запуски
st.subheader("Журнал запусков")
runs = query("select started_at, finished_at, command, report_date, status, error from runs order by run_id desc limit 100")
st.dataframe(runs, hide_index=True, width="stretch")
