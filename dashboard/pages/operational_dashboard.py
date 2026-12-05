import sqlite3
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st


BASE_DIR = Path(__file__).resolve().parents[2]
DB_PATH = BASE_DIR / "data" / "labor_market.db"

st.set_page_config(
    page_title="Операционный мониторинг",
    layout="wide"
)

st.title("Операционный мониторинг системы")


@st.cache_data
def load_data():
    connection = sqlite3.connect(DB_PATH)

    api_summary = pd.read_sql_query(
        """
        SELECT
            COUNT(*) AS vacancies,
            MAX(published_at) AS last_publication,
            MAX(loaded_at) AS last_loaded_at
        FROM api_vacancies
        """,
        connection
    )

    load_log = pd.read_sql_query(
        """
        SELECT
            id,
            source,
            started_at,
            finished_at,
            status,
            rows_received,
            rows_inserted,
            truncated_windows,
            missing_regions,
            error
        FROM load_log
        ORDER BY id
        """,
        connection
    )

    dq = pd.read_sql_query(
        """
        SELECT
            rowid,
            run_at,
            source,
            check_name,
            value,
            status
        FROM dq_results
        ORDER BY rowid
        """,
        connection
    )

    connection.close()

    return api_summary, load_log, dq


api_summary, load_log, dq = load_data()

# ---------- подготовка ----------

if not load_log.empty:
    load_log["finished_at_dt"] = pd.to_datetime(
        load_log["finished_at"],
        errors="coerce"
    )

if not dq.empty:
    dq["run_at_dt"] = pd.to_datetime(
        dq["run_at"],
        errors="coerce"
    )

latest_status = (
    load_log.iloc[-1]["status"]
    if not load_log.empty
    else "нет данных"
)

success_count = (
    int((load_log["status"] == "success").sum())
    if not load_log.empty
    else 0
)

error_count = (
    int((load_log["status"] == "error").sum())
    if not load_log.empty
    else 0
)

api_count = int(api_summary.iloc[0]["vacancies"])

last_publication_raw = api_summary.iloc[0]["last_publication"]
last_publication = pd.to_datetime(
    last_publication_raw,
    errors="coerce"
)

if pd.notna(last_publication):
    last_publication_text = last_publication.strftime("%d.%m.%Y %H:%M")
else:
    last_publication_text = "нет данных"

if not dq.empty:
    latest_run = dq["run_at"].iloc[-1]
    latest_dq = dq[dq["run_at"] == latest_run].copy()
    dq_fail_count = int((latest_dq["status"] == "fail").sum())
else:
    latest_run = None
    latest_dq = pd.DataFrame()
    dq_fail_count = 0

# ---------- показатели ----------

col1, col2, col3, col4, col5 = st.columns(5)

col1.metric(
    "Вакансий в API-хранилище",
    f"{api_count:,}".replace(",", " ")
)

col2.metric(
    "Последняя публикация",
    last_publication_text
)

col3.metric(
    "Успешных загрузок",
    success_count
)

col4.metric(
    "Ошибок загрузки",
    error_count
)

col5.metric(
    "DQ-проверок со статусом fail",
    dq_fail_count
)

if latest_status == "success":
    st.success("Последний запуск загрузки завершён успешно.")
elif latest_status == "error":
    st.error("Последний запуск загрузки завершён с ошибкой.")
else:
    st.info("Информация о последнем запуске отсутствует.")

# ---------- история загрузок ----------

st.subheader("История загрузок API")

api_runs = load_log[load_log["source"] == "hh_api"].copy()

if not api_runs.empty:
    chart_data = api_runs.dropna(subset=["finished_at_dt"]).copy()

    load_chart = (
        alt.Chart(chart_data)
        .mark_bar()
        .encode(
            x=alt.X(
                "finished_at_dt:T",
                title="Время завершения загрузки",
                axis=alt.Axis(format="%d.%m %H:%M")
            ),
            y=alt.Y(
                "rows_inserted:Q",
                title="Добавлено новых вакансий"
            ),
            color=alt.Color(
                "status:N",
                title="Статус",
                scale=alt.Scale(
                    domain=["success", "error"],
                    range=["#2E7D32", "#C62828"]
                )
            ),
            tooltip=[
                alt.Tooltip(
                    "finished_at_dt:T",
                    title="Завершение",
                    format="%d.%m.%Y %H:%M"
                ),
                alt.Tooltip(
                    "status:N",
                    title="Статус"
                ),
                alt.Tooltip(
                    "rows_received:Q",
                    title="Получено"
                ),
                alt.Tooltip(
                    "rows_inserted:Q",
                    title="Добавлено"
                ),
                alt.Tooltip(
                    "truncated_windows:Q",
                    title="Переполненных окон"
                )
            ]
        )
        .properties(height=320)
    )

    st.altair_chart(load_chart, use_container_width=True)
else:
    st.info("Журнал загрузок API пока пуст.")

# ---------- DQ ----------

st.subheader("Последняя проверка качества данных")

if not latest_dq.empty:
    status_order = {"fail": 0, "ok": 1, "info": 2}

    latest_dq["sort_key"] = latest_dq["status"].map(status_order).fillna(3)

    dq_table = (
        latest_dq.sort_values(
            ["sort_key", "source", "check_name"]
        )
        [["source", "check_name", "value", "status"]]
        .rename(
            columns={
                "source": "Источник",
                "check_name": "Проверка",
                "value": "Значение",
                "status": "Статус"
            }
        )
    )

    st.dataframe(
        dq_table,
        use_container_width=True,
        hide_index=True
    )

    if dq_fail_count == 0:
        st.success(
            "В последнем запуске DQ нет проверок со статусом fail."
        )
    else:
        st.warning(
            f"В последнем запуске DQ обнаружено проверок fail: "
            f"{dq_fail_count}."
        )
else:
    st.info("Результаты DQ-проверок отсутствуют.")

# ---------- последние запуски ----------

with st.expander("Последние запуски загрузки"):
    recent = load_log.tail(15).copy()

    if not recent.empty:
        recent = recent[
            [
                "source",
                "finished_at",
                "status",
                "rows_received",
                "rows_inserted",
                "truncated_windows",
                "error"
            ]
        ].rename(
            columns={
                "source": "Источник",
                "finished_at": "Завершение",
                "status": "Статус",
                "rows_received": "Получено",
                "rows_inserted": "Добавлено",
                "truncated_windows": "Переполненных окон",
                "error": "Ошибка"
            }
        )

        st.dataframe(
            recent,
            use_container_width=True,
            hide_index=True
        )
