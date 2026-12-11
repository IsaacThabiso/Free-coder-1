@echo off
REM One-shot question through the router - instant, unlike launching Aider.
REM
REM   ask.cmd fast  how do I reverse a list in python
REM   ask.cmd smart why is my recursion blowing the stack
cd /d "%~dp0freecoder"
python -m freerouter.cli ask %*
