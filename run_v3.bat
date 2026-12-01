@echo off
cd /d "%~dp0"
python -m pip install -r requirements.txt
python -m streamlit run dashboard_v3.py
pause
