#!/usr/bin/env python3
"""Проверка обновления моделей Power BI → push-мониторы Uptime Kuma.

Запускается cron'ом раз в час на сервере DWH под той же учёткой, что ask-pbi
(PBI_* из /opt/ask-pbi/.env, обычно service principal). Для каждой модели
с обновлением в видимых учётке рабочих областях:

  * расписание обновления выключено            → down;
  * обновлений нет ни одного                    → down;
  * последнее завершённое обновление = Failed   → down (+ код ошибки);
  * последнее успешное старше --max-age-h        → down;
  * иначе                                        → up («обновлено ДД.ММ ЧЧ:ММ МСК»).

Идущее сейчас обновление (status=Unknown) пропускается: смотрим последнее
завершённое. Kuma шлёт алерт в Telegram при смене статуса и сама поднимает
тревогу, если сигналов нет дольше окна монитора (скрипт не запустился).

Адрес монитора — ключ KUMA_PUSH_URL_PBI_<ИМЯ_МОДЕЛИ> в .env, где имя модели
в верхнем регистре, всё кроме латиницы и цифр заменено на «_»:
«KPI team_embed» → KUMA_PUSH_URL_PBI_KPI_TEAM_EMBED. Нет ключа — модель
только пишется в лог.

Если Power BI API недоступен (истёк секрет, нет сети), все настроенные
мониторы получают down с текстом ошибки.

  ./venv/bin/python scripts/pbi_refresh_watch.py --dry-run   # без отправки
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PREFIX = "KUMA_PUSH_URL_PBI_"
MSK = dt.timezone(dt.timedelta(hours=3))


def load_env(path: Path) -> None:
    """KEY=VALUE как в systemd EnvironmentFile; уже заданные переменные не трогаем."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def env_key(name: str) -> str:
    return PREFIX + re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")


def parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    s = re.sub(r"\.\d+", "", s).replace("Z", "+00:00")
    return dt.datetime.fromisoformat(s)


def fmt_msk(t: dt.datetime) -> str:
    return t.astimezone(MSK).strftime("%d.%m %H:%M МСК")


def error_code(entry: dict) -> str:
    raw = entry.get("serviceExceptionJson") or ""
    m = re.search(r'"errorCode"\s*:\s*"([^"]+)"', raw)
    return m.group(1) if m else (raw[:120] or "без кода")


def judge(schedule: dict | None, history: list[dict], now: dt.datetime, max_age_h: float) -> tuple[str, str]:
    if schedule is not None and not schedule.get("enabled"):
        return "down", "Расписание обновления выключено в Power BI Service"
    done = [h for h in history if h.get("status") not in (None, "Unknown")]
    if not done:
        return "down", "В истории нет завершённых обновлений"
    last = done[0]
    end = parse_ts(last.get("endTime")) or parse_ts(last.get("startTime"))
    if end is None:
        return "down", f"У последнего обновления нет времени, статус {last.get('status')}"
    if last.get("status") != "Completed":
        return "down", f"Обновление {fmt_msk(end)} завершилось с ошибкой: {error_code(last)}"
    age_h = (now - end).total_seconds() / 3600
    if age_h > max_age_h:
        return "down", f"Последнее успешное обновление {fmt_msk(end)}, {age_h:.0f} ч назад"
    start = parse_ts(last.get("startTime"))
    dur = f", {round((end - start).total_seconds() / 60)} мин" if start else ""
    return "up", f"Обновлено {fmt_msk(end)}{dur}"


def push(url: str, status: str, msg: str, dry: bool) -> None:
    if dry:
        return
    from pbi_service_client import requests  # тот же requests, что у клиента

    try:
        requests.get(url, params={"status": status, "msg": msg[:250]}, timeout=10).raise_for_status()
    except Exception as e:  # noqa: BLE001 — сигнал не дошёл, Kuma сама заметит тишину
        print(f"  push failed: {type(e).__name__}", file=sys.stderr)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--max-age-h", type=float, default=28.0, help="допустимый возраст успешного обновления, ч")
    p.add_argument("--dry-run", action="store_true", help="только печать, без push в Kuma")
    args = p.parse_args()

    load_env(ROOT / ".env")
    sys.path.insert(0, str(ROOT / "scripts"))
    targets = {k: v for k, v in os.environ.items() if k.startswith(PREFIX) and v}
    now = dt.datetime.now(dt.timezone.utc)
    print(f"{now:%Y-%m-%d %H:%M:%S} UTC pbi_refresh_watch: мониторов в .env {len(targets)}")

    try:
        from pbi_service_client import Config, PBIClient

        client = PBIClient(Config.load())
        models = []
        for ws in client.list_workspaces():
            for ds in client._list_datasets_raw(ws["id"]):
                if ds.get("isRefreshable"):
                    models.append((ws, ds))
    except Exception as e:  # noqa: BLE001
        msg = f"Нет доступа к Power BI API: {type(e).__name__}: {str(e)[:150]}"
        print(msg)
        for url in targets.values():
            push(url, "down", msg, args.dry_run)
        return 1

    seen = set()
    for ws, ds in models:
        key = env_key(ds["name"])
        base = f"/groups/{ws['id']}/datasets/{ds['id']}"
        try:
            history = client._get(f"{base}/refreshes", params={"$top": 5}).get("value", [])
            try:
                schedule = client._get(f"{base}/refreshSchedule")
            except Exception:  # noqa: BLE001 — нет прав на расписание: судим по истории
                schedule = None
            status, msg = judge(schedule, history, now, args.max_age_h)
        except Exception as e:  # noqa: BLE001
            status, msg = "down", f"Не прочитал историю обновлений: {type(e).__name__}"
        url = targets.get(key)
        print(f"  [{status:4}] {ws['name']} / {ds['name']}: {msg}" + ("" if url else f"  (нет {key})"))
        if url:
            seen.add(key)
            push(url, status, msg, args.dry_run)

    for key in sorted(set(targets) - seen):
        msg = "Модель не найдена: учётка Power BI её не видит, или модель переименована"
        print(f"  [down] {key}: {msg}")
        push(targets[key], "down", msg, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
