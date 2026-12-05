import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
from statsmodels.tsa.holtwinters import SimpleExpSmoothing


BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "labor_market.db"
OUT_DIR = BASE_DIR / "data" / "processed"
OUT_DIR.mkdir(parents=True, exist_ok=True)

INITIAL_TRAIN_WEEKS = 20
LAG_COUNT = 4
MA_WINDOW = 2


def load_weekly_series(source: str):
    connection = sqlite3.connect(DB_PATH)

    df = pd.read_sql_query(
        """
        SELECT
            week_start,
            SUM(vacancy_count) AS vacancy_count
        FROM mart_weekly
        WHERE source = ?
        GROUP BY week_start
        ORDER BY week_start
        """,
        connection,
        params=(source,)
    )

    connection.close()

    df["week_start"] = pd.to_datetime(df["week_start"])
    df["vacancy_count"] = df["vacancy_count"].astype(float)

    return df


def mae(y_true, y_pred):
    return float(np.mean(np.abs(y_true - y_pred)))


def rmse(y_true, y_pred):
    return float(np.sqrt(np.mean((y_true - y_pred) ** 2)))


def mape(y_true, y_pred):
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)

    mask = y_true != 0

    return float(
        np.mean(
            np.abs(
                (y_true[mask] - y_pred[mask])
                / y_true[mask]
            )
        ) * 100
    )


def naive_forecast(history):
    return float(history[-1])


def moving_average_forecast(history):
    values = np.asarray(history, dtype=float)
    window = min(MA_WINDOW, len(values))
    return float(np.mean(values[-window:]))


def ses_forecast(history):
    series = pd.Series(
        np.asarray(history, dtype=float)
    )

    model = SimpleExpSmoothing(
        series,
        initialization_method="estimated"
    ).fit(optimized=True)

    return max(float(model.forecast(1).iloc[0]), 0.0)


def linear_regression_lag4_forecast(history):
    values = np.asarray(history, dtype=float)

    if len(values) <= LAG_COUNT:
        return float(values[-1])

    X = []
    y = []

    for i in range(LAG_COUNT, len(values)):
        lags = values[i - LAG_COUNT:i]
        X.append([1.0, *lags, float(i)])
        y.append(values[i])

    X = np.asarray(X, dtype=float)
    y = np.asarray(y, dtype=float)

    beta, *_ = np.linalg.lstsq(X, y, rcond=None)

    next_features = np.asarray(
        [1.0, *values[-LAG_COUNT:], float(len(values))],
        dtype=float
    )

    return max(float(next_features @ beta), 0.0)


def validate_historical(df):
    predictions = {
        "Naive": [],
        "MovingAverage_2": [],
        "SimpleExpSmoothing": [],
        "LinearRegression_lag4": [],
    }

    validation_rows = []

    for i in range(INITIAL_TRAIN_WEEKS, len(df)):
        history = df.iloc[:i]["vacancy_count"].to_numpy(dtype=float)
        actual = float(df.iloc[i]["vacancy_count"])
        week_start = df.iloc[i]["week_start"]

        current = {
            "Naive": naive_forecast(history),
            "MovingAverage_2": moving_average_forecast(history),
            "SimpleExpSmoothing": ses_forecast(history),
            "LinearRegression_lag4":
                linear_regression_lag4_forecast(history),
        }

        row = {
            "week_start": week_start,
            "actual": int(round(actual)),
        }

        for model_name, forecast in current.items():
            predictions[model_name].append(forecast)
            row[model_name] = int(round(forecast))

        validation_rows.append(row)

    y_true = df.iloc[
        INITIAL_TRAIN_WEEKS:
    ]["vacancy_count"].to_numpy(dtype=float)

    metrics_rows = []

    for model_name, y_pred in predictions.items():
        y_pred = np.asarray(y_pred, dtype=float)

        metrics_rows.append({
            "model": model_name,
            "MAE": mae(y_true, y_pred),
            "RMSE": rmse(y_true, y_pred),
            "MAPE_pct": mape(y_true, y_pred),
        })

    metrics = pd.DataFrame(metrics_rows)
    metrics = metrics.sort_values(
        "MAPE_pct",
        ascending=True
    ).reset_index(drop=True)

    validation = pd.DataFrame(validation_rows)

    return metrics, validation


def main():
    historical = load_weekly_series("historical")
    api = load_weekly_series("api")

    if len(historical) <= INITIAL_TRAIN_WEEKS:
        raise RuntimeError(
            "Недостаточно исторических данных для валидации."
        )

    metrics, validation = validate_historical(historical)

    best_model = metrics.iloc[0]["model"]

    if best_model != "MovingAverage_2":
        print(
            "Предупреждение: лучшая модель изменилась:",
            best_model
        )

    # Исторический прогноз — только для проверки работы модели
    historical_history = historical[
        "vacancy_count"
    ].to_numpy(dtype=float)

    historical_next_week = (
        historical["week_start"].max()
        + pd.Timedelta(days=7)
    )

    historical_forecast = int(
        round(
            moving_average_forecast(
                historical_history
            )
        )
    )

    # Актуальный прогноз по API.
    # Используем две последние ПОЛНЫЕ недели из mart_weekly.
    if len(api) < MA_WINDOW:
        raise RuntimeError(
            "Для актуального прогноза необходимо "
            "минимум две полные недели API."
        )

    api_history = api["vacancy_count"].to_numpy(dtype=float)

    api_next_week = (
        api["week_start"].max()
        + pd.Timedelta(days=7)
    )

    api_forecast = int(
        round(
            moving_average_forecast(api_history)
        )
    )

    selected_forecast = pd.DataFrame([
        {
            "source": "historical",
            "week_start": historical_next_week,
            "model": "MovingAverage_2",
            "forecast": historical_forecast,
            "selection_metric": "MAPE_pct",
            "MAPE_pct": float(
                metrics.loc[
                    metrics["model"] == "MovingAverage_2",
                    "MAPE_pct"
                ].iloc[0]
            ),
        },
        {
            "source": "api",
            "week_start": api_next_week,
            "model": "MovingAverage_2",
            "forecast": api_forecast,
            "selection_metric": "MAPE_pct",
            "MAPE_pct": float(
                metrics.loc[
                    metrics["model"] == "MovingAverage_2",
                    "MAPE_pct"
                ].iloc[0]
            ),
        }
    ])

    metrics.to_csv(
        OUT_DIR / "forecast_metrics.csv",
        index=False,
        encoding="utf-8-sig"
    )

    validation.to_csv(
        OUT_DIR / "forecast_validation.csv",
        index=False,
        encoding="utf-8-sig"
    )

    selected_forecast.to_csv(
        OUT_DIR / "forecast_selected.csv",
        index=False,
        encoding="utf-8-sig"
    )

    print("ИСТОРИЧЕСКАЯ ВАЛИДАЦИЯ")
    print("Количество недель:", len(historical))
    print(
        "Количество walk-forward прогнозов:",
        len(historical) - INITIAL_TRAIN_WEEKS
    )

    print("\nМЕТРИКИ")
    print(metrics.round(2).to_string(index=False))

    print("\nАКТУАЛЬНЫЕ ПОЛНЫЕ НЕДЕЛИ API")
    print(
        api.tail(2).to_string(
            index=False
        )
    )

    print("\nАКТУАЛЬНЫЙ ПРОГНОЗ")
    print("Модель: MovingAverage_2")
    print(
        "Неделя:",
        api_next_week.date()
    )
    print(
        "Прогноз:",
        api_forecast
    )


if __name__ == "__main__":
    main()
