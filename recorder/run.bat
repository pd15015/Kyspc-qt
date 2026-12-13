@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

set "LAP=%LOCALAPPDATA%"
set "PF=%ProgramFiles%"
set "PF86=%ProgramFiles(x86)%"
set "PYW="
set "PY="

if not exist "%~dp0sermon_recorder.pyw" goto :missing_pyw

call :select_python
if defined PYW goto :launch
if defined PY goto :launch

echo.
echo   Python 을 찾지 못했습니다.
echo   - install.bat 을 먼저 실행해 주세요.
echo   - 방금 설치하셨다면 PC 를 한 번 재부팅한 뒤 다시 실행해 보세요.
echo.
where choice >nul 2>nul
if errorlevel 1 goto :give_up
choice /c YN /n /m "   지금 install.bat 을 실행할까요? (Y=실행, N=종료) "
if errorlevel 2 goto :give_up
call "%~dp0install.bat"
call :select_python

:launch
if defined PYW goto :start_pyw
if defined PY goto :start_py
goto :give_up

:start_pyw
start "" "%PYW%" "%~dp0sermon_recorder.pyw"
exit /b 0

:start_py
start "" "%PY%" "%~dp0sermon_recorder.pyw"
exit /b 0

:give_up
echo.
echo   install.bat 을 실행한 뒤 다시 시도해 주세요.
echo.
pause
exit /b 1

:missing_pyw
echo.
echo   sermon_recorder.pyw 파일이 없습니다. ZIP 을 다시 풀어 주세요.
echo.
pause
exit /b 1

rem ---------- 내부 함수 ----------
rem install.bat 과 같은 기준(실행 + 3.9 이상 + tkinter, 스토어 별칭 제외)으로 찾는다.
:select_python
set "PYW="
set "PY="
for %%R in ("%LAP%\Programs\Python" "%PF%" "%PF86%") do if not defined PYW call :scan_root "%%~R"
if defined PYW goto :eof
for /f "delims=" %%P in ('py -3 -c "import tkinter,sys;print(sys.executable)" 2^>nul') do if not defined PYW call :use_cand "%%~P"
if defined PYW goto :eof
for /f "delims=" %%P in ('where pythonw 2^>nul') do if not defined PYW call :where_py "%%P"
if defined PYW goto :eof
for /f "delims=" %%P in ('where python 2^>nul') do if not defined PYW call :where_py "%%P"
goto :eof

:scan_root
if not exist "%~1" goto :eof
for /f "delims=" %%D in ('dir /b /ad /o-n "%~1\Python3*" 2^>nul') do if not defined PYW call :check_dir "%~1\%%D"
goto :eof

:check_dir
if not exist "%~1\python.exe" goto :eof
"%~1\python.exe" -c "import tkinter" >nul 2>nul
if errorlevel 1 goto :eof
if not defined PYW if exist "%~1\pythonw.exe" set "PYW=%~1\pythonw.exe"
if not defined PYW if not defined PY set "PY=%~1\python.exe"
goto :eof

:use_cand
if not exist "%~1" goto :eof
if not defined PYW if exist "%~dp1pythonw.exe" set "PYW=%~dp1pythonw.exe"
if not defined PYW if not defined PY set "PY=%~1"
goto :eof

:where_py
set "SEG=%~1"
set "SEG=%SEG:\Microsoft\WindowsApps\=%"
if not "%SEG%"=="%~1" goto :eof
if not exist "%~dp1python.exe" goto :eof
"%~dp1python.exe" -c "import tkinter" >nul 2>nul
if errorlevel 1 goto :eof
if not defined PYW if exist "%~dp1pythonw.exe" set "PYW=%~dp1pythonw.exe"
if not defined PYW if not defined PY set "PY=%~dp1python.exe"
goto :eof
