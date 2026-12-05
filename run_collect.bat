@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
if not exist logs mkdir logs
python src\load_hh_api_v2.py >> logs\scheduler_output.txt 2>&1
