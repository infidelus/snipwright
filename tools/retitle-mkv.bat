@echo off
rem Start the .mkv retitling tool with Snipwright's own Python,
rem so it has PySide6 and Snipwright's code without anything else installed.
set "HERE=%~dp0"
set "PY=%HERE%..\.venv\Scripts\pythonw.exe"
if exist "%PY%" (
    start "" "%PY%" "%HERE%retitle-mkv.py"
) else (
    start "" pythonw "%HERE%retitle-mkv.py"
)
