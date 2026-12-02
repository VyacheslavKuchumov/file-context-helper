@echo off
py -3 "%~dp0file-context" %*
exit /b %errorlevel%
