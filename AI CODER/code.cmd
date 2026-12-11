@echo off
REM Launch Aider through the FreeCoder router.
REM
REM   code.cmd            -> fast lane  (mechanical edits, ~80% of turns)
REM   code.cmd smart      -> smart lane (planning, debugging)
REM   code.cmd code       -> code lane  (patch generation)
REM
REM Aider takes ~60s to start on this machine (heavy litellm import). That is
REM the machine, not the tool. Launch it ONCE and stay in the session - do not
REM use it for one-shot questions. Use `ask.cmd` for those instead.

setlocal
set LANE=%1
if "%LANE%"=="" set LANE=fast

REM Point Aider at the router; the router picks the real provider.
set OPENAI_API_BASE=http://127.0.0.1:4000/v1
set OPENAI_API_KEY=freerouter-local
set AIDER_CHECK_UPDATE=0

REM --map-tokens 1024 keeps the repo map small. TPM is the binding free-tier
REM limit, so a lean context is the difference between ~360 turns and ~90.
"%USERPROFILE%\.local\bin\aider.exe" ^
  --model openai/%LANE% ^
  --map-tokens 1024 ^
  --no-stream ^
  %2 %3 %4 %5 %6 %7 %8 %9
endlocal
