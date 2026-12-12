@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem ---- pythonw 찾기 (PATH → 사용자 설치 폴더 → Program Files) ----
set "PYW="
where pythonw >nul 2>nul && set "PYW=pythonw"

if not defined PYW (
  for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%D\pythonw.exe" set "PYW=%%D\pythonw.exe"
  )
)
if not defined PYW (
  for /d %%D in ("%ProgramFiles%\Python3*") do (
    if exist "%%D\pythonw.exe" set "PYW=%%D\pythonw.exe"
  )
)
if not defined PYW (
  where py >nul 2>nul && set "PYW=py"
)

if not defined PYW (
  echo Python 을 찾지 못했습니다. install.bat 을 먼저 실행해 주세요.
  pause
  exit /b 1
)

if /i "%PYW%"=="py" (
  start "" py -w "%~dp0sermon_recorder.pyw"
) else (
  start "" "%PYW%" "%~dp0sermon_recorder.pyw"
)
