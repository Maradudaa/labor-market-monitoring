"""
Предобработка данных.

Сырые таблицы (historical_vacancies, api_vacancies, api_vacancy_regions)
    -> stg_vacancies  (единый чистый вид; для API зерно vacancy x region)
    -> mart_daily     (число вакансий: день x регион x специализация)
    -> mart_weekly    (то же по полным неделям)
    -> dim_role_map   (справочник: роль API -> специализация, строится автоматически)
    -> dq_results     (результаты проверок качества, копятся от запуска к запуску)

Запуск: python src/prepare_data_v2.py
Повторный запуск безопасен: производные таблицы пересобираются заново.
"""

import sqlite3
from datetime import datetime

import pandas as pd
import requests

from db import DB_PATH


AREAS_URL = "https://api.hh.ru/areas"
HEADERS = {"HH-User-Agent": "LaborMarketMonitoring/1.0 (maradudinaula@gmail.com)"}

STALE_HOURS = 48          # после скольки часов без новых вакансий API данные считаем устаревшими
DT_FORMAT = "%Y-%m-%d %H:%M:%S"
D_FORMAT = "%Y-%m-%d"

RUN_AT = datetime.now().strftime(DT_FORMAT)
checks = []


def check(name, source, value, ok=None):
    """Запоминает результат проверки. ok=None означает «справочная цифра»."""
    status = "info" if ok is None else ("ok" if ok else "fail")
    checks.append({
        "run_at": RUN_AT,
        "check_name": name,
        "source": source,
        "value": float(value),
        "status": status,
    })


# ---------- справочник регионов ----------

def get_dim_area(connection):
    """area_id (город или регион hh) -> регион. Загружается один раз и хранится в базе."""
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'dim_area'"
    ).fetchone()

    if exists:
        return pd.read_sql_query("SELECT * FROM dim_area", connection)

    response = requests.get(AREAS_URL, headers=HEADERS, timeout=20)
    response.raise_for_status()

    russia = next(c for c in response.json() if c["name"] == "Россия")
    rows = []

    def walk(node, region_name):
        rows.append((node["id"], region_name))
        for child in node["areas"]:
            walk(child, region_name)

    for region in russia["areas"]:
        walk(region, region["name"])

    dim = pd.DataFrame(rows, columns=["area_id", "region_name"])
    dim.to_sql("dim_area", connection, if_exists="replace", index=False)

    return dim


# ---------- staging ----------

def prepare_historical(connection):
    df = pd.read_sql_query(
        """
        SELECT vacancy_id, creation_date, region_name, specialization
        FROM historical_vacancies
        """,
        connection
    )

    dt = pd.to_datetime(df["creation_date"], errors="coerce")

    check("rows", "historical", len(df))
    check("duplicate_ids", "historical", df["vacancy_id"].duplicated().sum(),
          df["vacancy_id"].duplicated().sum() == 0)
    check("invalid_dates", "historical", dt.isna().sum(), dt.isna().sum() == 0)
    check("missing_region", "historical", df["region_name"].isna().sum(),
          df["region_name"].isna().sum() == 0)
    check("missing_specialization", "historical", df["specialization"].isna().sum())

    out = pd.DataFrame({
        "source": "historical",
        "vacancy_id": df["vacancy_id"].astype(str),
        "published_dt": dt,
        "region_name": df["region_name"],
        "specialization": df["specialization"],
    })

    out["mapping_status"] = "source"
    out.loc[out["specialization"].isna(), "mapping_status"] = "unmapped"

    return out.dropna(subset=["published_dt"])


def build_role_map(api_roles, specializations):
    """
    Справочник: строка ролей API -> специализация из истории.

    Роль API относится к специализации, если названия совпадают или роль начинается
    с названия специализации и запятой. Так обрабатываются роли, которые hh
    расширил: «Курьер» -> «Курьер, Почтальон». Совпадение по слову не используется:
    оно бы отнесло «Системный администратор» к специализации «Администратор».
    """
    rows = []

    for role in sorted(set(api_roles.dropna())):
        matches = [
            s for s in specializations
            if role == s or role.startswith(s + ",")
        ]

        if matches:
            specialization = max(matches, key=len)
            match_type = "exact" if role == specialization else "name_extended"
        else:
            specialization, match_type = None, "unmapped"

        rows.append((role, specialization, match_type))

    return pd.DataFrame(rows, columns=["api_role", "specialization", "match_type"])


def prepare_api(connection, regions, specializations):
    """
    Готовит API-данные для staging.

    Регион берётся не из api_vacancies.area_id, а из api_vacancy_regions:
    это регион поискового запроса, по которому hh.ru вернул вакансию.

    Одна вакансия может иметь несколько регионов, поэтому в staging
    возможна одна строка vacancy_id на каждый связанный регион.
    """
    raw = pd.read_sql_query(
        """
        SELECT vacancy_id, published_at, professional_roles
        FROM api_vacancies
        """,
        connection
    )

    links = pd.read_sql_query(
        """
        SELECT vacancy_id, region_name
        FROM api_vacancy_regions
        """,
        connection
    )

    raw["vacancy_id"] = raw["vacancy_id"].astype(str)
    links["vacancy_id"] = links["vacancy_id"].astype(str)

    check("rows", "api", len(raw))
    check(
        "duplicate_ids",
        "api",
        raw["vacancy_id"].duplicated().sum(),
        raw["vacancy_id"].duplicated().sum() == 0
    )

    # Проверяем новую таблицу связей "вакансия -> регион поискового запроса".
    check("region_link_rows", "api", len(links))

    linked_ids = set(links["vacancy_id"])
    without_link = (~raw["vacancy_id"].isin(linked_ids)).sum()
    check("vacancies_without_region_link", "api", without_link)

    if len(links):
        region_counts = links.groupby("vacancy_id")["region_name"].nunique()
        multi_region = (region_counts > 1).sum()
    else:
        multi_region = 0

    check("multi_region_vacancies", "api", multi_region)

    outside_links = (~links["region_name"].isin(regions)).sum()
    check(
        "region_links_outside_history_regions",
        "api",
        outside_links,
        outside_links == 0
    )

    # В staging берём только вакансии, для которых есть связь
    # с одним из 27 регионов предметной области.
    links = links[links["region_name"].isin(regions)].copy()
    df = raw.merge(links, on="vacancy_id", how="inner")

    # Время берём как записано в API (без перевода в UTC),
    # чтобы границы суток соответствовали времени публикации.
    dt = pd.to_datetime(df["published_at"].str[:19], errors="coerce")
    check("invalid_dates", "api", dt.isna().sum(), dt.isna().sum() == 0)

    raw_dt = pd.to_datetime(raw["published_at"].str[:19], errors="coerce")
    if raw_dt.notna().any():
        hours = (pd.Timestamp.now() - raw_dt.max()).total_seconds() / 3600
        check(
            "hours_since_last_vacancy",
            "api",
            round(hours, 1),
            hours <= STALE_HOURS
        )

    # Специализация: по справочнику ролей (см. build_role_map).
    role_map = build_role_map(df["professional_roles"], specializations)
    df = df.merge(
        role_map,
        left_on="professional_roles",
        right_on="api_role",
        how="left"
    )
    df["match_type"] = df["match_type"].fillna("unmapped")

    # Coverage считаем по уникальным вакансиям, а не по vacancy-region строкам,
    # чтобы многорегиональные вакансии не получали больший вес.
    unique_scope = df.drop_duplicates(subset=["vacancy_id"])
    coverage = (
        unique_scope["specialization"].notna().mean() * 100
        if len(unique_scope)
        else 0
    )
    check("role_mapping_coverage_pct", "api", round(coverage, 2))

    # Справочная метрика: сколько исторических специализаций пока
    # не встретилось среди сопоставленных API-ролей.
    lost = set(specializations) - set(role_map["specialization"].dropna())
    check("specializations_without_api_role", "api", len(lost))

    out = pd.DataFrame({
        "source": "api",
        "vacancy_id": df["vacancy_id"].astype(str),
        "published_dt": dt.values,
        "region_name": df["region_name"].values,
        "specialization": df["specialization"].values,
        "mapping_status": df["match_type"].values,
    })

    check("staging_region_rows", "api", len(out))

    return out.dropna(subset=["published_dt"]), role_map


# ---------- витрины ----------

def build_marts(stg):
    # в витрины попадают только вакансии с известной специализацией:
    # так оба источника описывают одну и ту же группу профессий
    data = stg[stg["specialization"].notna()].copy()
    data["date"] = data["published_dt"].dt.normalize()

    daily = (
        data.groupby(["source", "date", "region_name", "specialization"])
        .size()
        .reset_index(name="vacancy_count")
    )

    # границы полных суток для каждого источника.
    # В API первые и последние сутки неполные: сбор начался в середине дня,
    # а текущий день ещё не закончился.
    limits = data.groupby("source")["date"].agg(["min", "max"])
    first = limits["min"].copy()
    last = limits["max"].copy()

    if "api" in limits.index:
        first["api"] += pd.Timedelta(days=1)
        last["api"] -= pd.Timedelta(days=1)

    start = daily["source"].map(first)
    end = daily["source"].map(last)

    daily["is_complete_day"] = (daily["date"] >= start) & (daily["date"] <= end)
    daily["week_start"] = daily["date"] - pd.to_timedelta(
        daily["date"].dt.weekday, unit="D"
    )

    # недельная витрина: только недели, целиком лежащие внутри полных суток
    full_week = (
        (daily["week_start"] >= start)
        & (daily["week_start"] + pd.Timedelta(days=6) <= end)
    )

    weekly = (
        daily[full_week]
        .groupby(["source", "week_start", "region_name", "specialization"],
                 as_index=False)["vacancy_count"]
        .sum()
    )

    return daily, weekly


def save(connection, df, name):
    out = df.copy()

    for column in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[column]):
            fmt = DT_FORMAT if column == "published_dt" else D_FORMAT
            out[column] = out[column].dt.strftime(fmt)

    out.to_sql(name, connection, if_exists="replace", index=False, chunksize=50000)


def main():
    connection = sqlite3.connect(DB_PATH)

    historical = prepare_historical(connection)
    regions = set(historical["region_name"].dropna())
    specializations = set(historical["specialization"].dropna())

    api, role_map = prepare_api(connection, regions, specializations)

    stg = pd.concat([historical, api], ignore_index=True)
    daily, weekly = build_marts(stg)

    save(connection, role_map, "dim_role_map")
    save(connection, stg, "stg_vacancies")
    save(connection, daily, "mart_daily")
    save(connection, weekly, "mart_weekly")

    pd.DataFrame(checks).to_sql(
        "dq_results", connection, if_exists="append", index=False
    )

    connection.close()

    print("Проверки качества:")
    print(pd.DataFrame(checks)[["source", "check_name", "value", "status"]]
          .to_string(index=False))

    print()
    print("stg_vacancies:", len(stg))
    print("mart_daily   :", len(daily))
    print("mart_weekly  :", len(weekly))


if __name__ == "__main__":
    main()
