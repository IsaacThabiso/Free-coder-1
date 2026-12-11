@echo off
REM The window you actually USE FreeCoder from.
REM
REM router.cmd runs the engine - it only logs requests and you never type into
REM it. This opens a normal prompt with the commands listed and PATH set, so
REM `fc ask ...` just works from anywhere.

setlocal
cd /d "%~dp0"
set FCDIR=%~dp0freecoder
doskey fc=python -m freerouter.cli $*

cls
echo.
echo   ============================================================
echo     F R E E C O D E R          type commands here
echo   ============================================================
echo.
echo   ASK IT SOMETHING
echo     fc ask fast   ^<question^>      quick, Groq, ~1s
echo     fc ask pro    ^<question^>      best free model, ~3s
echo     fc chat                        conversation with memory
echo.
echo   MAKE IT WRITE CODE   (needs a git repo with nothing uncommitted)
echo     fc build "add X to y.py with tests" --repo C:\path\to\repo
echo     fc build "..." --repo ... --mode plan     plan only, changes nothing
echo     fc build "..." --repo ... --mode manual   asks before each step
echo.
echo   RUN IT UNATTENDED
echo     fc auto goals.txt --repo C:\path --hours 8 --resume
echo     fc watch  --repo C:\path        what is it doing now
echo     fc stop   --repo C:\path        finish current step and exit
echo     fc pause / fc resume
echo.
echo   OTHER
echo     fc status                      quota left, which model each lane uses
echo     fc ideas    --repo C:\path      propose work (never executes it)
echo     fc research ^<url^>              read a page
echo     fc image    ^<prompt^>           generate an image
echo     fc probe                       check models against live catalogs
echo.
echo   ------------------------------------------------------------
echo   The router starts by itself. Undo any run with the baseline
echo   commit it prints:  git reset --hard ^<baseline^>
echo   Full guide: HANDOVER.md
echo   ------------------------------------------------------------
echo.

cd /d "%FCDIR%"
cmd /k
