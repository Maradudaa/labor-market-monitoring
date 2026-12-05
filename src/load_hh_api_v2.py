"""
Сбор вакансий hh.ru по регионам из исторического набора.

Что делает:
1. Берёт список регионов из таблицы historical_vacancies и находит их id в справочнике hh.
2. Для каждого региона запрашивает вакансии за период [от последнего успешного запуска; сейчас].
3. Если в периоде больше 2000 вакансий (лимит глубины выдачи hh), делит период пополам,
   пока в каждой части не станет меньше лимита. Так ничего не теряется.
4. Повторяет запрос при ошибках 429/5xx и таймаутах.
5. Пишет журнал запуска (CSV и таблица load_log) и запоминает время успешного запуска.
6. Для каждой найденной вакансии сохраняет связь с регионом поискового запроса
   в api_vacancy_regions. Одна вакансия может иметь несколько таких связей.

Повторный запуск безопасен: вакансии и связи добавляются через INSERT OR IGNORE.
"""

import os
import csv
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

from db import DB_PATH, create_database


BASE_DIR = Path(__file__).resolve().parent.parent
LOG_PATH = BASE_DIR / "logs" / "load_log.csv"

load_dotenv()

token = os.getenv("HH_ACCESS_TOKEN")

URL = "https://api.hh.ru/vacancies"
AREAS_URL = "https://api.hh.ru/areas"

HEADERS = {
    "Authorization": f"Bearer {token}",
    "HH-User-Agent": "LaborMarketMonitoring/1.0 (maradudinaula@gmail.com)"
}

SOURCE_NAME = "hh_api"

PER_PAGE = 100
MAX_PAGES = 20
MAX_DEPTH = PER_PAGE * MAX_PAGES
MIN_WINDOW = timedelta(minutes=1)

INITIAL_LOOKBACK_HOURS = 24
OVERLAP_MINUTES = 5
PAUSE_SECONDS = 0.3
MAX_ATTEMPTS = 5


def now_iso():
    return datetime.now().astimezone().isoformat()


def api_time(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S%z")


def list_to_text(items):
    if not items:
        return None

    return ", ".join(
        item["name"]
        for item in items
        if "name" in item
    )


# ---------- журнал ----------

def write_log_csv(
    started_at,
    finished_at,
    status,
    rows_received,
    rows_inserted,
    error=""
):
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

        write_header = (
            not LOG_PATH.exists()
            or LOG_PATH.stat().st_size == 0
        )

        with open(LOG_PATH, "a", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)

            if write_header:
                writer.writerow([
                    "source", "started_at", "finished_at", "status",
                    "rows_received", "rows_inserted", "error"
                ])

            writer.writerow([
                SOURCE_NAME, started_at, finished_at, status,
                rows_received, rows_inserted, error
            ])

    except OSError as csv_error:
        print(
            "CSV-журнал не записан "
            "(закройте файл, если он открыт в Excel):",
            csv_error
        )


def ensure_service_tables(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS load_state (
            source TEXT PRIMARY KEY,
            last_success_to TEXT
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS load_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT,
            started_at TEXT,
            finished_at TEXT,
            status TEXT,
            date_from TEXT,
            date_to TEXT,
            rows_received INTEGER,
            rows_inserted INTEGER,
            truncated_windows INTEGER,
            missing_regions TEXT,
            error TEXT
        )
    """)

    connection.commit()


def write_log_table(
    started_at, finished_at, status,
    date_from, date_to, counters, error=""
):
    connection = sqlite3.connect(DB_PATH)
    ensure_service_tables(connection)

    connection.execute(
        """
        INSERT INTO load_log (
            source, started_at, finished_at, status,
            date_from, date_to,
            rows_received, rows_inserted, truncated_windows,
            missing_regions, error
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            SOURCE_NAME, started_at, finished_at, status,
            date_from, date_to,
            counters["received"], counters["inserted"],
            counters["truncated"],
            ", ".join(counters["missing_regions"]),
            error
        )
    )

    connection.commit()
    connection.close()


# ---------- запросы к API ----------

def api_get(url, params=None):
    """GET с повторными попытками при 429, 5xx и сетевых сбоях."""
    last_error = None

    for attempt in range(MAX_ATTEMPTS):
        wait = 2 ** (attempt + 1)

        try:
            response = requests.get(
                url,
                params=params,
                headers=HEADERS,
                timeout=20
            )

            if response.status_code in (429, 500, 502, 503, 504):
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = int(retry_after)

                last_error = f"HTTP {response.status_code}"
                time.sleep(wait)
                continue

            response.raise_for_status()
            return response.json()

        except (requests.Timeout, requests.ConnectionError) as error:
            last_error = str(error)
            time.sleep(wait)

    raise RuntimeError(
        f"API недоступен после {MAX_ATTEMPTS} попыток: {last_error}"
    )


def get_target_areas(connection, counters):
    """Регионы из исторического набора -> их id в справочнике hh."""
    rows = connection.execute("""
        SELECT DISTINCT region_name
        FROM historical_vacancies
        WHERE region_name IS NOT NULL
    """).fetchall()

    wanted = {row[0] for row in rows}

    if not wanted:
        raise RuntimeError(
            "Таблица historical_vacancies пуста: "
            "сначала запустите load_historical.py"
        )

    countries = api_get(AREAS_URL)

    russia = next(
        country for country in countries
        if country["name"] == "Россия"
    )

    areas = {
        region["name"]: region["id"]
        for region in russia["areas"]
        if region["name"] in wanted
    }

    counters["missing_regions"] = sorted(wanted - set(areas))

    if counters["missing_regions"]:
        print(
            "Регионы из истории, не найденные в справочнике hh:",
            counters["missing_regions"]
        )

    return areas


# ---------- сохранение ----------

def save_items(
    connection,
    items,
    counters,
    search_region_name,
    search_area_id
):
    for vacancy in items:
        employer = vacancy.get("employer") or {}
        salary = vacancy.get("salary") or {}
        area = vacancy.get("area") or {}
        experience = vacancy.get("experience") or {}
        employment_form = vacancy.get("employment_form") or {}

        vacancy_id = vacancy.get("id")

        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO api_vacancies (
                vacancy_id, name, employer_id, employer_name,
                area_id, area_name,
                salary_from, salary_to, salary_currency, salary_gross,
                published_at, created_at,
                professional_roles, experience, employment_form,
                work_format, work_schedule_by_days,
                alternate_url, loaded_at
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                vacancy_id,
                vacancy.get("name"),
                employer.get("id"),
                employer.get("name"),
                area.get("id"),
                area.get("name"),
                salary.get("from"),
                salary.get("to"),
                salary.get("currency"),
                salary.get("gross"),
                vacancy.get("published_at"),
                vacancy.get("created_at"),
                list_to_text(vacancy.get("professional_roles")),
                experience.get("name"),
                employment_form.get("name"),
                list_to_text(vacancy.get("work_format")),
                list_to_text(vacancy.get("work_schedule_by_days")),
                vacancy.get("alternate_url"),
                now_iso()
            )
        )

        if vacancy_id is not None:
            link_cursor = connection.execute(
                """
                INSERT OR IGNORE INTO api_vacancy_regions (
                    vacancy_id,
                    region_name,
                    search_area_id,
                    linked_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    vacancy_id,
                    search_region_name,
                    str(search_area_id),
                    now_iso()
                )
            )

            if link_cursor.rowcount == 1:
                counters["region_links_inserted"] += 1

        counters["received"] += 1

        if cursor.rowcount == 1:
            counters["inserted"] += 1


def fetch_window(
    connection,
    area_id,
    region_name,
    start,
    end,
    counters
):
    """Загружает вакансии региона за [start; end], дробя переполненные окна."""
    params = {
        "area": area_id,
        "per_page": PER_PAGE,
        "page": 0,
        "order_by": "publication_time",
        "date_from": api_time(start),
        "date_to": api_time(end),
    }

    data = api_get(URL, params)
    found = data["found"]

    if found > MAX_DEPTH and (end - start) > MIN_WINDOW:
        middle = start + (end - start) / 2

        fetch_window(
            connection, area_id, region_name,
            start, middle, counters
        )
        fetch_window(
            connection, area_id, region_name,
            middle, end, counters
        )
        return

    if found > MAX_DEPTH:
        counters["truncated"] += 1

    save_items(
        connection,
        data["items"],
        counters,
        region_name,
        area_id
    )

    pages = min(data["pages"], MAX_PAGES)

    for page in range(1, pages):
        params["page"] = page
        time.sleep(PAUSE_SECONDS)

        page_data = api_get(URL, params)

        save_items(
            connection,
            page_data["items"],
            counters,
            region_name,
            area_id
        )

    connection.commit()
    time.sleep(PAUSE_SECONDS)


# ---------- основной запуск ----------

def get_last_success(connection):
    row = connection.execute(
        "SELECT last_success_to FROM load_state WHERE source = ?",
        (SOURCE_NAME,)
    ).fetchone()

    return row[0] if row else None


def set_last_success(connection, value):
    connection.execute(
        """
        INSERT INTO load_state (source, last_success_to)
        VALUES (?, ?)
        ON CONFLICT(source)
        DO UPDATE SET last_success_to = excluded.last_success_to
        """,
        (SOURCE_NAME, value)
    )
    connection.commit()


def load_vacancies():
    started_at = now_iso()
    run_to = datetime.now().astimezone()

    counters = {
        "received": 0,
        "inserted": 0,
        "region_links_inserted": 0,
        "truncated": 0,
        "missing_regions": [],
    }

    date_from_text = ""
    date_to_text = run_to.isoformat()
    connection = None

    try:
        if not token:
            raise RuntimeError("В .env не найден HH_ACCESS_TOKEN")

        create_database()

        connection = sqlite3.connect(DB_PATH)
        ensure_service_tables(connection)

        last_success = get_last_success(connection)

        if last_success:
            run_from = (
                datetime.fromisoformat(last_success)
                - timedelta(minutes=OVERLAP_MINUTES)
            )
        else:
            run_from = run_to - timedelta(hours=INITIAL_LOOKBACK_HOURS)

        date_from_text = run_from.isoformat()

        print("Период загрузки:", date_from_text, "->", date_to_text)

        areas = get_target_areas(connection, counters)

        for region_name, area_id in areas.items():
            before = counters["inserted"]
            links_before = counters["region_links_inserted"]

            fetch_window(
                connection,
                area_id,
                region_name,
                run_from,
                run_to,
                counters
            )

            print(
                f"{region_name}: добавлено вакансий "
                f"{counters['inserted'] - before}, "
                f"новых связей "
                f"{counters['region_links_inserted'] - links_before}"
            )

        set_last_success(connection, date_to_text)

        finished_at = now_iso()

        print()
        print("Получено вакансий:", counters["received"])
        print("Добавлено новых:", counters["inserted"])
        print(
            "Добавлено связей вакансия-регион:",
            counters["region_links_inserted"]
        )
        print(
            "Переполненных окон (потеря данных):",
            counters["truncated"]
        )

        write_log_table(
            started_at, finished_at, "success",
            date_from_text, date_to_text, counters
        )
        write_log_csv(
            started_at, finished_at, "success",
            counters["received"], counters["inserted"],
            (
                f"truncated_windows={counters['truncated']}; "
                f"region_links_inserted="
                f"{counters['region_links_inserted']}"
            )
        )

    except Exception as error:
        finished_at = now_iso()

        print("Ошибка:", error)

        if connection is not None:
            connection.rollback()

        write_log_table(
            started_at, finished_at, "error",
            date_from_text, date_to_text, counters, str(error)
        )
        write_log_csv(
            started_at, finished_at, "error",
            counters["received"], counters["inserted"], str(error)
        )

    finally:
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    load_vacancies()
