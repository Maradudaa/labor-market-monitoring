import sqlite3
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st


BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "labor_market.db"

st.set_page_config(
    page_title="Мониторинг вакансий рынка труда",
    layout="wide"
)

st.title("Мониторинг динамики вакансий рынка труда")


@st.cache_data
def load_weekly():
    connection = sqlite3.connect(DB_PATH)

    df = pd.read_sql_query(
        """
        SELECT
            source,
            week_start,
            region_name,
            specialization,
            vacancy_count
        FROM mart_weekly
        ORDER BY week_start
        """,
        connection
    )

    connection.close()

    df["week_start"] = pd.to_datetime(df["week_start"])
    return df


weekly = load_weekly()

@st.cache_data
def load_forecast_results():
    selected_path = BASE_DIR / "data" / "processed" / "forecast_selected.csv"

    selected = pd.DataFrame()

    if selected_path.exists():
        selected = pd.read_csv(selected_path)

        if "week_start" in selected.columns:
            selected["week_start"] = pd.to_datetime(
                selected["week_start"],
                errors="coerce"
            )

    return selected


forecast_selected = load_forecast_results()

source_labels = {
    "historical": "Исторические данные, 2023",
    "api": "Актуальные данные API, 2026"
}

# ---------- фильтры ----------

source = st.sidebar.selectbox(
    "Источник данных",
    options=["historical", "api"],
    format_func=lambda x: source_labels[x]
)

source_df = weekly[weekly["source"] == source].copy()

regions = sorted(source_df["region_name"].dropna().unique())
specializations = sorted(source_df["specialization"].dropna().unique())

selected_regions = st.sidebar.multiselect(
    "Регион",
    options=regions,
    placeholder="Все регионы"
)

selected_specializations = st.sidebar.multiselect(
    "Специализация",
    options=specializations,
    placeholder="Все специализации"
)

filtered = source_df.copy()

if selected_regions:
    filtered = filtered[filtered["region_name"].isin(selected_regions)]

if selected_specializations:
    filtered = filtered[
        filtered["specialization"].isin(selected_specializations)
    ]

if filtered.empty:
    st.warning("Для выбранных фильтров данных нет.")
    st.stop()

# ---------- динамика ----------

trend = (
    filtered.groupby("week_start", as_index=False)["vacancy_count"]
    .sum()
    .sort_values("week_start")
)

trend["week_label"] = trend["week_start"].dt.strftime("%d.%m.%Y")

total_vacancies = int(trend["vacancy_count"].sum())
full_weeks = len(trend)

last_row = trend.iloc[-1]
last_week_count = int(last_row["vacancy_count"])

if len(trend) >= 2:
    previous_week_count = int(trend.iloc[-2]["vacancy_count"])
    if previous_week_count:
        change_pct = (
            (last_week_count - previous_week_count)
            / previous_week_count
            * 100
        )
    else:
        change_pct = None
else:
    change_pct = None

peak_row = trend.loc[trend["vacancy_count"].idxmax()]
peak_count = int(peak_row["vacancy_count"])
peak_date = peak_row["week_start"].strftime("%d.%m.%Y")

col1, col2, col3, col4 = st.columns(4)

col1.metric(
    "Вакансий за период",
    f"{total_vacancies:,}".replace(",", " ")
)

col2.metric(
    "Последняя неделя",
    f"{last_week_count:,}".replace(",", " "),
    (
        f"{change_pct:+.1f}% к предыдущей"
        if change_pct is not None
        else None
    )
)

with col3:
    st.metric(
        "Максимум за неделю",
        f"{peak_count:,}".replace(",", " ")
    )
    st.caption(f"Неделя с {peak_date}")

col4.metric(
    "Количество недель",
    full_weeks
)

st.subheader("Динамика количества вакансий")

# Делаем ось дискретной: каждая точка = одна полная неделя.
# Для длинного исторического ряда подписываем примерно каждую 4-ю неделю,
# но сами данные остаются недельными.
week_order = trend["week_label"].tolist()

if len(week_order) > 12:
    tick_values = week_order[::4]
    if week_order[-1] not in tick_values:
        tick_values.append(week_order[-1])
else:
    tick_values = week_order

line_chart = (
    alt.Chart(trend)
    .mark_line(point=True)
    .encode(
        x=alt.X(
            "week_label:N",
            title="Неделя",
            sort=week_order,
            axis=alt.Axis(
                values=tick_values,
                labelAngle=-45
            )
        ),
        y=alt.Y(
            "vacancy_count:Q",
            title="Количество вакансий",
            scale=alt.Scale(zero=False)
        ),
        tooltip=[
            alt.Tooltip(
                "week_label:N",
                title="Начало недели"
            ),
            alt.Tooltip(
                "vacancy_count:Q",
                title="Количество вакансий",
                format=","
            )
        ]
    )
    .properties(height=380)
    .interactive()
)

st.altair_chart(line_chart, use_container_width=True)

# ---------- прогноз ----------

if not forecast_selected.empty:
    source_forecast = forecast_selected[
        forecast_selected["source"] == source
    ]

    if not source_forecast.empty:
        forecast_row = source_forecast.iloc[0]

        forecast_value = int(forecast_row["forecast"])
        model_name = str(forecast_row["model"])
        forecast_week = pd.to_datetime(
            forecast_row["week_start"]
        ).strftime("%d.%m.%Y")

        model_labels = {
            "MovingAverage_2": "Скользящее среднее (2 недели)",
            "Naive": "Naive",
            "SimpleExpSmoothing": "Экспоненциальное сглаживание",
            "LinearRegression_lag4": "Линейная регрессия"
        }

        st.subheader("Прогноз")

        col_f1, col_f2, col_f3 = st.columns(3)

        col_f1.metric(
            "Количество вакансий",
            f"{forecast_value:,}".replace(",", " ")
        )

        col_f2.metric(
            "Неделя",
            forecast_week
        )

        col_f3.metric(
            "Модель",
            model_labels.get(model_name, model_name)
        )


# ---------- распределение по регионам и специализациям ----------

left, right = st.columns(2)

region_stats = (
    filtered.groupby("region_name", as_index=False)["vacancy_count"]
    .sum()
    .sort_values("vacancy_count", ascending=False)
    .head(10)
)

specialization_stats = (
    filtered.groupby("specialization", as_index=False)["vacancy_count"]
    .sum()
    .sort_values("vacancy_count", ascending=False)
    .head(10)
)

with left:
    st.subheader("Топ-10 регионов")

    region_chart = (
        alt.Chart(region_stats)
        .mark_bar()
        .encode(
            x=alt.X(
                "vacancy_count:Q",
                title="Количество вакансий"
            ),
            y=alt.Y(
                "region_name:N",
                title=None,
                sort="-x",
                axis=alt.Axis(labelLimit=260)
            ),
            tooltip=[
                alt.Tooltip(
                    "region_name:N",
                    title="Регион"
                ),
                alt.Tooltip(
                    "vacancy_count:Q",
                    title="Количество вакансий",
                    format=","
                )
            ]
        )
        .properties(height=360)
    )

    st.altair_chart(region_chart, use_container_width=True)

with right:
    st.subheader("Топ-10 специализаций")

    specialization_chart = (
        alt.Chart(specialization_stats)
        .mark_bar()
        .encode(
            x=alt.X(
                "vacancy_count:Q",
                title="Количество вакансий"
            ),
            y=alt.Y(
                "specialization:N",
                title=None,
                sort="-x",
                axis=alt.Axis(labelLimit=280)
            ),
            tooltip=[
                alt.Tooltip(
                    "specialization:N",
                    title="Специализация"
                ),
                alt.Tooltip(
                    "vacancy_count:Q",
                    title="Количество вакансий",
                    format=","
                )
            ]
        )
        .properties(height=360)
    )

    st.altair_chart(
        specialization_chart,
        use_container_width=True
    )

# ---------- таблица ----------

with st.expander("Показать недельные данные"):
    table = trend[["week_start", "vacancy_count"]].copy()
    table["week_start"] = table["week_start"].dt.strftime("%d.%m.%Y")

    table = table.rename(
        columns={
            "week_start": "Начало недели",
            "vacancy_count": "Количество вакансий"
        }
    )

    st.dataframe(
        table,
        use_container_width=True,
        hide_index=True
    )

