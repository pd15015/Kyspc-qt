@echo off
chcp 65001 >nul
setlocal
title KYSPC 설교 녹음기 설치
cd /d "%~dp0"

echo ============================================
echo   KYSPC 설교 녹음기 설치
echo   (방송실 Windows PC에서 한 번만 실행하세요)
echo ============================================
echo.

rem ---------- 1) Python ----------
where python >nul 2>nul
if errorlevel 1 (
  echo [1/3] Python 이 없습니다. 자동으로 설치합니다...
  winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
  if errorlevel 1 (
    echo.
    echo   Python 자동 설치에 실패했습니다.
    echo   https://www.python.org/downloads/windows/ 에서 설치한 뒤 이 파일을 다시 실행해 주세요.
    echo.
    pause
    exit /b 1
  )
) else (
  echo [1/3] Python 확인됨
)

rem ---------- 2) ffmpeg ----------
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo [2/3] ffmpeg 가 없습니다. 자동으로 설치합니다...
  winget install -e --id Gyan.FFmpeg --accept-package-agreements --accept-source-agreements
  if errorlevel 1 (
    echo.
    echo   ffmpeg 자동 설치에 실패했습니다.
    echo   https://www.gyan.dev/ffmpeg/builds/ 에서 받아 이 폴더 안에 bin\ffmpeg.exe 로 넣어 주셔도 됩니다.
    echo.
    pause
    exit /b 1
  )
) else (
  echo [2/3] ffmpeg 확인됨
)

rem ---------- 3) 바탕화면 바로가기 ----------
echo [3/3] 바탕화면 바로가기를 만드는 중...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws=New-Object -ComObject WScript.Shell; $desk=[Environment]::GetFolderPath('Desktop'); $s=$ws.CreateShortcut((Join-Path $desk 'KYSPC 설교 녹음기.lnk')); $s.TargetPath='%~dp0run.bat'; $s.WorkingDirectory='%~dp0'; $s.WindowStyle=7; $s.Description='KYSPC 설교 녹음기'; $s.IconLocation='%SystemRoot%\System32\shell32.dll,138'; $s.Save()"

if errorlevel 1 (
  echo   바로가기를 만들지 못했습니다. run.bat 을 직접 실행하셔도 됩니다.
) else (
  echo   바탕화면에 [KYSPC 설교 녹음기] 바로가기를 만들었습니다.
)

echo.
echo ============================================
echo   설치가 끝났습니다.
echo   1) 바탕화면의 [KYSPC 설교 녹음기]를 더블클릭
echo   2) 입력 장치에서 믹서를 고르고 [입력 테스트]로 소리 확인
echo   3) 자동 예약(월~금 05:30~06:15)이 기본으로 켜져 있습니다
echo ============================================
echo.
pause
