"""ДЗ-4: недельная выручка, курсы ЦБ и сравнение хранилищ."""

from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import closing, contextmanager
from dataclasses import dataclass

import requests

ROOT = Path(__file__).resolve().parents[2]
URL = "https://www.cbr.ru/scripts/XML_daily.asp"
LOG = logging.getLogger("prime.hw4")
CURRENCIES = ("USD", "CNY", "JPY")


def settings():
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")


def variant_info(variant: int):
    if variant < 1:
        raise ValueError("Номер варианта должен быть положительным")
    start = date(2025, 4, 7) + timedelta(days=variant - 1)
    return start, start + timedelta(days=6), CURRENCIES[(variant - 1) % 3]


def days(start, end):
    if end < start:
        raise ValueError("Некорректный период")
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def boundaries(start, end):
    return (
        datetime.combine(start, datetime.min.time(), timezone.utc),
        datetime.combine(end + timedelta(days=1), datetime.min.time(), timezone.utc),
    )


PG_SQL = """SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
 count(*) AS attempts, count(*) FILTER (WHERE status='success') AS successful,
 CAST(round(COALESCE(sum(amount) FILTER (WHERE status='success'), 0) * 100) AS bigint) AS revenue_kopecks
 FROM prime.payments WHERE paid_at >= :start AND paid_at < :stop
 GROUP BY 1 ORDER BY 1"""
CH_SQL = """SELECT toDate(paid_at, 'UTC') AS day,
 count() AS attempts, countIf(status='success') AS successful,
 toInt64(round(sumIf(amount, status='success') * 100)) AS revenue_kopecks
 FROM prime.payments WHERE paid_at >= toDateTime({start:String}, 'UTC')
 AND paid_at < toDateTime({stop:String}, 'UTC') GROUP BY day ORDER BY day"""


@contextmanager
def query_runner(source):
    if source == "postgres":
        from sqlalchemy import create_engine, text

        engine = create_engine(
            os.environ["PRIME_DSN"],
            hide_parameters=True,
            connect_args={"connect_timeout": 10},
        )
        try:
            with engine.connect() as conn:

                def query(start, end):
                    lo, hi = boundaries(start, end)
                    return conn.execute(
                        text(PG_SQL), {"start": lo, "stop": hi}
                    ).fetchall()

                yield query
        finally:
            engine.dispose()
    elif source == "clickhouse":
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host=os.environ["CH_HOST"],
            port=int(os.environ["CH_PORT"]),
            database=os.environ["CH_DATABASE"],
            username=os.environ["CH_USER"],
            password=os.environ["CH_PASSWORD"],
            secure=True,
            connect_timeout=10,
            send_receive_timeout=60,
        )
        try:

            def query(start, end):
                lo, hi = boundaries(start, end)
                params = {
                    "start": lo.strftime("%Y-%m-%d %H:%M:%S"),
                    "stop": hi.strftime("%Y-%m-%d %H:%M:%S"),
                }
                return client.query(CH_SQL, parameters=params).result_rows

            yield query
        finally:
            client.close()
    else:
        raise ValueError("Неизвестный источник")


def complete_rows(rows, start, end):
    by_day = {}
    for d, attempts, successful, revenue in rows:
        d = (
            d.date()
            if isinstance(d, datetime)
            else date.fromisoformat(d)
            if isinstance(d, str)
            else d
        )
        if d in by_day or not start <= d <= end:
            raise ValueError(f"Некорректная дата агрегата: {d}")
        by_day[d] = (int(attempts), int(successful), int(revenue))
    return [(d.isoformat(), *by_day.get(d, (0, 0, 0))) for d in days(start, end)]


def compare_rows(left, right):
    if len(left) != len(right):
        raise ValueError("Различается число строк")
    for a, b in zip(left, right):
        if list(a) != list(b):
            raise ValueError(
                f"Расхождение на дату {a[0]}: PostgreSQL={a}, ClickHouse={b}"
            )


@dataclass(frozen=True)
class Rate:
    on_date: date
    cbr_date: date
    currency: str
    rate: Decimal


def parse_rate(content, day, currency):
    root = ET.fromstring(content)
    effective = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
    if effective > day:
        raise ValueError("Дата курса позднее даты запроса")
    for valute in root.iter("Valute"):
        if valute.findtext("CharCode") != currency:
            continue
        unit = valute.findtext("VunitRate")

        def number(s):
            return Decimal(s.strip().replace(",", "."))

        value = (
            number(unit)
            if unit
            else number(valute.findtext("Value")) / number(valute.findtext("Nominal"))
        )
        if not value.is_finite() or value <= 0:
            raise ValueError("Некорректный курс")
        return Rate(day, effective, currency, value)
    raise ValueError("Валюта отсутствует в XML")


class RateUnavailable(Exception):
    pass


def fetch_xml(day, get=None, sleep=None):
    get = get or requests.get
    sleep = sleep or time.sleep
    for attempt in range(1, 4):
        try:
            response = get(
                URL,
                params={"date_req": day.strftime("%d/%m/%Y")},
                timeout=(3, 10),
                headers={"User-Agent": "prime-monitor-hw4/1.0"},
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            reason = type(exc).__name__
            retry = True
            wait = 2 ** (attempt - 1)
        except requests.RequestException as exc:
            reason = type(exc).__name__
            retry = False
            wait = 0
        else:
            code = response.status_code
            if code == 200:
                return response.content
            reason = f"HTTP {code}"
            retry = code == 429 or 500 <= code <= 599
            retry_after = response.headers.get("Retry-After", "")
            wait = int(retry_after) if retry_after.isdigit() else 2 ** (attempt - 1)
        LOG.warning("ЦБ: дата=%s попытка=%d причина=%s", day, attempt, reason)
        if not retry or attempt == 3:
            raise RateUnavailable(reason)
        sleep(wait)
    raise AssertionError("Недостижимая ветка")


def init_cache(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS fx_rates_hw4 (
        on_date TEXT NOT NULL, currency TEXT NOT NULL, cbr_date TEXT NOT NULL,
        rate TEXT NOT NULL, PRIMARY KEY (on_date, currency))""")
    conn.commit()


def get_cached(conn, day, currency):
    row = conn.execute(
        "SELECT cbr_date, rate FROM fx_rates_hw4 WHERE on_date=? AND currency=?",
        (day.isoformat(), currency),
    ).fetchone()
    return (
        Rate(day, date.fromisoformat(row[0]), currency, Decimal(row[1]))
        if row
        else None
    )


def put_rate(conn, rate):
    with conn:
        conn.execute(
            """INSERT INTO fx_rates_hw4(on_date,currency,cbr_date,rate) VALUES(?,?,?,?)
            ON CONFLICT(on_date,currency) DO UPDATE SET cbr_date=excluded.cbr_date,rate=excluded.rate""",
            (
                rate.on_date.isoformat(),
                rate.currency,
                rate.cbr_date.isoformat(),
                str(rate.rate),
            ),
        )


def load_rate(conn, day, currency, fetch=fetch_xml, refresh=False):
    cached = get_cached(conn, day, currency)
    if cached and not refresh:
        return cached
    try:
        rate = parse_rate(fetch(day), day, currency)
    except RateUnavailable:
        raise
    except (
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        ET.ParseError,
        AttributeError,
    ) as exc:
        LOG.warning("ЦБ: дата=%s некорректный XML (%s)", day, type(exc).__name__)
        raise RateUnavailable("Некорректный XML") from None
    put_rate(conn, rate)
    return rate


def build_report(rows, currency, cache, fetch=fetch_xml):
    init_cache(cache)
    result = []
    for day, attempts, successful, kopecks in rows:
        d = date.fromisoformat(day)
        row = dict(
            day=day,
            attempts=attempts,
            successful=successful,
            revenue_kopecks=kopecks,
            revenue_rub=str(Decimal(kopecks) / 100),
            currency=currency,
            cbr_date="",
            rate="",
            revenue_currency="",
            note="",
        )
        try:
            rate = load_rate(cache, d, currency, fetch)
        except RateUnavailable as exc:
            row["note"] = str(exc)
        else:
            row.update(
                cbr_date=rate.cbr_date.isoformat(),
                rate=str(rate.rate),
                revenue_currency=str(
                    (Decimal(kopecks) / 100 / rate.rate).quantize(
                        Decimal(".01"), rounding=ROUND_HALF_UP
                    )
                ),
            )
        result.append(row)
    return result


def peak_mib():
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def worker(source, start, end, repeats):
    timings = []
    with query_runner(source) as query:
        query(start, end)  # прогрев, не включаем в замеры
        for _ in range(repeats):
            t = time.perf_counter()
            rows = query(start, end)
            timings.append((time.perf_counter() - t) * 1000)
        normalized = complete_rows(rows, start, end)
    return {
        "source": source,
        "rows": normalized,
        "ms": timings,
        "median_ms": statistics.median(timings),
        "peak_mib": peak_mib(),
    }


def benchmark(start, end, repeats):
    if repeats < 3:
        raise ValueError("Необходимо минимум три повтора")
    out = []
    for source in ("postgres", "clickhouse"):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "prime.hw4",
                "_worker",
                "--source",
                source,
                "--start",
                start.isoformat(),
                "--end",
                end.isoformat(),
                "--repeats",
                str(repeats),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode:
            raise RuntimeError(f"Сбой процесса {source}; см. локальный журнал")
        out.append(json.loads(proc.stdout))
    compare_rows(out[0]["rows"], out[1]["rows"])
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "days": len(days(start, end)),
        "matched": True,
        "attempts": sum(r[1] for r in out[0]["rows"]),
        "measurements": out,
    }


def write_output(text, path=None):
    if path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text + "\n", encoding="utf-8")
    print(text)


def report_csv(rows):
    from io import StringIO

    buf = StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().rstrip("\r\n")


def cache_path(path):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def main(argv=None):
    settings()
    log_path = ROOT / "logs" / "hw4.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=log_path,
        level=logging.INFO,
        encoding="utf-8",
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="ДЗ-4: утренняя выручка")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("report", "benchmark", "benchmark-scale"):
        p = commands.add_parser(name)
        p.add_argument("--variant", type=int, required=True)
        p.add_argument("--output")
        if name != "report":
            p.add_argument("--repeats", type=int, default=3)
        if name == "benchmark-scale":
            p.add_argument(
                "--periods", type=int, nargs="+", default=[1, 7, 30, 90, 365]
            )
        if name == "report":
            p.add_argument("--cache", default=str(ROOT / "data" / "hw4_rates.sqlite"))
            p.add_argument(
                "--source", choices=["postgres", "clickhouse"], default="postgres"
            )
    commands.add_parser("verify-variant")
    p = commands.add_parser("refresh-rate")
    p.add_argument("--date", type=date.fromisoformat, required=True)
    p.add_argument("--currency", choices=CURRENCIES, required=True)
    p.add_argument("--xml", type=Path)
    p.add_argument("--cache", default=str(ROOT / "data" / "hw4_rates.sqlite"))
    p = commands.add_parser("_worker")
    p.add_argument("--source", required=True, choices=["postgres", "clickhouse"])
    p.add_argument("--start", type=date.fromisoformat, required=True)
    p.add_argument("--end", type=date.fromisoformat, required=True)
    p.add_argument("--repeats", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        LOG.info("Команда %s", args.command)
        if args.command == "_worker":
            print(json.dumps(worker(args.source, args.start, args.end, args.repeats)))
            return 0
        if args.command == "verify-variant":
            from sqlalchemy import create_engine, text

            engine = create_engine(
                os.environ["PRIME_DSN"],
                hide_parameters=True,
                connect_args={"connect_timeout": 10},
            )
            try:
                with engine.connect() as conn:
                    result = conn.execute(
                        text(
                            "SELECT variant FROM prime.hw3_variants WHERE login = current_user"
                        )
                    ).scalar_one()
                start, end, currency = variant_info(int(result))
                print(f"Вариант {result}: {start} — {end}, {currency}")
            finally:
                engine.dispose()
            return 0
        if args.command == "refresh-rate":
            with closing(sqlite3.connect(cache_path(args.cache))) as conn:
                init_cache(conn)
                fetch = (lambda d: args.xml.read_bytes()) if args.xml else fetch_xml
                rate = load_rate(conn, args.date, args.currency, fetch, refresh=True)
                print(
                    f"{rate.on_date} {rate.currency} {rate.rate} (дата курса {rate.cbr_date})"
                )
            return 0
        start, end, currency = variant_info(args.variant)
        if args.command == "report":
            with query_runner(args.source) as query:
                rows = complete_rows(query(start, end), start, end)
            with closing(sqlite3.connect(cache_path(args.cache))) as conn:
                report = build_report(rows, currency, conn)
            write_output(report_csv(report), args.output)
        elif args.command == "benchmark":
            write_output(
                json.dumps(
                    benchmark(start, end, args.repeats), ensure_ascii=False, indent=2
                ),
                args.output,
            )
        else:
            if any(n <= 0 for n in args.periods):
                raise ValueError("Периоды должны быть положительными")
            result = [
                benchmark(start, start + timedelta(days=n - 1), args.repeats)
                for n in args.periods
            ]
            write_output(json.dumps(result, ensure_ascii=False, indent=2), args.output)
        LOG.info(
            "Готово: %s, вариант %d, период %s–%s",
            args.command,
            args.variant,
            start,
            end,
        )
        return 0
    except Exception as exc:
        # Не журналируем тексты исключений драйверов: они могут содержать DSN.
        LOG.error("Сбой %s: %s", args.command, type(exc).__name__)
        if (
            isinstance(exc, (ValueError, RateUnavailable, RuntimeError))
            and args.command != "_worker"
        ):
            # Только собственные исключения сверки, не произвольные сообщения драйверов.
            if str(exc).startswith(
                ("Расхождение на дату", "Различается число строк", "Сбой процесса")
            ):
                print(str(exc), file=sys.stderr)
                return 1
        print(
            f"Сбой {args.command}: {type(exc).__name__}. См. logs/hw4.log.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
