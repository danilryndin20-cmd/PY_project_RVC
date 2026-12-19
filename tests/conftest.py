"""Общий синтетический стенд: SQLite заполнен так, что расчёт не обращается к PostgreSQL.

Данные не повторяют учебную базу: это ровный ряд с недельным циклом отмен и тремя каналами,
в который тесты вносят нужные отклонения (всплеск отмен, пропуск дня и т. п.).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from prime import source, store
from prime.config import load_settings

SHARES = {"organic": 0.6, "partner_telecom": 0.3, source.NO_CHANNEL: 0.1}


def synthetic_frames(first: date, last: date, tweak=None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Дневные факты и разрез по каналам. Сумма каналов в точности равна итогу."""
    rows, channel_rows = [], []
    active = {"organic": 100_000, "partner_telecom": 40_000, source.NO_CHANNEL: 10_000}
    for d in source.calendar(first, last):
        weekend = d.weekday() >= 5
        row = dict(
            payments_total=6000 + (d.day % 5) * 10, payments_ok=5800 + (d.day % 5) * 10, payments_failed=150,
            payments_refunded=50, revenue_kop=(5800 + (d.day % 5) * 10) * 32_500,
            bad_amount=0, bad_status=0, orphan_payments=0, dup_charges=10,
            subs_started=360 + d.day % 7, subs_ended=(360 if weekend else 200) + d.day % 5,
            tx_count=14000, unknown_mcc=0, null_mcc=0, tx_ok_kop=10**9, usage_count=15000, usage_bad=30,
            tickets=330, ends_invalid=0, **{f"ends_age{k}": 0 for k in range(7)},
        )
        if tweak:
            tweak(d, row)
        extra = max(0, row["subs_ended"] - 400)  # всплеск отмен уходит в partner_telecom
        parts = {}
        for i, (channel, share) in enumerate(SHARES.items()):
            last_part = i == len(SHARES) - 1
            part = {}
            for col in ("payments_ok", "revenue_kop", "subs_started"):
                done = sum(p[col] for p in parts.values())
                part[col] = row[col] - done if last_part else int(row[col] * share)
            base_end = row["subs_ended"] - extra
            done = sum(p["subs_ended"] for p in parts.values())
            part["subs_ended"] = base_end - done if last_part else int(base_end * share)
            parts[channel] = part
        parts["partner_telecom"]["subs_ended"] += int(extra * 0.98)
        parts[source.NO_CHANNEL]["subs_ended"] += extra - int(extra * 0.98)
        for channel, part in parts.items():
            active[channel] += part["subs_started"] - part["subs_ended"]
            channel_rows.append({"day": d, "channel": channel, **part, "active_end": active[channel]})
        row["active_end"] = sum(active.values())
        rows.append({"day": d, **row})
    return pd.DataFrame(rows), pd.DataFrame(channel_rows)


def spike_22_23_aug(d: date, row: dict) -> None:
    if d in (date(2026, 8, 22), date(2026, 8, 23)):
        row["subs_ended"] = 14_000


@pytest.fixture
def make_store(tmp_path):
    """Фабрика изолированного хранилища: make_store(first, last, tweak=None, **settings)."""
    opened = []

    def factory(first: date = date(2026, 3, 1), last: date = date(2026, 8, 30), tweak=None,
                folder: str = "store", **overrides):
        root = Path(tmp_path) / folder
        settings = replace(load_settings(), db_path=root / "prime.sqlite", reports_dir=root / "reports",
                           log_file=root / "prime.log", dsn="", external_enabled=False,
                           telegram_token="", telegram_chat_id="", **overrides)
        conn = store.connect(settings.db_path)
        opened.append(conn)
        daily, channels = synthetic_frames(first, last, tweak)
        source._write_range(conn, daily, channels, first, last)
        tariffs = pd.DataFrame({"tariff_id": [1, 2], "tariff_name": ["Базовый", "Расширенный"],
                                "monthly_fee": [249.0, 399.0], "valid_from": [date(2024, 1, 1)] * 2,
                                "valid_to": [date(2030, 12, 31)] * 2})
        source._write_tariffs(conn, tariffs)
        return conn, settings

    yield factory
    for conn in opened:
        conn.close()
