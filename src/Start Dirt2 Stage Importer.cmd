@echo off
rem Starts the Dirt2 Stage Importer window (PowerShell + WinForms, no install needed).
powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -File "%~dp0Dirt2_Stage_Importer.ps1" %*
if errorlevel 1 pause
