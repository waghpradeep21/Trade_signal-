@echo off
rem Alerts only, no dashboard. Do NOT run this together with the dashboard.
cd /d "%~dp0"
python smt_engine.py --feed upstox
pause
