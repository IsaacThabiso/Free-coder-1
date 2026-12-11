@echo off
REM Quota headroom, lane readiness, and turns served in the last 5 hours.
cd /d "%~dp0freecoder"
python -m freerouter.cli status
