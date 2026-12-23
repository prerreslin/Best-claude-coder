@echo off
setlocal
set PY="%~dp0.venv\Scripts\python.exe"
if not exist %PY% (where /q py && set "PY=py -3" || set "PY=python")
%PY% "%~dp0remote.py" %*
