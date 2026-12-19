"""Разметка сообщений для Telegram (parse_mode=HTML) и её снятие для консоли и файлов.

Тексты сводки и тревог собираются один раз — сразу с HTML-тегами Telegram:
<b> — жирный, <i> — курсив, <pre> — моноширинный блок (колонки цифр ровные на телефоне).
Всё, что приходит из данных (названия каналов, сообщения проверок, подсказки из конфига),
экранируется через esc(): символы <, > и & иначе сломали бы разметку.

Для консоли (--print), файла в reports/ и таблиц хранилища разметку снимает plain().
"""

from __future__ import annotations

import html
import re

_TAGS = re.compile(r"</?(?:b|i|u|s|code|pre)>")


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


def bold(text: object) -> str:
    return f"<b>{esc(text)}</b>"


def italic(text: object) -> str:
    return f"<i>{esc(text)}</i>"


def plain(text: str) -> str:
    """Тот же текст без тегов: для консоли, Markdown-отчёта и хранилища."""
    text = re.sub(r'<a href="(https://[^"]+)">([^<]+)</a>', r"\2 (\1)", text)
    return html.unescape(_TAGS.sub("", text))


def table(rows: list[tuple[str, ...]]) -> str:
    """Моноширинная таблица: первая колонка по левому краю, остальные — по правому.

    Ширина ~30 символов, чтобы строка помещалась на экране телефона без переноса.
    """
    if not rows:
        return ""
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = []
    for r in rows:
        cells = [r[0].ljust(widths[0])] + [c.rjust(wd) for c, wd in zip(r[1:], widths[1:])]
        lines.append("  ".join(cells).rstrip())
    return "<pre>" + esc("\n".join(lines)) + "</pre>"
