@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Manage-LabWiFi.ps1" -Action Compare
pause
