@echo off
REM Work through a file of goals unattended.
REM
REM   auto.cmd goals.txt C:\path\to\repo
REM   auto.cmd goals.txt .              (uses the current directory)
REM
REM The router starts itself if it is not already running, a rate-limit spike
REM waits rather than aborting the run, and one failing goal does not stop the
REM rest. Progress is journalled to <repo>\.freecoder\autopilot.jsonl so an
REM unattended run can be reviewed afterwards.
REM
REM Requires a clean git tree - every run prints the baseline commit, so the
REM whole thing is one `git reset --hard` away from undone.

setlocal
if "%~1"=="" (
  echo usage: auto.cmd ^<goals-file^> [repo] [max-turns]
  echo   goals file: one goal per line, # comments ignored
  exit /b 2
)
set GOALS=%~1
set REPO=%~2
if "%REPO%"=="" set REPO=.
set TURNS=%~3
if "%TURNS%"=="" set TURNS=60

cd /d "%~dp0freecoder"
python -m freerouter.cli auto "%GOALS%" --repo "%REPO%" --max-turns %TURNS%
endlocal
