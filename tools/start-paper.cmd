@echo off
REM Thabrew - PAPER bot launcher (bypasses PowerShell execution policy).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-paper.ps1"
