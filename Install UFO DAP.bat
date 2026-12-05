@echo off
rem One-time setup: checks Python, installs the packages UFO DAP needs, offers ffmpeg and a desktop shortcut.
rem Safe to run again (for example after an update).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install.ps1"
if errorlevel 1 pause
