"""Каскадная диаграмма из изменений (не из уровней).

Изменение выручки на несколько процентов при оси от нуля почти не видно, поэтому
столбики — это вклады факторов в изменение, а последний столбик — итоговое изменение.

Цвет и знак показывают направление вклада. Последний столбик — итог.
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # без окна: картинка только в файл
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402

from prime.factor import Waterfall  # noqa: E402

UP, DOWN, TOTAL = "#56dac1", "#ff8c80", "#80caff"
INK, INK_2, GRID, AXIS = "#f3f7fc", "#aec3d6", "#354859", "#547086"
BG = "#142636"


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
    """Каскад в рублях, одна шкала для трёх вкладов и общего изменения."""
    fig, ax = plt.subplots(figsize=(7, 4.2), dpi=160, facecolor=BG)
    ax.set_position((0.015, 0.15, 0.97, 0.60))
    ax.set_axis_off()
    fig.text(.045, .89, "Вклад в изменение выручки, ₽", color=INK, fontsize=19, weight="bold")
    fig.text(.045, .80, wf.title.removeprefix("Выручка "), color=INK_2, fontsize=14)
    total = 0
    levels = [0]
    bars = []
    for name, value in wf.steps:
        bars.append((total, value))
        total += value
        levels.append(total)
    bars.append((0, wf.total_change))
    span = max(1, max(levels) - min(levels))
    ax.set_ylim(min(levels) - .29 * span, max(levels) + .3 * span)
    n = len(wf.steps)
    ax.set_xlim(-.5, n + .5)
    ax.axhline(0, color=AXIS, lw=1)
    for i, (base, delta) in enumerate(bars):
        end = base + delta
        color = TOTAL if i == n else UP if delta >= 0 else DOWN
        ax.bar(i, delta, bottom=base, width=.59, color=color, zorder=3)
        if i < n:
            ax.plot([i+.29, i+.71], [end, end], color=INK_2, lw=1)
        ax.annotate(_money(delta).removesuffix(" ₽"), (i, end),
                    xytext=(0, 5 if delta >= 0 else -5), textcoords="offset points",
                    ha="center", va="bottom" if delta >= 0 else "top", weight="bold", color=color, fontsize=13)
        labels = ("Подписки", "Частота", "Ср. чек") if n == 3 else ("Платежи", "Ср. чек")
        label = "Итого" if i == n else labels[i]
        ax.text(i, -.10, label, transform=ax.get_xaxis_transform(), ha="center", color=INK, fontsize=14)
    return fig


def save_waterfall(wf: Waterfall, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig = waterfall_figure(wf)
    fig.savefig(path, facecolor=BG)
    plt.close(fig)
    return path


# ------------------------------------------------------------- график к тревоге

LINE, BAND, GAP = "#80caff", "#294760", "#354859"


def _metric_formatter(metric: str):
    if metric == "failed_share":
        return FuncFormatter(lambda v, _: f"{v:.1%}".replace(".", ","))
    if metric == "revenue":
        return FuncFormatter(lambda v, _: _money(v, sign=False))
    return FuncFormatter(lambda v, _: f"{v:,.0f}".replace(",", " "))


def alert_figure(evaluations: list, title: str, metric: str, start) -> Figure:
    """Показатель за последние недели на фоне «обычного диапазона» того же правила.

    evaluations — результаты правила по дням (anomalies.history): у каждого дня своя
    медиана того же дня недели и свои границы, поэтому коридор не прямой: он
    пересчитывается для каждого дня и расширяется, когда в базе смешаны два уровня. Дни с недостоверными данными — серые полосы и разрыв линии:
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
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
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
        ax.annotate(_metric_formatter(metric)(last.value, None), (last.day, last.value), xytext=(-9, 0), ha="right",
                    textcoords="offset points", fontsize=13, fontweight="bold", color=DOWN, va="center",
                    bbox=dict(facecolor=BG, edgecolor="none", pad=1))

    ax.grid(axis="y", color=GRID, lw=0.8, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(AXIS)
    ax.tick_params(axis="y", colors=INK_2, labelsize=11, length=0)
    ax.tick_params(axis="x", colors=INK_2, labelsize=11)
    ax.yaxis.set_major_formatter(_metric_formatter(metric))
    mondays = [d for d in days if d.weekday() == 0]
    ax.set_xticks(mondays, [f"{d:%d.%m}" for d in mondays])
    ax.set_xlim(days[0] - timedelta(days=1), days[-1] + timedelta(days=3))
    if metric in ("subs_ended", "subs_started"):
        ax.set_ylim(bottom=0)  # счётчики — от нуля; выручку и долю не прижимаем, иначе линия сплющится
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=3, frameon=False, fontsize=11,
              labelcolor=INK_2, handlelength=1.6)

    fig.text(0.02, 0.965, title, fontsize=16, fontweight="bold", color=INK, ha="left", va="top")
    fig.text(0.02, .87, f"{days[0]:%d.%m}–{days[-1]:%d.%m} · по дням", fontsize=12, color=INK_2, va="top")
    fig.tight_layout(rect=(0, 0, 1, .82))
    return fig


def save_alert(evaluations: list, title: str, metric: str, start, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig = alert_figure(evaluations, title, metric, start)
    fig.savefig(path, facecolor=BG)
    plt.close(fig)
    return path


def period_image(days, show_new=False):
    """Одна строка на день UTC. При неполной загрузке не показываем ложных нулей."""
    fig = Figure(figsize=(7, 1.05 + .56 * len(days)), dpi=155, facecolor=BG)
    height = fig.get_figheight()
    positions = (.04, .33, .66, .96)

    def cells(y, fields, colors, size):
        for ix, (x, field, color) in enumerate(zip(positions, fields, colors)):
            fig.text(x, 1-y/height, field, fontsize=size, va="center",
                     ha="right" if ix else "left", color=color, weight="bold")

    cells(.42, ["День", "млн ₽", "Новые" if show_new else "Платежи", "Отмены"], [INK_2]*4, 14)
    for i, (day, values, ok, fired) in enumerate(days):
        y = 1.04 + i*.56
        fig.add_artist(plt.Line2D([.04, .96], [1-(y-.29)/height]*2, color=GRID, lw=1))
        if not ok:
            cells(y, [day.strftime("%d.%m"), "", "Нет данных", ""], [DOWN]*4, 15)
            continue
        fields = [day.strftime("%d.%m")]
        for key in ("revenue", "subs_started" if show_new else "payments_ok", "subs_ended"):
            v = values.get(key)
            fields.append("—" if v is None else (f"{v/1e6:.2f}".replace(".", ",") if key == "revenue"
                                                else f"{v:,.0f}".replace(",", " ")))
        events = " ".join(fired).lower()
        cells(y, fields, [INK_2, "#ffc076" if "выруч" in events else INK, INK,
                          DOWN if "отмен" in events else INK], 16)
    buf = BytesIO()
    buf.name = "period.png"
    fig.savefig(buf, format="png", facecolor=BG)
    buf.seek(0)
    return buf