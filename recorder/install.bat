@echo off
chcp 65001 >nul
setlocal EnableExtensions
title KYSPC 설교 녹음기 설치
cd /d "%~dp0"

set "LAP=%LOCALAPPDATA%"
set "PF=%ProgramFiles%"
set "PF86=%ProgramFiles(x86)%"
set "PYEXE="
set "FFEXE="

echo ============================================
echo   KYSPC 설교 녹음기 설치
echo   (방송실 Windows PC에서 한 번만 실행하세요)
echo ============================================
echo.

if not exist "%~dp0sermon_recorder.pyw" goto :missing_files

rem ---------- 1) Python ----------
call :detect_python
if defined PYEXE goto :python_ok

echo [1/3] 사용할 수 있는 Python 3 이 없습니다. 자동 설치를 시작합니다...
echo       (인터넷 필요, 5~10분. "이 앱이 변경하도록 허용" 창이 뜨면 [예])
echo.
where winget >nul 2>nul
if errorlevel 1 goto :python_manual
winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
echo.
call :detect_python
if not defined PYEXE goto :python_manual

:python_ok
echo [1/3] Python 확인됨 [%PYEXE%]

rem ---------- 2) ffmpeg ----------
echo.
echo [2/3] ffmpeg 를 확인하는 중...
call :detect_ffmpeg
if defined FFEXE goto :ffmpeg_ok

echo [2/3] ffmpeg 가 아직 없습니다. 자동 설치를 시작합니다...
echo.
where winget >nul 2>nul
if errorlevel 1 goto :ffmpeg_skip
winget install -e --id Gyan.FFmpeg --accept-package-agreements --accept-source-agreements
echo.
call :detect_ffmpeg
if defined FFEXE goto :ffmpeg_ok

:ffmpeg_skip
echo   ffmpeg 를 자동으로 설치하지 못했습니다.
echo   https://www.gyan.dev/ffmpeg/builds/ 에서 받아 이 폴더에 bin\ffmpeg.exe 로 넣어 주세요.
echo   (프로그램은 실행되지만 녹음 변환·업로드에 ffmpeg 가 필요합니다.)
echo.
goto :shortcut

:ffmpeg_ok
echo [2/3] ffmpeg 확인됨 [%FFEXE%]
echo.

rem ---------- 3) 바탕화면 바로가기 ----------
:shortcut
echo [3/3] 바탕화면 바로가기를 만드는 중...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws=New-Object -ComObject WScript.Shell; $desk=[Environment]::GetFolderPath('Desktop'); $s=$ws.CreateShortcut((Join-Path $desk 'KYSPC 설교 녹음기.lnk')); $s.TargetPath='%~dp0run.bat'; $s.WorkingDirectory='%~dp0'; $s.WindowStyle=7; $s.Description='KYSPC 설교 녹음기'; $s.IconLocation='%SystemRoot%\System32\shell32.dll,138'; $s.Save()"
if errorlevel 1 goto :shortcut_fail
echo   바탕화면에 [KYSPC 설교 녹음기] 바로가기를 만들었습니다.
goto :finish

:shortcut_fail
echo   바로가기를 만들지 못했습니다. run.bat 을 직접 실행하셔도 됩니다.

:finish
echo.
echo ============================================
echo   설치가 끝났습니다.
echo   1) 바탕화면의 [KYSPC 설교 녹음기]를 더블클릭
echo   2) 입력 장치에서 믹서를 고르고 [입력 테스트]로 소리 확인
echo   3) 자동 예약(월~금 05:30~06:15)이 기본으로 켜져 있습니다
echo ============================================
echo.
pause
exit /b 0

:missing_files
echo.
echo   sermon_recorder.pyw 파일이 이 폴더에 없습니다.
echo   ZIP 을 풀 때 4개 파일이 같은 폴더에 있어야 합니다.
echo   (install.bat, run.bat, sermon_recorder.pyw, README.md)
echo.
pause
exit /b 1

:python_manual
echo.
echo   Python 자동 설치를 끝내지 못했습니다.
echo   1) https://www.python.org/downloads/windows/ 에서 Python 3.12 를 받아 실행하세요.
echo   2) 설치 첫 화면에서 [Add python.exe to PATH] 를 꼭 체크하세요.
echo   3) 설치가 끝나면 이 install.bat 을 다시 더블클릭하세요.
echo.
pause
exit /b 1

rem ---------- 내부 함수 ----------
rem 진짜 Python 판별: 실제 실행 + 3.9 이상 + tkinter. Windows 스토어의 가짜 별칭(Microsoft\WindowsApps)은 제외.
:detect_python
set "PYEXE="
for %%R in ("%LAP%\Programs\Python" "%PF%" "%PF86%") do if not defined PYEXE call :scan_python_root "%%~R"
if defined PYEXE goto :eof
for /f "delims=" %%P in ('py -3 -c "import tkinter,sys;print(sys.executable)" 2^>nul') do if not defined PYEXE call :use_python "%%~P"
if defined PYEXE goto :eof
for /f "delims=" %%P in ('where python 2^>nul') do if not defined PYEXE call :use_python "%%P"
goto :eof

:scan_python_root
if not exist "%~1" goto :eof
for /f "delims=" %%D in ('dir /b /ad /o-n "%~1\Python3*" 2^>nul') do if not defined PYEXE call :use_python "%~1\%%D\python.exe"
goto :eof

:use_python
set "CAND=%~1"
if not exist "%CAND%" goto :eof
set "SEG=%CAND:\Microsoft\WindowsApps\=%"
if not "%SEG%"=="%CAND%" goto :eof
"%CAND%" -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>nul
if errorlevel 1 goto :eof
"%CAND%" -c "import tkinter" >nul 2>nul
if errorlevel 1 goto :eof
set "PYEXE=%CAND%"
goto :eof

:detect_ffmpeg
set "FFEXE="
if exist "%~dp0bin\ffmpeg.exe" call :check_local_ffmpeg
if defined FFEXE goto :eof
ffmpeg -version >nul 2>nul
if not errorlevel 1 set "FFEXE=ffmpeg"
if defined FFEXE goto :eof
if defined LAP for /f "delims=" %%F in ('dir /b /s "%LAP%\Microsoft\WinGet\Packages\ffmpeg.exe" 2^>nul') do if not defined FFEXE set "FFEXE=%%F"
if defined FFEXE goto :eof
if defined PF for /f "delims=" %%F in ('dir /b /s "%PF%\WinGet\Packages\ffmpeg.exe" 2^>nul') do if not defined FFEXE set "FFEXE=%%F"
if defined FFEXE goto :eof
if exist "C:\ffmpeg\bin\ffmpeg.exe" set "FFEXE=C:\ffmpeg\bin\ffmpeg.exe"
goto :eof

:check_local_ffmpeg
"%~dp0bin\ffmpeg.exe" -version >nul 2>nul
if not errorlevel 1 set "FFEXE=%~dp0bin\ffmpeg.exe"
goto :eof
