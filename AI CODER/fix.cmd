@echo off
REM Background test-and-fix loop: run tests, patch failures, commit or revert.
REM
REM   fix.cmd .              "python -m pytest -q"
REM   fix.cmd C:\myproject   "npm test"          5
REM   fix.cmd .              "python -m pytest -q" 3
REM
REM Requires router.cmd to be running. Requires a git repo with no uncommitted
REM changes to tracked files - it will tell you exactly what's in the way.
REM
REM On success: one commit per fix. On failure: tracked files reverted, no
REM commit, untracked files untouched.

setlocal
if "%~1"=="" goto usage
if "%~2"=="" goto usage
set REPO=%~1
set TESTCMD=%~2
set ATTEMPTS=%~3
if "%ATTEMPTS%"=="" set ATTEMPTS=3

cd /d "%~dp0freecoder"
python -m freerouter.cli job --repo "%REPO%" --test "%TESTCMD%" --max-attempts %ATTEMPTS%
goto :eof

:usage
REM carets escape < > only outside quotes; inside quotes they would print literally
echo usage: fix.cmd ^<repo^> "test command" [max-attempts]
echo   e.g. fix.cmd . "python -m pytest -q"
exit /b 2
