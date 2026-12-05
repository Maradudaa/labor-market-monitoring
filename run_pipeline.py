import subprocess
import sys
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent

STEPS = [
    (
        "Загрузка новых вакансий из API hh.ru",
        BASE_DIR / "src" / "load_hh_api_v2.py",
    ),
    (
        "Подготовка данных и обновление витрин",
        BASE_DIR / "src" / "prepare_data_v2.py",
    ),
    (
        "Обновление прогноза",
        BASE_DIR / "models" / "forecast_models.py",
    ),
]


def run_step(title: str, script_path: Path) -> None:
    if not script_path.exists():
        raise FileNotFoundError(f"Не найден файл: {script_path}")

    print(f"\n{'=' * 60}")
    print(title)
    print(f"{'=' * 60}")

    result = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=BASE_DIR,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"Этап завершился с ошибкой: {title}"
        )


def main() -> None:
    print("Запуск пайплайна мониторинга рынка труда")

    for title, script_path in STEPS:
        run_step(title, script_path)

    print(f"\n{'=' * 60}")
    print("Пайплайн успешно завершён")
    print(f"{'=' * 60}")
    print("Обновлены:")
    print("- актуальные данные API hh.ru")
    print("- подготовленный слой stg_vacancies")
    print("- витрины mart_daily и mart_weekly")
    print("- результаты контроля качества")
    print("- прогноз на следующую неделю")


if __name__ == "__main__":
    main()
