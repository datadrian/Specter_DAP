@echo off
rem Starts UFO DAP in its own window (no console). Closing the window stops it.
cd /d "%~dp0"
start "" pythonw -m ufodap %*
