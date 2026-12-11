@echo off
REM Start the FreeCoder router. Leave this window open.
REM Boots in ~3s and idles around 25 MB.
cd /d "%~dp0freecoder"
python -m freerouter.cli serve 4000 2
