"""Доп. исследование: фактическая рублёвая выручка, исправленный тестовый XML.
Запуск из корня: uv run python tests/demo_refresh_hw4.py --variant 52
Не изменяет рабочий кэш. Требует доступ к PostgreSQL и ЦБ.
"""

import argparse
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from prime.hw4 import (
    settings,
    variant_info,
    query_runner,
    complete_rows,
    build_report,
    fetch_xml,
    get_cached,
)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--variant", type=int, required=True)
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    settings()
    start, end, currency = variant_info(args.variant)
    with query_runner("postgres") as query:
        rows = complete_rows(query(start, end), start, end)
    with (
        tempfile.TemporaryDirectory() as folder,
        sqlite3.connect(Path(folder) / "test.sqlite") as conn,
    ):
        before = build_report(rows, currency, conn)
        if any(not r["rate"] for r in before):
            raise SystemExit("Не все курсы доступны; повторите позже")
        selected = next((r for r in before if r["revenue_kopecks"] > 0), None)
        if selected is None:
            raise SystemExit("Нет положительной выручки для демонстрации")
        day = date.fromisoformat(selected["day"])
        original = fetch_xml(day)
        old_rate = get_cached(conn, day, currency)
        root = ET.fromstring(original)
        valute = next(
            v for v in root.iter("Valute") if v.findtext("CharCode") == currency
        )
        nominal = Decimal(valute.findtext("Nominal").replace(",", "."))
        new_rate = (old_rate.rate * Decimal("1.10")).quantize(Decimal("0.000001"))
        valute.find("Value").text = str(new_rate * nominal).replace(".", ",")
        unit = valute.find("VunitRate")
        if unit is None:
            unit = ET.SubElement(valute, "VunitRate")
        unit.text = str(new_rate).replace(".", ",")
        corrected = ET.tostring(root, encoding="windows-1251", xml_declaration=True)
        path = Path(folder) / "corrected.xml"
        path.write_bytes(corrected)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "prime.hw4",
                "refresh-rate",
                "--date",
                day.isoformat(),
                "--currency",
                currency,
                "--xml",
                str(path),
                "--cache",
                str(Path(folder) / "test.sqlite"),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )

        def no_network(d):
            raise AssertionError("Все курсы должны быть в тестовом кэше")

        after = build_report(rows, currency, conn, no_network)
        changed = next(r for r in after if r["day"] == selected["day"])
        records = conn.execute(
            "SELECT count(*) FROM fx_rates_hw4 WHERE on_date=? AND currency=?",
            (day.isoformat(), currency),
        ).fetchone()[0]
        total = conn.execute("SELECT count(*) FROM fx_rates_hw4").fetchone()[0]
        assert records == 1 and total == 7
        assert selected["revenue_kopecks"] == changed["revenue_kopecks"]
        assert selected["revenue_currency"] != changed["revenue_currency"]
        assert [r for r in before if r["day"] != selected["day"]] == [
            r for r in after if r["day"] != selected["day"]
        ]
        out = {
            "source": "Реальная выручка PostgreSQL; искусственно изменённый курс в копии XML",
            "before": selected,
            "after": changed,
            "records_for_day": records,
            "total_records": total,
            "other_days_unchanged": True,
            "rubles_unchanged": True,
        }
        txt = json.dumps(out, ensure_ascii=False, indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(txt + "\n", encoding="utf-8")
        print(txt)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"Демонстрация не выполнена: {type(exc).__name__}") from None
