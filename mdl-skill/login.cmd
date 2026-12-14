@echo off
setlocal
title MDL_Skill - Moodle login
chcp 65001 >nul
where py.exe >nul 2>nul
if errorlevel 1 goto python
py -3 -X utf8 "%~dp0scripts\mdl.py" login
goto done
:python
python -X utf8 "%~dp0scripts\mdl.py" login
:done
set "result=%errorlevel%"
if not "%result%"=="0" echo Login failed. Check the message above and your Python 3.10+ installation.
pause
exit /b %result%
