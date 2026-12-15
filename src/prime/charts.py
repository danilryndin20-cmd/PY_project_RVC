"""Каскадная диаграмма из изменений (не из уровней).

Изменение выручки на несколько процентов при оси от нуля почти не видно, поэтому
столбики — это вклады факторов в изменение, а последний столбик — итоговое изменение.

Оформление:
* цвет несёт только знак: синий — фактор увеличил выручку, красный — уменьшил
  (пара синий/красный различима и при нарушениях цветовосприятия, в отличие от
  зелёного/красного); итог — нейтральный серый, это сумма, а не отдельный фактор;
* знак продублирован подписью над/под столбиком, так что цвет не единственный носитель смысла;
* заголовок сразу говорит вывод (итог и главный фактор), подзаголовок — периоды и уровни;
* сетка и оси приглушены, чтобы не спорить с данными; картинка 2× для чёткости на телефоне.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # без окна: картинка только в файл
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402

from prime.factor import Waterfall, main_driver  # noqa: E402

UP, DOWN, TOTAL = "#257de0", "#ec4647", "#4d4d4d"
INK, INK_2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"


def _money(v: float, sign: bool = True) -> str:
    s = ("+" if v > 0 else "−" if v < 0 else "") if sign else ("−" if v < 0 else "")
    v = abs(v)
    if v >= 1e6:
        return f"{s}{v / 1e6:.2f} млн ₽".replace(".", ",")
    if v >= 1e3:
        return f"{s}{v / 1e3:.0f} тыс ₽"
    return f"{s}{v:.0f} ₽"


def _pct(v: float) -> str:
    return f"{v:+.1%}".replace(".", ",").replace("-", "−")


def waterfall_figure(wf: Waterfall) -> Figure:
    total = wf.total_change
    driver, _ = main_driver(wf)
    labels = [textwrap.fill(name, 13) for name, _ in wf.steps] + ["Итого"]

    fig, ax = plt.subplots(figsize=(7.2, 4.4), dpi=200)
    fig.patch.set_facecolor("white")

    # Столбики-вклады: каждый начинается там, где закончился предыдущий.
    running = 0.0
    tops = []
    for i, (_, delta) in enumerate(wf.steps):
        bottom = running if delta >= 0 else running + delta
        ax.bar(i, abs(delta), bottom=bottom, color=UP if delta >= 0 else DOWN, width=0.58, zorder=3)
        tops.append((i, running + delta, delta))
        # Соединительная линия к следующему столбику — уровень после этого шага.
        ax.plot([i + 0.29, i + 0.71], [running + delta] * 2, color=AXIS, lw=1, ls=(0, (3, 2)), zorder=2)
        running += delta
    n = len(wf.steps)
    ax.bar(n, abs(total), bottom=min(0, total), color=TOTAL, width=0.58, zorder=3)

    # Подписи значений: у роста — над концом столбика, у снижения — под ним.
    span = max([abs(running)] + [abs(t) for _, t, _ in tops] + [abs(d) for _, _, d in tops]) or 1
    pad = span * 0.03
    for i, end, delta in tops:
        y = max(end, end - delta) + pad if delta >= 0 else min(end, end - delta) - pad
        ax.text(i, y, _money(delta), ha="center", va="bottom" if delta >= 0 else "top",
                fontsize=10, color=INK, zorder=4)
    pct = f" ({_pct(total / wf.base)})" if wf.base else ""
    y = (max(0, total) + pad) if total >= 0 else (min(0, total) - pad)
    ax.text(n, y, _money(total), ha="center", va="bottom" if total >= 0 else "top",
            fontsize=10, fontweight="bold", color=INK, zorder=4)

    # Оси: ноль — сплошная линия, остальная сетка — едва заметная.
    ax.axhline(0, color=AXIS, lw=1, zorder=2)
    ax.grid(axis="y", color=GRID, lw=0.8, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left", "bottom"):  # роль оси играет линия нуля
        ax.spines[side].set_visible(False)
    ax.tick_params(axis="y", colors=INK_2, labelsize=9, length=0)
    ax.tick_params(axis="x", colors=INK, labelsize=10, length=0, pad=6)
    ax.set_xticks(range(len(labels)), labels)
    for tick, (name, _) in zip(ax.get_xticklabels(), wf.steps):
        if name == driver:
            tick.set_fontweight("bold")  # главный фактор выделен и в подписи
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: _money(v)))
    ymin, ymax = ax.get_ylim()
    ax.set_ylim(ymin - (ymax - ymin) * 0.10, ymax + (ymax - ymin) * 0.12)

    # Заголовок — вывод, подзаголовок — контекст.
    word = "выросла" if total > 0 else "снизилась" if total < 0 else "не изменилась"
    fig.text(0.02, 0.965, f"Выручка за неделю {word}: {_money(total)}{pct}",
             fontsize=13, fontweight="bold", color=INK, ha="left", va="top")
    period = wf.title.removeprefix("Выручка ")
    levels = f"{_money(wf.base, sign=False)} → {_money(wf.current, sign=False)}"
    fig.text(0.02, 0.905, f"{period}: {levels}. Главный фактор выделен жирным",
             fontsize=9.5, color=INK_2, ha="left", va="top")
    fig.text(0.02, 0.02, "Вклад факторов методом цепных подстановок. Синий — увеличил выручку, красный — уменьшил.",
             fontsize=8, color=INK_2, ha="left", va="bottom")
    fig.tight_layout(rect=(0, 0.05, 1, 0.86))
    return fig


def save_waterfall(wf: Waterfall, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig = waterfall_figure(wf)
    fig.savefig(path, facecolor="white")
    plt.close(fig)
    return path


# ------------------------------------------------------------- график к тревоге

LINE, BAND, GAP = "#257de0", "#cce3fd", "#f3f3f3"


def _metric_formatter(metric: str):
    if metric == "failed_share":
        return FuncFormatter(lambda v, _: f"{v:.1%}".replace(".", ","))
    if metric == "revenue":
        return FuncFormatter(lambda v, _: _money(v, sign=False))
    return FuncFormatter(lambda v, _: f"{v:,.0f}".replace(",", " "))


def alert_figure(evaluations: list, title: str, metric: str, start) -> Figure:
    """Показатель за последние недели на фоне «обычного диапазона» того же правила.

    evaluations — результаты правила по дням (anomalies.history): у каждого дня своя
    медиана того же дня недели и свои границы, поэтому коридор не прямой, а повторяет
    недельный ритм. Дни с недостоверными данными — серые полосы и разрыв линии:
    по ним правило не судит. Красные точки — дни, когда правило сработало.
    """
    import math
    from datetime import timedelta

    days = [e.day for e in evaluations]
    judged = [e for e in evaluations if e.status != "skipped"]
    value = [e.value if e.status != "skipped" else math.nan for e in evaluations]
    lower = [e.lower if e.status != "skipped" else math.nan for e in evaluations]
    upper = [e.upper if e.status != "skipped" else math.nan for e in evaluations]
    if metric != "failed_share":
        lower = [max(0.0, v) if v == v else v for v in lower]  # отрицательное число отмен не бывает

    fig, ax = plt.subplots(figsize=(7.2, 3.9), dpi=200)
    fig.patch.set_facecolor("white")
    for e in evaluations:
        if e.status == "skipped" and e.note.startswith("данные дня"):
            ax.axvspan(e.day - timedelta(hours=12), e.day + timedelta(hours=12), color=GAP, lw=0, zorder=0)
    ax.fill_between(days, lower, upper, color=BAND, lw=0, zorder=1, label="обычный диапазон")
    ax.plot(days, value, color=LINE, lw=2, zorder=3, label="факт")
    fired = [e for e in judged if e.fired]
    ax.scatter([e.day for e in fired], [e.value for e in fired], s=46, color=DOWN, edgecolor="white",
               linewidth=1.5, zorder=4, label="тревога")
    if start and days and start >= days[0]:
        ax.axvline(start, color=INK_2, lw=1, ls=(0, (3, 2)), zorder=2)
        ax.text(start, 0.03, "начало инцидента ", transform=ax.get_xaxis_transform(), fontsize=8.5,
                color=INK_2, ha="right", va="bottom")
    last = evaluations[-1]
    if last.status != "skipped":
        ax.annotate(_metric_formatter(metric)(last.value, None), (last.day, last.value), xytext=(6, 0),
                    textcoords="offset points", fontsize=10, fontweight="bold", color=INK, va="center")

    ax.grid(axis="y", color=GRID, lw=0.8, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(AXIS)
    ax.tick_params(axis="y", colors=INK_2, labelsize=9, length=0)
    ax.tick_params(axis="x", colors=INK_2, labelsize=9)
    ax.yaxis.set_major_formatter(_metric_formatter(metric))
    mondays = [d for d in days if d.weekday() == 0]
    ax.set_xticks(mondays, [f"{d:%d.%m}" for d in mondays])
    ax.set_xlim(days[0] - timedelta(days=1), days[-1] + timedelta(days=3))
    if metric in ("subs_ended", "subs_started"):
        ax.set_ylim(bottom=0)  # счётчики — от нуля; выручку и долю не прижимаем, иначе линия сплющится
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=3, frameon=False, fontsize=9,
              labelcolor=INK_2, handlelength=1.6)

    fig.text(0.02, 0.965, title, fontsize=13, fontweight="bold", color=INK, ha="left", va="top")
    fig.text(0.02, 0.895, f"{days[0]:%d.%m}–{days[-1]:%d.%m}. Обычный диапазон — медиана того же дня недели "
                          "за 4 недели ± порог правила", fontsize=9, color=INK_2, ha="left", va="top")
    fig.tight_layout(rect=(0, 0, 1, 0.86))
    return fig


def save_alert(evaluations: list, title: str, metric: str, start, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig = alert_figure(evaluations, title, metric, start)
    fig.savefig(path, facecolor="white")
    plt.close(fig)
    return path
