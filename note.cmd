@echo off
rem Launcher (Windows): starts note with the project's venv Python.
"%~dp0.venv\Scripts\python.exe" "%~dp0note_tui.py" %*
