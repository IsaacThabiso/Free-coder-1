@echo off
REM Full agent pipeline: explore -> plan -> code -> test -> verify.
REM
REM   build.cmd "add a median function with tests"              AUTO   (default)
REM   build.cmd -p "add a median function with tests"           PLAN   (changes nothing)
REM   build.cmd -m "add a median function with tests"           MANUAL (approve each step)
REM   build.cmd --from-plan                                     run a plan saved by -p
REM   build.cmd --from-plan -m                                  run it, approving each step
REM
REM Runs against the CURRENT directory. The router must be up (router.cmd).
setlocal
set REPO=%CD%
cd /d "%~dp0freecoder"
python -m freerouter.cli build %* --repo "%REPO%"
endlocal
