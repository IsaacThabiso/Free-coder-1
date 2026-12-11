@echo off
REM FreeCoder dashboard - opens as an app window, not a browser tab.
REM
REM Chrome and Edge both support --app=URL, which gives a chromeless window with
REM its own taskbar entry. It looks and behaves like a native app but costs
REM nothing extra: no Electron, no bundled runtime, no 200 MB download. On a
REM machine with 5.5 GB of disk free that is the difference between shipping
REM this and not.
REM
REM Falls back to the default browser if neither is installed.

setlocal
set URL=http://127.0.0.1:4000/

REM Bring the router up if it is not already answering.
powershell -NoProfile -Command ^
  "try{$null=Invoke-WebRequest 'http://127.0.0.1:4000/health' -TimeoutSec 3 -UseBasicParsing;exit 0}catch{exit 1}" >nul 2>&1
if errorlevel 1 (
  echo Starting the router...
  start "FreeCoder router" /min cmd /c "%~dp0router.cmd"
  powershell -NoProfile -Command ^
    "for($i=0;$i -lt 45;$i++){try{$null=Invoke-WebRequest 'http://127.0.0.1:4000/health' -TimeoutSec 2 -UseBasicParsing;exit 0}catch{Start-Sleep 2}};exit 1" >nul 2>&1
)

set CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe
set CHROME86=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe
set EDGE=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe
set EDGE64=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe

if exist "%CHROME%"   goto :chrome
if exist "%CHROME86%" goto :chrome86
if exist "%EDGE64%"   goto :edge64
if exist "%EDGE%"     goto :edge
start "" "%URL%"
goto :done

:chrome
start "" "%CHROME%" --app=%URL% --window-size=1180,820
goto :done
:chrome86
start "" "%CHROME86%" --app=%URL% --window-size=1180,820
goto :done
:edge64
start "" "%EDGE64%" --app=%URL% --window-size=1180,820
goto :done
:edge
start "" "%EDGE%" --app=%URL% --window-size=1180,820

:done
endlocal
