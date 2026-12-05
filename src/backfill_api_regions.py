"""
Одноразовое заполнение api_vacancy_regions для уже накопленных API-вакансий.

Что делает:
1. Создаёт таблицу api_vacancy_regions, если её ещё нет.
2. Строит справочник area_id -> субъект РФ по /areas hh.ru.
3. Для старых записей api_vacancies, у которых area однозначно относится
   к одному из 27 исторических регионов, создаёт связь вакансия -> регион.

Важно:
- Скрипт НЕ изменяет api_vacancies.
- Зарубежные и другие неоднозначные area не угадываются и остаются без связи.
- Более точные связи для новых и повторно найденных вакансий будет добавлять
  обновлённый load_hh_api_v2.py.
"""

import sqlite3

import requests

from db import DB_PATH, create_database


AREAS_URL = "https://api.hh.ru/areas"
HEADERS = {
    "HH-User-Agent": "LaborMarketMonitoring/1.0 (maradudinaula@gmail.com)"
}


def build_area_map():
    response = requests.get(
        AREAS_URL,
        headers=HEADERS,
        timeout=20
    )
    response.raise_for_status()

    russia = next(
        country
        for country in response.json()
        if country["name"] == "Россия"
    )

    result = {}

    def walk(node, region_name):
        result[str(node["id"])] = region_name

        for child in node.get("areas", []):
            walk(child, region_name)

    for region in russia["areas"]:
        walk(region, region["name"])

    return result


def main():
    create_database()

    connection = sqlite3.connect(DB_PATH)

    historical_regions = {
        row[0]
        for row in connection.execute(
            """
            SELECT DISTINCT region_name
            FROM historical_vacancies
            WHERE region_name IS NOT NULL
            """
        ).fetchall()
    }

    area_map = build_area_map()

    rows = connection.execute(
        """
        SELECT vacancy_id, area_id
        FROM api_vacancies
        """
    ).fetchall()

    inserted = 0
    skipped = 0

    for vacancy_id, area_id in rows:
        region_name = area_map.get(str(area_id))

        if region_name not in historical_regions:
            skipped += 1
            continue

        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO api_vacancy_regions (
                vacancy_id,
                region_name,
                search_area_id,
                linked_at
            )
            VALUES (?, ?, ?, datetime('now'))
            """,
            (
                str(vacancy_id),
                region_name,
                str(area_id)
            )
        )

        if cursor.rowcount == 1:
            inserted += 1

    connection.commit()

    total_links = connection.execute(
        "SELECT COUNT(*) FROM api_vacancy_regions"
    ).fetchone()[0]

    distinct_vacancies = connection.execute(
        """
        SELECT COUNT(DISTINCT vacancy_id)
        FROM api_vacancy_regions
        """
    ).fetchone()[0]

    connection.close()

    print("Добавлено связей:", inserted)
    print("Пропущено неоднозначных / вне области:", skipped)
    print("Всего связей в api_vacancy_regions:", total_links)
    print("Вакансий хотя бы с одной связью:", distinct_vacancies)


if __name__ == "__main__":
    main()
