#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KYSPC 설교 녹음기 — 방송실 Windows PC용 (모던 웹 UI · v2)

  · 믹서(또는 오디오 인터페이스)의 소리를 64kbps 모노 MP3로 녹음
  · 녹음이 끝나면 `KYSPC 날샘 묵상` 앱의 구글 드라이브 `KYSPC_설교음성` 폴더에
    `YYYY-MM-DD.mp3` 이름으로 자동 업로드 (날샘 앱이 자동으로 연결)
  · 월~금 05:30~06:15 자동 녹음 예약 (요일·시간 수정 가능)
  · 앱을 켜 둔 채 자정이 지나도 설교 날짜가 자동으로 '오늘'로 넘어감
  · 앱을 켜면 입력 신호(레벨)를 자동으로 한 번 확인해 녹음 탭에 표시
  · 녹음 파일은 PC의 recordings 폴더에도 백업

구조
  · 이 파일 하나가 127.0.0.1:17823 에 작은 로컬 HTTP 서버를 열고,
    HTML/CSS/JS 화면(아래 INDEX_HTML)을 내보낸다.
  · 실행하면 Windows의 Edge 또는 Chrome 을 `--app=` 모드(창 크기 540x760)로 띄워
    네이티브 데스크톱 앱처럼 보이게 한다. 둘 다 없으면 기본 브라우저로 연다.
  · 바탕화면 아이콘을 다시 눌러도 새 프로세스가 생기지 않고 기존 창이 다시 열린다.

필요한 것: Python 3.9+ , ffmpeg
설치: install.bat 더블클릭 1회 → 바탕화면 `KYSPC 설교 녹음기` 바로가기
"""

import argparse
import ctypes
import glob
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import deque
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- 기본 설정

APP_NAME = "KYSPC 설교 녹음기"
APP_VERSION = "2.1"
HOST = "127.0.0.1"
PORT = 17823
PORT_TRIES = 10                 # 17823 이 다른 프로그램에 잡혀 있으면 17824~ 로 시도
WINDOW_W, WINDOW_H = 540, 760

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
REC_DIR = os.path.join(APP_DIR, "recordings")
TMP_DIR = os.path.join(APP_DIR, "temp")
LOG_DIR = os.path.join(APP_DIR, "logs")

API_URL = ("https://script.google.com/macros/s/"
           "AKfycbxkFwQuIu40hHgkooojK-wKchpWXSZMr-o_RZn1PbbqIUmN0LVYBHBlvuu3QpIJXw/exec")
DEFAULT_PIN = "15015"

BITRATE = "64k"          # 45분 ≈ 21MB (Apps Script 50MB 제한 안)
SAMPLE_RATE = "44100"
CHANNELS = "1"
BITRATE_BPS = 64000      # 예상 파일 크기 계산용
MAX_UPLOAD_MB = 32       # 이보다 크면 64k 모노 mp3로 다시 인코딩
MAX_BODY_MB = 600        # 브라우저에서 올리는 원본 파일 상한

DAY_NAMES = ["월", "화", "수", "목", "금", "토", "일"]        # datetime.weekday() 0=월
DAY_FULL = ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"]

MIME_BY_EXT = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".aac": "audio/aac",
}

LEVEL_RE = re.compile(r"M:\s*(-?\d+(?:\.\d+)?)")
MEAN_RE = re.compile(r"mean_volume:\s*(-?[\d.]+)\s*dB")
PEAK_RE = re.compile(r"max_volume:\s*(-?[\d.]+)\s*dB")

CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'; "
       "form-action 'none'; frame-ancestors 'none'")


class ApiError(RuntimeError):
    """화면(브라우저)에 그대로 보여 줄 오류."""


def default_config():
    return {
        "device": "",
        "alt_device": "",
        "pin": DEFAULT_PIN,
        "api_url": API_URL,
        "schedule": {
            "enabled": True,
            "days": [0, 1, 2, 3, 4],     # 월~금
            "start": "05:30",
            "end": "06:15",
        },
        "last_auto_date": "",
        "window": [WINDOW_W, WINDOW_H],
    }


def merge_config(base, loaded):
    """기본값 위에 저장된 값을 덮어쓴다(키가 빠져도 안전)."""
    out = dict(base)
    for k, v in (loaded or {}).items():
        if k == "schedule" and isinstance(v, dict):
            sch = dict(base["schedule"])
            sch.update({kk: vv for kk, vv in v.items() if kk in sch})
            out["schedule"] = sch
        else:
            out[k] = v
    return out


def load_config(path=None):
    path = path or CONFIG_PATH
    cfg = default_config()
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = merge_config(cfg, json.load(f))
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return cfg


def save_config(cfg, path=None):
    path = path or CONFIG_PATH
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def ensure_dirs():
    for d in (REC_DIR, TMP_DIR, LOG_DIR):
        os.makedirs(d, exist_ok=True)


# ------------------------------------------------------------------ ffmpeg

def _run_flags():
    """콘솔 창이 깜빡이지 않게 한다(Windows)."""
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return subprocess.CREATE_NO_WINDOW
    return 0


def _find_exe_under(base, exe):
    try:
        return glob.glob(os.path.join(base, "**", "bin", exe), recursive=True)
    except Exception:
        return []


def find_ffmpeg():
    """ffmpeg 실행 파일을 찾는다(설치 폴더 → PATH → winget 폴더 순)."""
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    # install.bat 이 자동으로 내려받아 두는 bin\ffmpeg.exe 를 가장 먼저 쓴다.
    candidates = [
        os.path.join(APP_DIR, "bin", exe),
        os.path.join(APP_DIR, exe),
        os.path.join(APP_DIR, "ffmpeg", "bin", exe),
    ]
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(which)
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates += _find_exe_under(
                os.path.join(local, "Microsoft", "WinGet", "Packages"), exe)
        for base in (
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            if base and os.path.isdir(base):
                for name in ("ffmpeg", "ffmpeg*"):
                    candidates += glob.glob(os.path.join(base, name, "bin", exe))
                    candidates += glob.glob(os.path.join(base, name, "**", "bin", exe),
                                            recursive=False)
        candidates += [r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\ffmpeg\ffmpeg.exe"]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return exe   # PATH 에 있을 것으로 기대하고 그대로 시도


def match_device_name(devices, want, alt=""):
    """DirectShow 장치 목록에서 이름을 맞춘다: 정확한 이름 → 대체 이름(alt) 순."""
    want = (want or "").strip()
    alt = (alt or "").strip()
    for d in devices or []:
        if want and d.get("name") == want:
            return d.get("name", ""), d.get("alt", "")
    if alt:
        for d in devices or []:
            if d.get("alt") == alt:
                return d.get("name", ""), d.get("alt", "")
    return "", ""


def ffmpeg_available(ffmpeg=None):
    ffmpeg = ffmpeg or find_ffmpeg()
    try:
        p = subprocess.run([ffmpeg, "-hide_banner", "-version"],
                           capture_output=True, timeout=15, creationflags=_run_flags())
        return p.returncode == 0
    except Exception:
        return False


DEVICE_RE = re.compile(r'"([^"]+)"\s*\((audio|video)\)')
ALT_RE = re.compile(r'Alternative name\s+"([^"]+)"', re.IGNORECASE)


def parse_devices(text):
    """ffmpeg -list_devices 출력에서 오디오 입력 장치만 뽑는다."""
    devices = []
    last_index = None
    for line in str(text or "").splitlines():
        if "alternative name" in line.lower():
            m = ALT_RE.search(line)
            if m and last_index is not None and last_index < len(devices):
                devices[last_index]["alt"] = m.group(1)
            last_index = None
            continue
        m = DEVICE_RE.search(line)
        if not m:
            continue
        if m.group(2) == "audio":
            name = m.group(1).strip()
            if name and all(d["name"] != name for d in devices):
                devices.append({"name": name, "alt": ""})
                last_index = len(devices) - 1
            else:
                last_index = None
        else:
            last_index = None
    return devices


def list_audio_devices(ffmpeg=None, timeout=25):
    """DirectShow 오디오 입력 장치 목록. 실패하면 RuntimeError."""
    ffmpeg = ffmpeg or find_ffmpeg()
    cmd = [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_run_flags())
    except FileNotFoundError:
        raise RuntimeError("ffmpeg 를 찾을 수 없습니다. install.bat 을 먼저 실행해 주세요.")
    except subprocess.TimeoutExpired:
        raise RuntimeError("장치 목록을 읽는 데 시간이 너무 오래 걸립니다.")
    text = (p.stderr or b"").decode("utf-8", "replace")
    if "dshow" not in text.lower():
        text = (p.stdout or b"").decode("utf-8", "replace") + text
    return parse_devices(text)


# ------------------------------------------------------------------- 시간

def hhmm_to_minutes(value):
    m = re.match(r"^\s*(\d{1,2})\s*[:.]\s*(\d{1,2})\s*$", str(value or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return h * 60 + mi
    return None


def normalize_hhmm(value, fallback):
    mins = hhmm_to_minutes(value)
    if mins is None:
        return fallback
    return "%02d:%02d" % (mins // 60, mins % 60)


def in_schedule_window(schedule, now):
    """지금이 예약 시간대(요일 포함) 안인지."""
    if not schedule or not schedule.get("enabled"):
        return False
    days = [int(d) for d in (schedule.get("days") or []) if str(d).isdigit()]
    start = hhmm_to_minutes(schedule.get("start"))
    end = hhmm_to_minutes(schedule.get("end"))
    if start is None or end is None or start == end:
        return False
    cur = now.hour * 60 + now.minute
    if end > start:
        return now.weekday() in days and start <= cur < end
    # 자정을 넘는 구간(예: 23:50~00:20)
    if cur >= start:
        return now.weekday() in days
    if cur < end:
        return ((now.weekday() - 1) % 7) in days
    return False


def should_auto_start(schedule, now, last_auto_date):
    """자동 녹음을 시작해야 하는가(그날 한 번만)."""
    if not in_schedule_window(schedule, now):
        return False
    return str(last_auto_date or "") != now.strftime("%Y-%m-%d")


def next_run_at(schedule, now):
    """다음 자동 녹음 시작 시각(datetime) 또는 None."""
    if not schedule or not schedule.get("enabled"):
        return None
    days = [int(d) for d in (schedule.get("days") or []) if str(d).isdigit()]
    start = hhmm_to_minutes(schedule.get("start"))
    if start is None or not days:
        return None
    for delta in range(0, 8):
        d = now.date() + timedelta(days=delta)
        if d.weekday() not in days:
            continue
        cand = datetime(d.year, d.month, d.day, start // 60, start % 60)
        if cand > now:
            return cand
    return None


def next_run_label(schedule, now):
    nxt = next_run_at(schedule, now)
    if not nxt:
        return None
    days_ahead = (nxt.date() - now.date()).days
    if days_ahead == 0:
        day_txt = "오늘"
    elif days_ahead == 1:
        day_txt = "내일"
    else:
        day_txt = DAY_FULL[nxt.weekday()]
    return {
        "at": nxt.strftime("%Y-%m-%dT%H:%M"),
        "label": "%s %s" % (day_txt, nxt.strftime("%H:%M")),
        "inSec": int(max(0, (nxt - now).total_seconds())),
    }


# ----------------------------------------------------------------- 녹음기

class RecordingError(RuntimeError):
    pass


def device_score(name):
    """자동 선택 점수 — 믹서·라인 입력을 마이크보다 먼저 고른다."""
    low = str(name or "").lower()
    score = 0
    for k in ("line", "스테레오", "stereo", "mix", "aux", "interface", "라인"):
        if k in low:
            score += 2
    if "usb" in low:
        score += 1
    if any(k in low for k in ("마이크", "mic", "microphone")):
        score -= 3
    return score


class Recorder(object):
    """ffmpeg dshow 로 세그먼트를 이어 붙여 MP3 한 파일을 만든다.
    일시정지 = 현재 세그먼트 종료, 재개 = 새 세그먼트 시작 → 마지막에 concat.
    녹음 중 음량은 ffmpeg ebur128 필터가 0.1초마다 찍는 값을 읽어 화면에 보낸다.
    """

    def __init__(self, ffmpeg, device, date_str, tmp_dir=TMP_DIR):
        self.ffmpeg = ffmpeg
        self.device = device
        self.date_str = date_str
        self.tmp_dir = tmp_dir
        os.makedirs(tmp_dir, exist_ok=True)
        self.parts = []
        self.proc = None
        self._stderr = deque(maxlen=40)
        self._reader = None
        self.started_at = None
        self.accumulated = 0.0      # 일시정지 전까지 누적 초
        self.seg_started = None
        self.paused = False
        self.level_db = None
        self.level_at = 0.0
        self.level_peak = -120.0
        self.meter_ok = True

    # --- 내부 -------------------------------------------------------
    def _drain(self, pipe):
        try:
            for raw in iter(pipe.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                self._stderr.append(line)
                if "M:" in line:
                    m = LEVEL_RE.search(line)
                    if m:
                        try:
                            db = float(m.group(1))
                            if -90.0 <= db <= 6.0:
                                self.level_db = db
                                self.level_at = time.monotonic()
                                if db > self.level_peak:
                                    self.level_peak = db
                        except ValueError:
                            pass
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _input_args(self):
        return ["-f", "dshow", "-i", "audio=%s" % self.device]

    def _segment_cmd(self, path, meter):
        cmd = [self.ffmpeg, "-hide_banner", "-y"]
        cmd += ["-loglevel", "info" if meter else "warning"]
        cmd += self._input_args()
        cmd += ["-ac", CHANNELS, "-ar", SAMPLE_RATE]
        if meter:
            cmd += ["-af", "ebur128"]
        cmd += ["-c:a", "libmp3lame", "-b:a", BITRATE, path]
        return cmd

    def _spawn_segment(self, meter):
        idx = len(self.parts) + 1
        path = os.path.join(self.tmp_dir, "%s_part%02d.mp3" % (self.date_str, idx))
        self._stderr.clear()
        try:
            proc = subprocess.Popen(
                self._segment_cmd(path, meter),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=_run_flags(),
            )
        except FileNotFoundError:
            raise RecordingError("ffmpeg 를 실행할 수 없습니다: %s" % self.ffmpeg)
        self.proc = proc
        self._reader = threading.Thread(target=self._drain, args=(proc.stderr,),
                                        daemon=True)
        self._reader.start()
        self.parts.append(path)
        self.seg_started = time.monotonic()
        # 장치 이름이 틀리면 ffmpeg 가 곧바로 죽는다 → 1.5초 뒤 확인
        time.sleep(1.5)
        if proc.poll() is not None:
            msg = " / ".join(list(self._stderr)[-3:]) or "알 수 없는 오류"
            try:
                os.remove(path)
            except Exception:
                pass
            if self.parts and self.parts[-1] == path:
                self.parts.pop()
            self.proc = None
            self.seg_started = None
            raise RecordingError(
                "녹음을 시작하지 못했습니다.\n입력 장치 이름을 확인해 주세요.\n\n%s" % msg)

    def _start_segment(self):
        # 1) 음량 미터 포함 → 실패하면 2) 미터 없이 다시 시도
        try:
            self._spawn_segment(True)
            self.meter_ok = True
            return
        except RecordingError as first:
            meter_msg = str(first)
        self.meter_ok = False
        try:
            self._spawn_segment(False)
        except RecordingError:
            raise RecordingError(meter_msg)
        self._stderr.append("음량 미터 없이 녹음합니다.")

    def _stop_segment(self):
        if self.seg_started:
            self.accumulated += max(0.0, time.monotonic() - self.seg_started)
            self.seg_started = None
        proc = self.proc
        self.proc = None
        if not proc:
            return
        try:
            if proc.poll() is None and proc.stdin:
                proc.stdin.write(b"q")     # 정상 종료 → mp3 마무리 기록
                proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass

    # --- 공개 -------------------------------------------------------
    def start(self):
        if self.proc:
            return
        self.started_at = datetime.now()
        self.paused = False
        self.level_peak = -120.0
        self._start_segment()

    def pause(self):
        if not self.proc:
            return
        self._stop_segment()
        self.paused = True
        self.level_db = None

    def resume(self):
        if self.proc or not self.parts:
            return
        self.paused = False
        self._start_segment()

    def is_running(self):
        return self.proc is not None

    def elapsed(self):
        total = self.accumulated
        if self.seg_started:
            total += max(0.0, time.monotonic() - self.seg_started)
        return total

    def last_stderr(self, n=5):
        return list(self._stderr)[-n:]

    def level(self):
        """(현재 dB, 피크 dB) — 갱신이 2초 넘게 없으면 조용한 것으로 본다."""
        if not self.proc or self.paused:
            return None, None
        if self.level_db is None or (time.monotonic() - self.level_at) > 2.0:
            return None, self.level_peak if self.level_peak > -120 else None
        return self.level_db, self.level_peak

    def size_bytes(self):
        total = 0
        for p in list(self.parts):
            try:
                total += os.path.getsize(p)
            except Exception:
                pass
        return total

    def stop(self, out_path):
        """녹음을 끝내고 out_path 로 mp3 한 파일을 만든다."""
        self._stop_segment()
        parts = [p for p in self.parts if os.path.isfile(p) and os.path.getsize(p) > 1024]
        if not parts:
            raise RecordingError("녹음된 소리가 없습니다.\n입력 장치와 케이블을 확인해 주세요.")
        try:
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            concat_parts(self.ffmpeg, parts, out_path)
        finally:
            for p in self.parts:
                try:
                    os.remove(p)
                except Exception:
                    pass
        return out_path


def concat_parts(ffmpeg, parts, out_path):
    """mp3 세그먼트를 이어 붙인다. 실패하면 다시 인코딩해서라도 붙인다."""
    if len(parts) == 1:
        shutil.move(parts[0], out_path)
        return out_path
    list_path = os.path.join(os.path.dirname(out_path), "_concat_list.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        for p in parts:
            safe = p.replace("\\", "/").replace("'", "'\\''")
            f.write("file '%s'\n" % safe)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error",
           "-f", "concat", "-safe", "0", "-i", list_path,
           "-c", "copy", "-y", out_path]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=600, creationflags=_run_flags())
        ok = p.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024
    except Exception:
        ok = False
    if not ok:
        cmd2 = [ffmpeg, "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", list_path,
                "-ac", CHANNELS, "-ar", SAMPLE_RATE,
                "-c:a", "libmp3lame", "-b:a", BITRATE, "-y", out_path]
        p2 = subprocess.run(cmd2, capture_output=True, timeout=1800, creationflags=_run_flags())
        if p2.returncode != 0 or not os.path.isfile(out_path):
            tail = (p2.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
            raise RecordingError("녹음 파일을 합치지 못했습니다.\n%s" % " / ".join(tail))
    try:
        os.remove(list_path)
    except Exception:
        pass
    return out_path


def audio_duration(ffmpeg, path, timeout=30):
    """파일 길이(초). ffprobe 가 없으면 0."""
    ffprobe = os.path.join(os.path.dirname(ffmpeg),
                           "ffprobe.exe" if os.name == "nt" else "ffprobe")
    if not os.path.isfile(ffprobe):
        ffprobe = shutil.which("ffprobe") or ffprobe
    try:
        p = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, timeout=timeout, creationflags=_run_flags())
        return float((p.stdout or b"0").decode().strip() or 0)
    except Exception:
        return 0.0


def input_test(ffmpeg, device, seconds=5, timeout=60, on_level=None, input_args=None):
    """입력 레벨 확인 — 몇 초 동안 소리를 재어 평균/최대 음량을 돌려준다.
    on_level(dB) 를 주면 재는 동안 0.1초마다 부른다(화면의 실시간 미터).
    input_args 는 테스트용 입력 지정(기본: DirectShow 장치).
    """
    src = list(input_args) if input_args else ["-f", "dshow", "-i", "audio=%s" % device]
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "info"] + src + [
           "-t", str(seconds), "-af", "volumedetect,ebur128", "-f", "null", "-"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                creationflags=_run_flags())
    except Exception as e:
        raise RecordingError("입력 테스트 실패: %s" % e)
    lines = deque(maxlen=400)
    try:
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            lines.append(line)
            if on_level and "M:" in line:
                m = LEVEL_RE.search(line)
                if m:
                    try:
                        db = float(m.group(1))
                        if -90.0 <= db <= 6.0:
                            on_level(db)
                    except ValueError:
                        pass
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RecordingError("입력 테스트가 끝나지 않습니다.")
    except Exception as e:
        raise RecordingError("입력 테스트 실패: %s" % e)
    text = "\n".join(lines)
    mean = MEAN_RE.search(text)
    peak = PEAK_RE.search(text)
    if not mean and not peak:
        tail = list(lines)[-4:]
        raise RecordingError("소리를 읽지 못했습니다.\n%s" % " / ".join(tail))
    return {
        "mean": float(mean.group(1)) if mean else None,
        "max": float(peak.group(1)) if peak else None,
    }


# ------------------------------------------------------------------ 업로드

class UploadError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Apps Script 는 302 로 결과 주소를 준다 → 직접 따라가서 본문을 읽는다."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_follow(url, data, timeout, headers):
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers=headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        resp = opener.open(req, timeout=timeout)
        return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            location = e.headers.get("Location")
            if not location:
                raise UploadError("서버가 결과 주소를 주지 않았습니다 (HTTP %s)" % e.code)
            get_req = urllib.request.Request(location, headers={
                "User-Agent": "kyspc-sermon-recorder/" + APP_VERSION})
            resp2 = urllib.request.build_opener().open(get_req, timeout=timeout)
            return resp2.status, resp2.read()
        detail = (e.read() or b"")[:400].decode("utf-8", "replace")
        raise UploadError("서버 오류 HTTP %s\n%s" % (e.code, detail))


def upload_audio(api_url, pin, date_str, file_path, sermon_title="", timeout=900, log=None):
    """Apps Script doPost 로 mp3 를 올린다. 성공하면 응답 dict 를 돌려준다."""
    size = os.path.getsize(file_path)
    if size <= 0:
        raise UploadError("파일이 비어 있습니다: %s" % file_path)
    with open(file_path, "rb") as f:
        b64 = __import__("base64").b64encode(f.read()).decode("ascii")
    payload = {
        "action": "upload_audio",
        "pin": str(pin),
        "date": date_str,
        "filename": os.path.basename(file_path),
        "mimeType": MIME_BY_EXT.get(os.path.splitext(file_path)[1].lower(), "audio/mpeg"),
        "base64": b64,
        "sermonTitle": sermon_title or "",
    }
    body = json.dumps(payload).encode("utf-8")
    if log:
        log("업로드 시작: %s (%.1fMB)" % (os.path.basename(file_path), size / 1048576.0))
    try:
        status, raw = _open_follow(api_url, body, timeout, {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "kyspc-sermon-recorder/" + APP_VERSION,
        })
    except urllib.error.URLError as e:
        raise UploadError("인터넷 연결을 확인해 주세요.\n%s" % e.reason)
    except TimeoutError:
        raise UploadError("업로드 시간이 초과되었습니다. 파일은 PC에 저장되어 있습니다.")

    text = (raw or b"").decode("utf-8", "replace").strip()
    if not text:
        raise UploadError("서버 응답이 비어 있습니다 (HTTP %s)" % status)
    try:
        data = json.loads(text)
    except Exception:
        head = text[:300].replace("\n", " ")
        raise UploadError("서버 응답을 이해하지 못했습니다.\n%s" % head)
    if not data.get("ok"):
        raise UploadError(data.get("error") or "업로드가 거부되었습니다.")
    return data


def check_connection(api_url, timeout=60):
    """서버 연결 확인 (doPost action=ping)."""
    body = json.dumps({"action": "ping"}).encode("utf-8")
    try:
        status, raw = _open_follow(api_url, body, timeout, {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "kyspc-sermon-recorder/" + APP_VERSION,
        })
    except urllib.error.URLError as e:
        raise UploadError("인터넷 연결을 확인해 주세요. (%s)" % e.reason)
    try:
        data = json.loads((raw or b"{}").decode("utf-8", "replace"))
    except Exception:
        raise UploadError("서버 응답을 이해하지 못했습니다. (HTTP %s)" % status)
    if not data.get("ok"):
        raise UploadError(data.get("error") or "서버 응답 오류")
    return data


def ensure_mp3(ffmpeg, src, date_str, log=None):
    """올릴 파일을 recordings/YYYY-MM-DD.mp3 로 맞춘다(필요하면 64k 모노로 변환)."""
    os.makedirs(REC_DIR, exist_ok=True)
    dst = os.path.join(REC_DIR, "%s.mp3" % date_str)
    ext = os.path.splitext(src)[1].lower()
    size = os.path.getsize(src)
    same = os.path.abspath(src) == os.path.abspath(dst)
    if ext == ".mp3" and size <= MAX_UPLOAD_MB * 1024 * 1024:
        if not same:
            shutil.copy2(src, dst)
        return dst
    if log:
        log("64kbps 모노 mp3 로 변환합니다…")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-i", src, "-ac", CHANNELS, "-ar", SAMPLE_RATE,
           "-c:a", "libmp3lame", "-b:a", BITRATE, dst]
    p = subprocess.run(cmd, capture_output=True, timeout=3600, creationflags=_run_flags())
    if p.returncode != 0 or not os.path.isfile(dst):
        tail = (p.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
        raise RecordingError("mp3 로 변환하지 못했습니다.\n%s" % " / ".join(tail))
    return dst


# ------------------------------------------------------------------ Windows

def prevent_sleep():
    if os.name != "nt":
        return
    try:
        # ES_CONTINUOUS | ES_SYSTEM_REQUIRED — 녹음 중 PC가 잠들지 않게
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    except Exception:
        pass


def allow_sleep():
    if os.name != "nt":
        return
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
    except Exception:
        pass


def startup_shortcut_path():
    appdata = os.environ.get("APPDATA", "")
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu",
                        "Programs", "Startup", "KYSPC 설교 녹음기.lnk")


def windows_startup_enabled():
    try:
        return os.path.isfile(startup_shortcut_path())
    except Exception:
        return False


def set_windows_startup(enable=True):
    if os.name != "nt":
        raise RuntimeError("Windows 에서만 사용할 수 있습니다.")
    lnk = startup_shortcut_path()
    if not enable:
        if os.path.isfile(lnk):
            os.remove(lnk)
        return False
    os.makedirs(os.path.dirname(lnk), exist_ok=True)
    target = os.path.join(APP_DIR, "run.bat")
    ps = ("$ws = New-Object -ComObject WScript.Shell; "
          "$s = $ws.CreateShortcut('%s'); "
          "$s.TargetPath = '%s'; "
          "$s.WorkingDirectory = '%s'; "
          "$s.WindowStyle = 7; "
          "$s.Description = '%s'; "
          "$s.Save()") % (lnk, target, APP_DIR, APP_NAME)
    p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-Command", ps], capture_output=True, timeout=45,
                       creationflags=_run_flags())
    if p.returncode != 0 or not os.path.isfile(lnk):
        raise RuntimeError((p.stderr or b"").decode("utf-8", "replace")[:300]
                           or "바로가기를 만들지 못했습니다.")
    return True


def find_browser_exe():
    """Edge → Chrome 순으로 실행 파일을 찾는다(Windows)."""
    if os.name != "nt":
        return None
    rels = [
        r"Microsoft\Edge\Application\msedge.exe",
        r"Google\Chrome\Application\chrome.exe",
    ]
    bases = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            bases.append(base)
    for rel in rels:
        for base in bases:
            p = os.path.join(base, rel)
            if os.path.isfile(p):
                return p
    for name in ("msedge.exe", "chrome.exe"):
        p = shutil.which(name)
        if p:
            return p
    return None


def open_app_window(url, size=(WINDOW_W, WINDOW_H)):
    """Edge/Chrome 앱 모드 창으로 연다. 안 되면 기본 브라우저."""
    exe = find_browser_exe()
    if exe:
        args = [exe, "--app=%s" % url, "--window-size=%d,%d" % size,
                "--no-first-run", "--no-default-browser-check",
                "--disable-features=Translate"]
        flags = 0x00000008 if os.name == "nt" else 0   # DETACHED_PROCESS
        try:
            subprocess.Popen(args, creationflags=flags, close_fds=True)
            return "app"
        except Exception:
            pass
    try:
        webbrowser.open(url)
        return "browser"
    except Exception:
        return ""


def focus_existing_window(title=APP_NAME):
    """이미 떠 있는 앱 창을 앞으로 가져온다(Windows)."""
    if os.name != "nt":
        return False
    try:
        u32 = ctypes.windll.user32
        hwnd = u32.FindWindowW(None, title)
        if not hwnd:
            return False
        u32.ShowWindow(hwnd, 9)            # SW_RESTORE
        u32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def show_error_box(title, text):
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
            return
        except Exception:
            pass
    sys.stderr.write("%s: %s\n" % (title, text))


# ------------------------------------------------------------------ 상태

class AppState(object):
    """녹음기 하나의 모든 상태. HTTP 스레드와 예약 스레드가 함께 쓴다."""

    def __init__(self, cfg_path=None):
        self.lock = threading.RLock()
        self.ctrl = threading.Lock()      # 녹음 시작·일시정지·재개·끝은 한 번에 하나씩
        self.cfg = load_config(cfg_path)
        self.ffmpeg = find_ffmpeg()
        self.ffmpeg_ok = ffmpeg_available(self.ffmpeg)
        self.token = secrets.token_urlsafe(18)
        self.port = PORT
        self.recorder = None
        self.auto_mode = False
        self.stopping = False
        self.uploading = False
        self.upload_stage = ""
        self._last_seen_today = date.today().strftime("%Y-%m-%d")
        self.current_date = self._last_seen_today
        self.current_title = ""
        self._custom_date = False        # 사용자가 직접 고른 날짜는 자정이 지나도 유지
        self.last_duration = 0.0
        self.last_upload = None
        self.devices = []
        self.devices_loading = False
        self.device_error = ""
        self.test = {"running": False, "level": None, "peak": None,
                     "mean": None, "max": None, "error": "", "until": 0,
                     "auto": False, "duration": 0}
        # 앱을 켜면 첫 장치 목록이 준비된 뒤 한 번만 입력 신호를 자동으로 확인한다
        self.startup_test_delay = 1.0
        self.startup_test_seconds = 3
        self._startup_test_started = False
        self._startup_test_done = False
        self.logs = deque(maxlen=500)
        self.stop_event = threading.Event()
        self.started = datetime.now()
        self.log("준비 — %s v%s, ffmpeg: %s" % (APP_NAME, APP_VERSION, self.ffmpeg))

    # --- 로그 -------------------------------------------------------
    def log(self, message):
        line = "[%s] %s" % (datetime.now().strftime("%H:%M:%S"), message)
        with self.lock:
            self.logs.append(line)
        try:
            ensure_dirs()
            with open(os.path.join(LOG_DIR, datetime.now().strftime("%Y-%m-%d") + ".log"),
                      "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        try:
            print(line)
        except Exception:
            pass

    # --- 날짜 자동 넘김 ---------------------------------------------
    def _rollover_date_if_needed(self, now=None):
        """앱을 끄지 않고 자정이 지나면 설교 날짜를 '오늘'로 자동으로 넘긴다.
        녹음·업로드 중에는 건드리지 않고(끝난 뒤 다음 검사에서 넘김),
        사용자가 직접 고른 날짜(_custom_date)는 유지한다.
        """
        today = (now or datetime.now()).strftime("%Y-%m-%d")
        changed = False
        prev = ""
        with self.lock:
            if today == self._last_seen_today:
                return False
            if self.recorder or self.uploading or self.stopping:
                return False
            prev_today = self._last_seen_today
            self._last_seen_today = today
            if not self._custom_date and (not self.current_date
                                          or self.current_date <= prev_today):
                prev = self.current_date or "(없음)"
                self.current_date = today
                self.current_title = ""
                changed = True
        if changed:
            self.log("날짜 자동 변경: %s → %s (자정이 지나 오늘 날짜로 넘어갔습니다)"
                     % (prev, today))
        return changed

    # --- 장치 -------------------------------------------------------
    def refresh_devices_async(self):
        with self.lock:
            if self.devices_loading:
                return
            self.devices_loading = True
            self.device_error = ""

        def work():
            devices, error = [], ""
            try:
                devices = list_audio_devices(self.ffmpeg)
            except Exception as e:
                error = str(e)
            with self.lock:
                self.devices_loading = False
                self.device_error = error
            if error:
                self.log("장치 목록을 읽지 못했습니다: %s" % error)
                self.schedule_startup_input_test()
                return
            self._apply_devices(devices)

        threading.Thread(target=work, daemon=True).start()

    def _apply_devices(self, devices):
        names = [d["name"] for d in devices]
        with self.lock:
            self.devices = devices
            want = (self.cfg.get("device") or "").strip()
            alt = (self.cfg.get("alt_device") or "").strip()
            picked, _palt = match_device_name(devices, want, alt)
            if not picked and names:
                # '마이크'가 아닌 장치(믹서/라인 입력)를 먼저 고른다
                best = max(names, key=device_score)
                if device_score(best) > 0:
                    picked = best
            if not picked and names:
                picked = names[0]
            if picked:
                self.cfg["device"] = picked
                for d in devices:
                    if d["name"] == picked:
                        self.cfg["alt_device"] = d.get("alt", "")
                try:
                    save_config(self.cfg)
                except Exception as e:
                    self.log("설정 저장 실패: %s" % e)
        if names:
            self.log("입력 장치 %d개: %s" % (len(names), ", ".join(names)))
        else:
            self.log("오디오 입력 장치를 찾지 못했습니다. 믹서/USB 오디오 연결을 확인하세요.")
        self.schedule_startup_input_test()

    def resolve_device(self, force_rescan=False, timeout=10):
        """지금 녹음에 쓸 입력 장치 이름. 케이블을 새로 꽂아 DirectShow 목록이
        바뀌었으면 한 번 다시 읽어 정확한 이름 → 대체 이름(alt) 순으로 맞춘다."""
        with self.lock:
            want = (self.cfg.get("device") or "").strip()
            alt = (self.cfg.get("alt_device") or "").strip()
            devices = list(self.devices)
        found, found_alt = match_device_name(devices, want, alt)
        if found and not force_rescan:
            self._adopt_device(found, found_alt, want)
            return found
        fresh = []
        try:
            fresh = list_audio_devices(self.ffmpeg, timeout=timeout)
        except Exception as e:
            self.log("장치 목록을 다시 읽지 못했습니다: %s" % e)
        if fresh:
            with self.lock:
                self.devices = fresh
                self.device_error = ""
            found, found_alt = match_device_name(fresh, want, alt)
        if found:
            self._adopt_device(found, found_alt, want)
            return found
        return ""

    def _adopt_device(self, found, found_alt, want=""):
        if not found:
            return
        with self.lock:
            if found != self.cfg.get("device"):
                self.log("입력 장치를 다시 찾았습니다: %s → %s"
                         % (want or "(없음)", found))
                self.cfg["device"] = found
                self.cfg["alt_device"] = found_alt
                try:
                    save_config(self.cfg)
                except Exception as e:
                    self.log("설정 저장 실패: %s" % e)

    def set_device(self, name):
        name = (name or "").strip()
        with self.lock:
            self.cfg["device"] = name
            for d in self.devices:
                if d["name"] == name:
                    self.cfg["alt_device"] = d.get("alt", "")
            # 다른 장치를 고르면 이전 장치의 테스트 결과는 버린다
            if not self.test.get("running") and not self.recorder:
                self.test = {"running": False, "level": None, "peak": None,
                             "mean": None, "max": None, "error": "", "until": 0,
                             "auto": False, "duration": 0}
        save_config(self.cfg)
        if self.recorder:
            self.log("장치를 바꿨습니다. 다음 녹음부터 적용됩니다: %s" % name)
        else:
            self.log("입력 장치 선택: %s" % name)

    # --- 입력 테스트 ------------------------------------------------
    def input_test_async(self, duration=5, auto=False, rescan=False):
        try:
            seconds = float(duration)
        except Exception:
            seconds = 5.0
        seconds = max(1.0, min(15.0, seconds))
        with self.lock:
            if self.test.get("running"):
                raise ApiError("이미 입력 테스트 중입니다.")
            if self.recorder:
                raise ApiError("녹음 중에는 입력 테스트를 할 수 없습니다.")
            if self.uploading or self.stopping:
                raise ApiError("업로드가 끝난 뒤에 입력 테스트를 해 주세요.")
            device = (self.cfg.get("device") or "").strip()
            if not device:
                raise ApiError("먼저 입력 장치를 골라 주세요.")
            self.test = {"running": True, "level": None, "peak": None, "mean": None,
                         "max": None, "error": "", "until": time.time() + seconds,
                         "auto": bool(auto), "duration": seconds}
        self.log(("자동 입력 확인: " if auto else "입력 테스트: ")
                 + "%d초 동안 소리를 재는 중…" % int(round(seconds)))

        def on_level(db):
            with self.lock:
                self.test["level"] = db
                if self.test["peak"] is None or db > self.test["peak"]:
                    self.test["peak"] = db

        def work():
            dev = device
            if rescan:
                # 케이블을 다시 꽂은 직후 — 장치 목록을 새로 읽어 이름을 맞춘다
                with self.lock:
                    want = (self.cfg.get("device") or "").strip()
                    alt = (self.cfg.get("alt_device") or "").strip()
                try:
                    fresh = list_audio_devices(self.ffmpeg, timeout=12)
                except Exception as e:
                    fresh = []
                    self.log("장치 목록을 다시 읽지 못했습니다: %s" % e)
                if fresh:
                    with self.lock:
                        self.devices = fresh
                        self.device_error = ""
                    found, found_alt = match_device_name(fresh, want, alt)
                    if found:
                        dev = found
                        with self.lock:
                            if found != self.cfg.get("device"):
                                self.log("입력 장치를 다시 찾았습니다: %s → %s"
                                         % (want or "(없음)", found))
                            self.cfg["device"] = found
                            self.cfg["alt_device"] = found_alt
                            try:
                                save_config(self.cfg)
                            except Exception:
                                pass
            result, error = None, ""
            try:
                result = input_test(self.ffmpeg, dev, seconds=int(round(seconds)),
                                    on_level=on_level)
            except Exception as e:
                error = str(e)
            with self.lock:
                self.test.update({"running": False, "until": 0, "error": error})
                if result:
                    self.test["mean"] = result.get("mean")
                    self.test["max"] = result.get("max")
                    self.test["level"] = None
            if error:
                self.log("입력 테스트 실패: %s" % error)
                return
            msg = "입력 테스트 — 평균 %s dB / 최대 %s dB" % (result.get("mean"),
                                                       result.get("max"))
            if result.get("max") is not None and result["max"] < -45:
                msg += "  ⚠ 소리가 거의 없습니다. 믹서 출력·케이블을 확인하세요."
            self.log(msg)

        threading.Thread(target=work, daemon=True).start()

    def schedule_startup_input_test(self, delay=None):
        """앱을 켜고 처음 장치 목록을 읽었을 때, 잠깐 뒤 한 번만 입력 신호를 확인한다."""
        with self.lock:
            if self._startup_test_started:
                return False
            self._startup_test_started = True
            wait = self.startup_test_delay if delay is None else delay

        def work():
            try:
                if wait and wait > 0:
                    time.sleep(wait)
                with self.lock:
                    busy = bool(self.recorder or self.uploading or self.stopping)
                    running = bool(self.test.get("running"))
                    has_devices = bool(self.devices)
                    device = (self.cfg.get("device") or "").strip()
                if not self.ffmpeg_ok:
                    return
                if not has_devices:
                    if not busy and not running:
                        with self.lock:
                            self.test = {"running": False, "level": None,
                                         "peak": None, "mean": None, "max": None,
                                         "error": "오디오 입력 장치를 찾지 못했습니다. "
                                                  "케이블을 다시 꽂아 보세요.",
                                         "until": 0, "auto": True, "duration": 0}
                    return
                if busy or running or not device:
                    return
                self.input_test_async(duration=self.startup_test_seconds, auto=True)
            except Exception as e:
                self.log("자동 입력 확인을 시작하지 못함: %s" % e)
            finally:
                with self.lock:
                    self._startup_test_done = True

        threading.Thread(target=work, daemon=True).start()
        return True

    # --- 녹음 -------------------------------------------------------
    def start(self, date_str=None, title="", auto=False):
        with self.ctrl:
            return self._start(date_str, title, auto)

    def _start(self, date_str=None, title="", auto=False):
        self._rollover_date_if_needed()
        today = date.today().strftime("%Y-%m-%d")
        with self.lock:
            if self.recorder:
                raise ApiError("이미 녹음 중입니다.")
            if self.stopping:
                raise ApiError("녹음을 마무리하는 중입니다. 잠시만 기다려 주세요.")
            if self.uploading:
                raise ApiError("업로드가 끝난 뒤에 시작해 주세요.")
            if self.test.get("running"):
                raise ApiError("입력 신호를 확인하는 중입니다. 잠시 후 다시 눌러 주세요.")
            device = (self.cfg.get("device") or "").strip()
            if not device:
                raise ApiError("입력 장치를 먼저 골라 주세요. (⚙️ 장치·설정 탭)")
            if auto:
                date_str = datetime.now().strftime("%Y-%m-%d")
            if date_str:
                checked = validate_date(date_str)
                if not checked:
                    raise ApiError("날짜를 YYYY-MM-DD 형식으로 적어 주세요.\n예: %s"
                                   % today)
                date_str = checked
            else:
                date_str = today
            self.current_date = date_str
            self.current_title = (title or "").strip()[:120]
            self._custom_date = bool(date_str != today)
            self._last_seen_today = today
        # 케이블을 새로 꽂아 목록이 살짝 바뀌었을 수 있으니 이름을 다시 맞춘다
        resolved = self.resolve_device()
        if resolved:
            device = resolved
        rec = Recorder(self.ffmpeg, device, date_str)
        err = None
        try:
            rec.start()
        except Exception as e:
            err = e
        if err is not None:
            # 한 번 더 목록을 새로 읽어(정확한 이름 → 대체 이름) 다른 장치로 재시도
            retry = self.resolve_device(force_rescan=True)
            if retry and retry != device:
                self.log("입력 장치를 다시 잡아 봅니다: %s → %s" % (device, retry))
                rec = Recorder(self.ffmpeg, retry, date_str)
                try:
                    rec.start()
                    device = retry
                    err = None
                except Exception as e2:
                    err = e2
        if err is not None:
            self.log("녹음 시작 실패: %s" % err)
            raise ApiError(str(err))
        with self.lock:
            self.recorder = rec
            self.auto_mode = bool(auto)
            self.last_duration = 0.0
        prevent_sleep()
        self.log(("자동 " if auto else "") + "녹음 시작 — 장치: %s, 날짜: %s"
                 % (device, date_str))
        return rec

    def pause(self):
        with self.ctrl:
            return self._pause()

    def _pause(self):
        with self.lock:
            rec = self.recorder
        if not rec:
            raise ApiError("녹음 중이 아닙니다.")
        if not rec.is_running():
            return                      # 이미 일시정지 — 그대로 둔다
        rec.pause()
        self.log("일시정지 (%d초 녹음됨)" % int(rec.elapsed()))

    def resume(self):
        with self.ctrl:
            return self._resume()

    def _resume(self):
        with self.lock:
            rec = self.recorder
        if not rec:
            raise ApiError("녹음 중이 아닙니다.")
        if rec.is_running():
            return                      # 이미 녹음 중 — 그대로 둔다
        try:
            rec.resume()
        except Exception as e:
            self.log("재개 실패: %s" % e)
            raise ApiError(str(e))
        self.log("재개")

    def toggle_pause(self):
        """일시정지 ↔ 재개. 화면 상태가 낡아도 서버의 실제 상태로 판단한다."""
        with self.ctrl:
            with self.lock:
                rec = self.recorder
            if not rec:
                raise ApiError("녹음 중이 아닙니다.")
            if rec.is_running():
                self._pause()
                return "paused"
            self._resume()
            return "recording"

    def stop(self, and_upload=True):
        with self.ctrl:
            return self._stop(and_upload)

    def _stop(self, and_upload=True):
        with self.lock:
            rec = self.recorder
            if not rec:
                raise ApiError("녹음 중이 아닙니다.")
            if self.stopping:
                raise ApiError("이미 마무리 중입니다.")
            self.stopping = True
            was_auto = self.auto_mode
            date_str = rec.date_str
            title = self.current_title
        out = os.path.join(REC_DIR, "%s.mp3" % date_str)
        elapsed = rec.elapsed()
        try:
            rec.stop(out)
        except Exception as e:
            with self.lock:
                self.recorder = None
                self.stopping = False
                self.auto_mode = False
            allow_sleep()
            self.log("녹음 마무리 실패: %s" % e)
            raise ApiError(str(e))
        with self.lock:
            self.recorder = None
            self.stopping = False
            self.auto_mode = False
            self.last_duration = float(int(elapsed))
        allow_sleep()
        size_mb = os.path.getsize(out) / 1048576.0 if os.path.isfile(out) else 0.0
        self.log("%s녹음 끝 — %d분 %02d초, %s → %s"
                 % ("[자동 예약] " if was_auto else "", int(elapsed) // 60,
                    int(elapsed) % 60, fmt_size(size_mb), out))
        if and_upload:
            self.upload_async(out, date_str, title)
        return out

    def save_file_from_browser(self, tmp_path, filename, date_param, title=""):
        """브라우저에서 올린 원본 파일을 받아 저장 → 업로드까지 이어서 처리."""
        self._rollover_date_if_needed()
        with self.lock:
            if self.recorder:
                raise ApiError("녹음 중에는 기존 파일을 올릴 수 없습니다.")
            if self.uploading:
                raise ApiError("이미 업로드 중입니다.")
        name = os.path.basename(filename or "audio")
        date_str = None
        m = re.search(r"(\d{4})[-_.]?(\d{2})[-_.]?(\d{2})", name)
        if m:
            date_str = validate_date("%s-%s-%s" % (m.group(1), m.group(2), m.group(3)))
        if not date_str:
            date_str = validate_date(date_param) or date.today().strftime("%Y-%m-%d")
        with self.lock:
            self.uploading = True
            self.upload_stage = "converting"
            self.current_date = date_str
            self.current_title = (title or "").strip()[:120]
            self._custom_date = False     # 파일에서 읽은 날짜는 자정 지나면 오늘로 넘어가게
        self.log("기존 파일 올리기: %s → %s" % (name, date_str))

        def work():
            path = tmp_path
            try:
                dst = ensure_mp3(self.ffmpeg, path, date_str, log=self.log)
                self.log("저장: %s (%s)" % (dst, fmt_size(os.path.getsize(dst) / 1048576.0)))
                with self.lock:
                    self.upload_stage = "uploading"
                self._upload_now(dst, date_str, self.current_title)
            except Exception as e:
                self._upload_failed(str(e), path, date_str)
            finally:
                with self.lock:
                    self.uploading = False
                    self.upload_stage = ""
                try:
                    if os.path.abspath(path).startswith(os.path.abspath(TMP_DIR)):
                        os.remove(path)
                except Exception:
                    pass

        threading.Thread(target=work, daemon=True).start()
        return date_str

    # --- 업로드 -----------------------------------------------------
    def upload_async(self, path, date_str, title=""):
        with self.lock:
            if self.uploading:
                self.log("이미 업로드 중입니다.")
                return
            self.uploading = True
            self.upload_stage = "uploading"
        self.log("날샘 앱으로 올립니다…")

        def work():
            try:
                self._upload_now(path, date_str, title)
            except Exception as e:
                self._upload_failed(str(e), path, date_str)
            finally:
                with self.lock:
                    self.uploading = False
                    self.upload_stage = ""

        threading.Thread(target=work, daemon=True).start()

    def _upload_now(self, path, date_str, title):
        api_url = (self.cfg.get("api_url") or API_URL).strip()
        pin = str(self.cfg.get("pin") or DEFAULT_PIN)
        data = upload_audio(api_url, pin, date_str, path,
                            sermon_title=title, log=self.log)
        mb = round((data.get("sizeBytes") or os.path.getsize(path)) / 1048576.0, 3)
        with self.lock:
            self.last_upload = {
                "ok": True,
                "date": date_str,
                "fileName": data.get("fileName") or os.path.basename(path),
                "mb": mb,
                "url": data.get("url") or "",
                "message": "날샘 앱(KYSPC_설교음성)에 올렸습니다.",
                "at": datetime.now().strftime("%H:%M"),
                "title": title or "",
                "replaced": bool(data.get("replaced")),
            }
        self.log("업로드 완료 — %s (%s), 교체 %s개, 시트반영 %s"
                 % (data.get("fileName"), fmt_size(mb), data.get("replaced"),
                    "예" if data.get("qtRowUpdated") else "해당 날짜 행 없음"))
        self.log("파일 주소: %s" % data.get("url"))

    def _upload_failed(self, message, path, date_str):
        with self.lock:
            self.last_upload = {
                "ok": False,
                "date": date_str,
                "fileName": os.path.basename(path),
                "mb": round(os.path.getsize(path) / 1048576.0, 3)
                if os.path.isfile(path) else 0,
                "url": "",
                "message": message,
                "at": datetime.now().strftime("%H:%M"),
                "title": self.current_title,
            }
        self.log("업로드 실패: %s" % message)
        self.log("파일 위치: %s" % path)

    def check_connection_async(self):
        url = (self.cfg.get("api_url") or API_URL).strip()

        def work():
            try:
                data = check_connection(url)
                self.log("서버 정상 (서버 시각 %s)" % data.get("serverTime", "?"))
            except Exception as e:
                self.log("서버 연결 실패: %s" % e)

        threading.Thread(target=work, daemon=True).start()

    # --- 예약 -------------------------------------------------------
    def save_schedule(self, payload):
        start = normalize_hhmm(payload.get("start"), "05:30")
        end = normalize_hhmm(payload.get("end"), "06:15")
        days = []
        for d in payload.get("days") or []:
            try:
                d = int(d)
            except Exception:
                continue
            if 0 <= d <= 6 and d not in days:
                days.append(d)
        days.sort()
        with self.lock:
            self.cfg["schedule"] = {
                "enabled": bool(payload.get("enabled")),
                "days": days,
                "start": start,
                "end": end,
            }
            save_config(self.cfg)
        label = ", ".join(DAY_NAMES[d] for d in days) or "없음"
        self.log("예약 저장 — %s %s~%s (%s)"
                 % ("사용" if self.cfg["schedule"]["enabled"] else "사용 안 함",
                    start, end, label))
        return self.cfg["schedule"]

    def set_startup(self, enable):
        on = set_windows_startup(bool(enable))
        self.log("Windows 시작 시 자동 실행: %s" % ("켜짐" if on else "꺼짐"))
        return on

    def set_pin(self, pin):
        pin = str(pin or "").strip() or DEFAULT_PIN
        with self.lock:
            self.cfg["pin"] = pin
            save_config(self.cfg)
        self.log("방송실 PIN 을 저장했습니다.")

    # --- 예약 검사(1초마다) -----------------------------------------
    def scheduler_loop(self, stop_event):
        while not stop_event.wait(1.0):
            try:
                self._tick()
            except Exception:
                self.log("예약 검사 오류: %s" % traceback.format_exc(limit=1))

    def _tick(self):
        now = datetime.now()
        self._rollover_date_if_needed(now)
        with self.lock:
            sch = dict(self.cfg.get("schedule") or {})
            rec = self.recorder
            auto = self.auto_mode
        # SetThreadExecutionState 는 '부른 스레드' 기준이라, 오래 사는 이 스레드가
        # 녹음 중인 동안 계속 절전 방지를 걸어 둔다(HTTP 스레드는 곧 끝난다).
        if rec:
            prevent_sleep()
        else:
            allow_sleep()
        if rec and auto:
            if not in_schedule_window(sch, now):
                self.log("예약 종료 시각 — 자동 녹음을 마치고 업로드합니다.")
                try:
                    self.stop()
                except Exception as e:
                    self.log("자동 녹음 마무리 실패: %s" % e)
            return
        if rec or self.uploading or self.stopping:
            return
        if self.test.get("running"):
            return                      # 입력 확인 중에는 자동 녹음을 잠깐 미룬다
        if should_auto_start(sch, now, self.cfg.get("last_auto_date")):
            with self.lock:
                self.cfg["last_auto_date"] = now.strftime("%Y-%m-%d")
                save_config(self.cfg)
            device = (self.cfg.get("device") or "").strip()
            if not device:
                self.log("예약 시각이지만 입력 장치가 없어 녹음하지 못했습니다.")
                return
            self.log("예약 시각 — 자동 녹음을 시작합니다.")
            try:
                self.start(auto=True)
            except Exception as e:
                self.log("자동 녹음 시작 실패: %s" % e)

    # --- 화면용 상태 -------------------------------------------------
    def snapshot(self):
        now = datetime.now()
        self._rollover_date_if_needed(now)
        with self.lock:
            rec = self.recorder
            if self.stopping:
                status = "stopping"
            elif self.uploading:
                status = "uploading"
            elif rec:
                status = "recording" if rec.is_running() else "paused"
            else:
                status = "idle"
            running = bool(rec and rec.is_running())
            elapsed = round(rec.elapsed(), 1) if rec else 0.0
            size = rec.size_bytes() if rec else 0
            level, peak = rec.level() if rec else (None, None)
            auto = self.auto_mode
            sch = dict(self.cfg.get("schedule") or {})
            devices = [d["name"] for d in self.devices]
            out = {
                "app": APP_NAME,
                "version": APP_VERSION,
                "status": status,
                "auto": auto,
                "elapsed": elapsed,
                "lastDuration": self.last_duration,
                "sizeMb": round(size / 1048576.0, 2),
                "ratio": round(size / max(1, int(elapsed * BITRATE_BPS / 8)), 2)
                if elapsed > 2 else 1.0,
                "level": None if level is None else round(level, 1),
                "peak": None if peak is None else round(peak, 1),
                "meterOk": bool(rec.meter_ok) if rec else True,
                "date": self.current_date,
                "today": now.strftime("%Y-%m-%d"),
                "title": self.current_title,
                "device": (self.cfg.get("device") or ""),
                "devices": devices,
                "devicesLoading": self.devices_loading,
                "deviceError": self.device_error,
                "schedule": sch,
                "nextRun": next_run_label(sch, now),
                "startup": windows_startup_enabled(),
                "pin": str(self.cfg.get("pin") or DEFAULT_PIN),
                "ffmpeg": {"path": self.ffmpeg, "ok": bool(self.ffmpeg_ok)},
                "test": {
                    "running": self.test.get("running"),
                    "level": self.test.get("level"),
                    "peak": self.test.get("peak"),
                    "mean": self.test.get("mean"),
                    "max": self.test.get("max"),
                    "error": self.test.get("error") or "",
                    "remaining": max(0, round(self.test.get("until", 0) - time.time(), 1)),
                    "auto": bool(self.test.get("auto")),
                },
                "startupTestPending": bool(self._startup_test_started
                                            and not self._startup_test_done),
                "uploading": self.uploading,
                "uploadStage": self.upload_stage,
                "lastUpload": self.last_upload,
                "logs": list(self.logs)[-200:],
                "serverTime": now.strftime("%Y-%m-%d %H:%M:%S"),
                "recordingsDir": REC_DIR,
                "port": self.port,
                "quitRequested": self.stop_event.is_set(),
            }
        return out

    # --- 종료 -------------------------------------------------------
    def request_quit(self, delay=0.35):
        def later():
            time.sleep(delay)
            self.shutdown_all()
            self.stop_event.set()
        threading.Thread(target=later, daemon=True).start()

    def shutdown_all(self):
        with self.ctrl:
            return self._shutdown_all()

    def _shutdown_all(self):
        with self.lock:
            rec = self.recorder
        if rec:
            try:
                out = os.path.join(REC_DIR, "%s.mp3" % rec.date_str)
                rec.stop(out)
                self.log("종료하며 저장: %s" % out)
            except Exception as e:
                self.log("종료 중 저장 실패: %s" % e)
            with self.lock:
                self.recorder = None
        allow_sleep()
        self.log("앱을 종료합니다.")


def fmt_size(mb):
    """0.1MB 미만은 KB 로 보여 준다."""
    if mb and mb >= 0.1:
        return "%.1fMB" % mb
    return "%dKB" % max(0, round((mb or 0) * 1024))


def validate_date(text):
    text = (text or "").strip()
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except Exception:
        return None


def open_in_explorer(path):
    try:
        if os.name == "nt":
            os.startfile(path)                      # noqa: S606 (Windows 전용)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return True
    except Exception:
        return False


# ------------------------------------------------------------ HTTP 서버

class RecorderHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 는 SO_REUSEADDR 로 같은 포트를 두 번 잡을 수 있어 싱글 인스턴스가 깨진다
    allow_reuse_address = (os.name != "nt")

    def __init__(self, addr, handler, state):
        self.state = state
        ThreadingHTTPServer.__init__(self, addr, handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "KYSPC-Recorder/" + APP_VERSION
    protocol_version = "HTTP/1.1"

    # --- 도구 -------------------------------------------------------
    @property
    def st(self):
        return self.server.state

    def log_message(self, fmt, *args):
        if os.environ.get("KYSPC_DEBUG"):
            sys.stderr.write("[http] " + (fmt % args) + "\n")

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _err(self, message, code=400):
        self._json({"ok": False, "error": message}, code)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        return host in ("127.0.0.1", "localhost", "")

    def _token_ok(self):
        try:
            return secrets.compare_digest(self.headers.get("X-KYSPC-Token") or "",
                                          self.st.token)
        except Exception:
            return False

    def _read_body(self):
        """POST 본문을 한 번만 읽어 둔다. 쓰지 않는 경로에서도 반드시 소비해야
        HTTP keep-alive 연결에서 다음 요청이 깨지지 않는다.
        (_body 는 요청마다 do_POST/do_GET 첫 줄에서 비운다)"""
        if getattr(self, "_body", None) is None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 2 * 1024 * 1024:
                raise ApiError("요청이 너무 큽니다.")
            self._body = self.rfile.read(length) if length else b""
        return self._body

    def _read_json(self):
        raw = self._read_body() or b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            raise ApiError("요청을 이해하지 못했습니다.")

    # --- GET --------------------------------------------------------
    def do_GET(self):
        self._body = None                  # 연결이 유지되어도 요청마다 새로
        path = urllib.parse.urlparse(self.path).path
        if not self._host_ok():
            return self._err("허용되지 않은 접근입니다.", 403)
        if path in ("/", "/index.html"):
            html = INDEX_HTML.replace("__TOKEN__", self.st.token)
            return self._send(200, html, "text/html; charset=utf-8",
                              {"Content-Security-Policy": CSP})
        if path == "/api/health":
            return self._json({"ok": True, "app": APP_NAME, "version": APP_VERSION,
                               "port": self.st.port, "pid": os.getpid()})
        if path == "/api/state":
            return self._json({"ok": True, "state": self.st.snapshot()})
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        return self._err("없는 주소입니다.", 404)

    # --- POST -------------------------------------------------------
    def do_POST(self):
        self._body = None                  # 연결이 유지되어도 요청마다 새로
        url = urllib.parse.urlparse(self.path)
        path = url.path
        qs = urllib.parse.parse_qs(url.query)
        # 거절하는 요청이라도 본문은 읽어 없앤다(안 그러면 다음 요청이 깨진다).
        if path != "/api/upload":
            try:
                self._read_body()
            except Exception:
                self.close_connection = True
        leftover = (path == "/api/upload") or (self._body is None)
        if not self._host_ok():
            self.close_connection = leftover      # 본문이 남아 있으면 연결을 끊는다
            return self._err("허용되지 않은 접근입니다.", 403)
        if not self._token_ok():
            self.close_connection = leftover
            return self._err("화면 토큰이 올바르지 않습니다. 창을 새로 열어 주세요.", 403)
        try:
            if path == "/api/start":
                data = self._read_json()
                self.st.start(data.get("date"), data.get("title") or "")
                return self._json({"ok": True, "state": self.st.snapshot()})
            if path == "/api/pause":
                self.st.pause()
                return self._json({"ok": True, "state": self.st.snapshot()})
            if path == "/api/resume":
                self.st.resume()
                return self._json({"ok": True, "state": self.st.snapshot()})
            if path == "/api/toggle-pause":
                status = self.st.toggle_pause()
                return self._json({"ok": True, "status": status,
                                   "state": self.st.snapshot()})
            if path == "/api/stop":
                self.st.stop()
                return self._json({"ok": True, "state": self.st.snapshot()})
            if path == "/api/ping":
                return self._json({"ok": True})
            if path == "/api/device":
                data = self._read_json()
                self.st.set_device(data.get("name") or "")
                return self._json({"ok": True, "state": self.st.snapshot()})
            if path == "/api/devices/refresh":
                self.st.refresh_devices_async()
                return self._json({"ok": True})
            if path == "/api/input-test":
                try:
                    data = self._read_json()
                except ApiError:
                    data = {}
                try:
                    dur = float(data.get("duration") or 5)
                except Exception:
                    dur = 5.0
                dur = max(1.0, min(15.0, dur))
                self.st.input_test_async(duration=dur,
                                         rescan=bool(data.get("rescan")))
                return self._json({"ok": True, "state": self.st.snapshot()})
            if path == "/api/schedule":
                data = self._read_json()
                sch = self.st.save_schedule(data)
                return self._json({"ok": True, "schedule": sch,
                                   "state": self.st.snapshot()})
            if path == "/api/startup":
                data = self._read_json()
                on = self.st.set_startup(bool(data.get("enabled")))
                return self._json({"ok": True, "startup": on,
                                   "state": self.st.snapshot()})
            if path == "/api/pin":
                data = self._read_json()
                self.st.set_pin(data.get("pin"))
                return self._json({"ok": True, "state": self.st.snapshot()})
            if path == "/api/check-connection":
                self.st.check_connection_async()
                return self._json({"ok": True})
            if path == "/api/open-folder":
                ok = open_in_explorer(REC_DIR)
                return self._json({"ok": ok, "path": REC_DIR,
                                   "error": "" if ok else "폴더를 열지 못했습니다."})
            if path == "/api/upload":
                name = (qs.get("name") or ["audio.mp3"])[0]
                date_param = (qs.get("date") or [""])[0]
                title_param = (qs.get("title") or [""])[0]
                tmp = self._receive_file(name)
                d = self.st.save_file_from_browser(tmp, name, date_param, title_param)
                return self._json({"ok": True, "date": d})
            if path == "/api/quit":
                if self.st.uploading:
                    raise ApiError("업로드 중에는 종료할 수 없습니다. 잠시만 기다려 주세요.")
                self.st.request_quit()
                return self._json({"ok": True})
            return self._err("없는 주소입니다.", 404)
        except ApiError as e:
            return self._err(str(e), 400)
        except Exception as e:
            self.st.log("오류: %s" % traceback.format_exc(limit=2))
            return self._err("처리하지 못했습니다: %s" % e, 500)

    def _receive_file(self, filename):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise ApiError("파일이 비어 있습니다.")
        if length > MAX_BODY_MB * 1024 * 1024:
            raise ApiError("파일이 너무 큽니다(600MB 이상). 나눠서 올려 주세요.")
        ext = os.path.splitext(filename or "")[1].lower()
        if ext not in MIME_BY_EXT:
            raise ApiError("지원하지 않는 파일 형식입니다: %s" % (ext or "확장자 없음"))
        ensure_dirs()
        tmp = os.path.join(TMP_DIR, "upload_%s%s"
                           % (datetime.now().strftime("%H%M%S"), secrets.token_hex(4)) + ext)
        remaining = length
        try:
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
        except Exception:
            try:
                os.remove(tmp)
            except Exception:
                pass
            raise
        if remaining > 0:
            raise ApiError("파일을 다 받지 못했습니다. 다시 시도해 주세요.")
        return tmp


# ------------------------------------------------------------ 화면(HTML)

INDEX_HTML = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>KYSPC 설교 녹음기</title>
<style>
:root{
  --bg:#0b1220; --bg2:#111c31;
  --card:rgba(30,41,59,.78); --card2:rgba(15,23,42,.55);
  --line:rgba(148,163,184,.16); --line2:rgba(148,163,184,.28);
  --text:#e8eefc; --muted:#95a6c4; --muted2:#6f819f;
  --indigo:#6366f1; --indigo2:#8b5cf6; --violet:#a78bfa;
  --red:#f43f5e; --red2:#dc2626; --amber:#f59e0b; --green:#22c55e;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{height:100%;margin:0}
body{
  font-family:"Pretendard","Malgun Gothic","맑은 고딕","Segoe UI",system-ui,-apple-system,sans-serif;
  background:
    radial-gradient(900px 520px at 8% -12%, #22315a 0%, rgba(34,49,90,0) 62%),
    radial-gradient(760px 460px at 108% 4%, #2b2050 0%, rgba(43,32,80,0) 58%),
    var(--bg);
  color:var(--text); font-size:14px; overflow:hidden;
  -webkit-font-smoothing:antialiased; text-rendering:optimizeLegibility;
}
.app{height:100vh;height:100dvh;display:flex;flex-direction:column;max-width:600px;margin:0 auto}
/* ---------- header ---------- */
.hdr{padding:13px 15px 9px;flex:0 0 auto}
.hrow{display:flex;align-items:center;gap:10px}
.logo{width:37px;height:37px;border-radius:12px;display:grid;place-items:center;font-size:19px;
  background:linear-gradient(145deg,#4f46e5,#7c3aed);box-shadow:0 7px 18px rgba(99,102,241,.4);flex:0 0 auto}
.btext{min-width:0;flex:1 1 auto}
h1{font-size:15.5px;margin:0;letter-spacing:-.01em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bsub{font-size:11px;color:var(--muted2);letter-spacing:.01em}
.qbtn{width:34px;height:34px;border-radius:11px;border:1px solid var(--line);background:rgba(15,23,42,.5);
  color:#93a4c0;font-size:15px;cursor:pointer;display:grid;place-items:center;transition:.16s;flex:0 0 auto}
.qbtn:hover{background:rgba(244,63,94,.16);color:#fda4af;border-color:rgba(244,63,94,.35)}
.badges{display:flex;gap:7px;margin-top:9px;align-items:center;min-width:0}
.badge{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border-radius:999px;
  font-size:12px;font-weight:800;letter-spacing:-.01em;white-space:nowrap;border:1px solid transparent;flex:0 0 auto}
.b-idle{background:rgba(148,163,184,.13);color:#c7d3e8;border-color:rgba(148,163,184,.18)}
.b-wait{background:rgba(167,139,250,.14);color:#d6c8ff;border-color:rgba(167,139,250,.3)}
.b-rec{background:rgba(244,63,94,.16);color:#ffc2cc;border-color:rgba(244,63,94,.4)}
.b-pause{background:rgba(245,158,11,.15);color:#fde1a9;border-color:rgba(245,158,11,.35)}
.b-up{background:rgba(99,102,241,.18);color:#cdd1ff;border-color:rgba(99,102,241,.42)}
.chip{display:inline-flex;align-items:center;gap:5px;padding:5px 10px;border-radius:999px;font-size:11.5px;
  background:rgba(15,23,42,.55);border:1px solid var(--line);color:var(--muted);
  max-width:100%;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer}
.chip.warn{color:#fcd34d;border-color:rgba(245,158,11,.3);background:rgba(245,158,11,.1)}
.dot{width:7px;height:7px;border-radius:50%;background:currentColor;flex:0 0 auto}
.b-rec .dot{animation:pulse 1.1s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.35;transform:scale(.72)}}
/* ---------- tabs ---------- */
.tabs{display:grid;grid-template-columns:repeat(3,1fr);gap:5px;margin:0 13px;padding:5px;flex:0 0 auto;
  background:rgba(15,23,42,.62);border:1px solid var(--line);border-radius:14px}
.tab{border:0;background:transparent;color:var(--muted);font:inherit;font-weight:800;font-size:12.5px;
  padding:9px 3px;border-radius:10px;cursor:pointer;transition:.18s;white-space:nowrap}
.tab:hover{color:#dbe4f5}
.tab.on{background:linear-gradient(145deg,rgba(99,102,241,.95),rgba(124,58,237,.9));color:#fff;
  box-shadow:0 7px 16px rgba(99,102,241,.3)}
/* ---------- main ---------- */
.main{flex:1 1 auto;min-height:0;overflow-y:auto;overflow-x:hidden;padding:11px 13px 16px;
  scrollbar-width:thin;scrollbar-color:rgba(148,163,184,.35) transparent;overscroll-behavior:contain}
.main::-webkit-scrollbar{width:8px}
.main::-webkit-scrollbar-thumb{background:rgba(148,163,184,.28);border-radius:99px}
.main::-webkit-scrollbar-track{background:transparent}
.pane{display:none;flex-direction:column;gap:9px}
.pane.on{display:flex;animation:fade .18s ease}
@keyframes fade{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:none}}
.card{background:var(--card);border:1px solid var(--line);border-radius:15px;padding:12px 13px;
  backdrop-filter:blur(14px);box-shadow:0 10px 24px rgba(2,6,23,.26)}
.card-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:9px}
.card-head h2{font-size:13px;margin:0;letter-spacing:-.01em}
.card-head p{margin:3px 0 0;font-size:11.5px;color:var(--muted2);line-height:1.4}
.muted{color:var(--muted2)}
.small{font-size:11.5px;line-height:1.5}
.note{font-size:11.5px;color:var(--muted2);text-align:center;margin:2px 6px 0;line-height:1.5}
.tip{display:flex;gap:9px;align-items:flex-start;font-size:11.5px;line-height:1.55;color:#b9c6dd;
  background:rgba(148,163,184,.07);border-color:rgba(148,163,184,.16)}
.tip .tico{font-size:14px;line-height:1.2;flex:0 0 auto;opacity:.9}
/* ---------- timer ---------- */
.timer-card{position:relative;overflow:hidden;padding:13px 14px 11px;
  background:linear-gradient(158deg,rgba(51,65,85,.62),rgba(23,34,54,.88))}
.timer-card:before{content:"";position:absolute;inset:-40% -10% auto auto;width:220px;height:220px;border-radius:50%;
  background:radial-gradient(circle,rgba(99,102,241,.22),rgba(99,102,241,0) 70%);pointer-events:none}
.timer-card.rec:before{background:radial-gradient(circle,rgba(244,63,94,.28),rgba(244,63,94,0) 70%);
  animation:breathe 2.4s ease-in-out infinite}
@keyframes breathe{0%,100%{opacity:.55}50%{opacity:1}}
.trow{display:flex;align-items:center;gap:7px;font-size:11.5px;color:var(--muted);position:relative}
.trow .tlabel{font-weight:800;letter-spacing:-.01em}
.trow .tright{margin-left:auto;font-variant-numeric:tabular-nums;color:var(--muted2)}
.rdot{width:8px;height:8px;border-radius:50%;background:#64748b;flex:0 0 auto}
.rdot.on{background:var(--red);box-shadow:0 0 0 0 rgba(244,63,94,.6);animation:ring 1.4s ease-out infinite}
.rdot.pause{background:var(--amber)}
@keyframes ring{0%{box-shadow:0 0 0 0 rgba(244,63,94,.55)}70%{box-shadow:0 0 0 9px rgba(244,63,94,0)}100%{box-shadow:0 0 0 0 rgba(244,63,94,0)}}
.timer{font-family:"Segoe UI Variable Display","Segoe UI",ui-monospace,monospace;
  font-size:46px;font-weight:800;letter-spacing:.01em;text-align:center;margin:5px 0 1px;
  font-variant-numeric:tabular-nums;position:relative;color:#eef2ff;line-height:1.12}
.timer.rec{color:#ffe9ec;text-shadow:0 0 26px rgba(244,63,94,.5)}
.timer.pause{color:#fde9c0;text-shadow:0 0 22px rgba(245,158,11,.32)}
.meter{display:flex;gap:2.5px;height:24px;align-items:stretch;margin:9px 0 7px}
.meter i{flex:1 1 auto;border-radius:2.5px;background:rgba(148,163,184,.16);transition:background .09s linear, opacity .09s}
.meter i.on.g{background:linear-gradient(180deg,#4ade80,#16a34a);box-shadow:0 0 7px rgba(34,197,94,.45)}
.meter i.on.y{background:linear-gradient(180deg,#fbbf24,#d97706);box-shadow:0 0 7px rgba(245,158,11,.45)}
.meter i.on.r{background:linear-gradient(180deg,#fb7185,#dc2626);box-shadow:0 0 7px rgba(244,63,94,.45)}
.tfoot{display:flex;justify-content:space-between;gap:8px;font-size:11px;color:var(--muted2);position:relative}
.tfoot b{color:#c7d3e8;font-weight:800}
/* ---------- mini next-run ---------- */
.minirow{display:flex;align-items:center;gap:10px;padding:10px 12px}
.minirow .mico{font-size:16px;flex:0 0 auto;opacity:.9}
.minirow .mtext{min-width:0;flex:1 1 auto}
.minirow .mt1{font-size:12px;font-weight:800;letter-spacing:-.01em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.minirow .mt2{font-size:10.5px;color:var(--muted2);margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* ---------- fields ---------- */
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:9px}
.field{display:flex;flex-direction:column;gap:5px;font-size:11px;color:var(--muted);font-weight:700;min-width:0}
.field em{font-style:normal;color:var(--muted2);font-weight:600}
input,select{width:100%;background:rgba(2,6,23,.5);border:1px solid var(--line);border-radius:10px;
  color:var(--text);padding:9px 10px;font:inherit;font-size:12.5px;outline:none;transition:.16s;
  min-height:39px;min-width:0}
input::placeholder{color:#5b6b88}
input:focus,select:focus{border-color:rgba(129,140,248,.75);box-shadow:0 0 0 3px rgba(99,102,241,.16)}
input[type=date],input[type=time]{cursor:pointer}
input[type=date]::-webkit-calendar-picker-indicator,input[type=time]::-webkit-calendar-picker-indicator{
  filter:invert(.82);opacity:.7;cursor:pointer}
select option{background:#0f172a;color:#e8eefc}
/* ---------- buttons ---------- */
.btn{border:0;border-radius:12px;font:inherit;font-weight:800;font-size:13.5px;padding:12px 13px;
  cursor:pointer;transition:.15s;display:flex;align-items:center;justify-content:center;gap:6px;
  color:#fff;width:100%;letter-spacing:-.01em;white-space:nowrap}
.btn:active{transform:translateY(1px) scale(.995)}
.btn:disabled{opacity:.38;cursor:not-allowed;filter:grayscale(.35)}
.btn.rec{background:linear-gradient(145deg,#f43f5e,#dc2626);box-shadow:0 10px 22px rgba(244,63,94,.32);
  font-size:15px;padding:14px}
.btn.indigo{background:linear-gradient(145deg,#6366f1,#7c3aed);box-shadow:0 8px 20px rgba(99,102,241,.3)}
.btn.amber{background:linear-gradient(145deg,#f59e0b,#d97706);box-shadow:0 7px 18px rgba(245,158,11,.24)}
.btn.slate{background:linear-gradient(145deg,#3b4a63,#243147);border:1px solid var(--line2)}
.btn.danger{background:linear-gradient(145deg,#f43f5e,#b91c1c);box-shadow:0 7px 18px rgba(244,63,94,.26)}
.btn.ghost{background:rgba(148,163,184,.09);border:1px solid var(--line);color:#c7d3e8}
.btn.small{padding:10px 11px;font-size:12.5px;border-radius:10px}
.btn.mini{padding:8px 10px;font-size:12px;border-radius:9px;width:auto}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.actions{display:flex;flex-direction:column;gap:8px}
.hint{display:none;font-size:11.5px;color:#fcd34d;text-align:center;margin-top:-2px}
.hint.on{display:block}
.btn.gone{display:none}
.flabel{display:flex;align-items:center;justify-content:space-between;gap:6px}
.todaycue{border:0;background:rgba(99,102,241,.22);color:#cdd1ff;font:inherit;font-size:10.5px;font-weight:800;
  padding:2px 7px;border-radius:999px;cursor:pointer;line-height:1.45;letter-spacing:0}
.todaycue:hover{background:rgba(99,102,241,.38)}
.todaycue[hidden]{display:none}
/* ---------- input status ---------- */
.instatus{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:11px;
  border:1px solid;font-size:11.5px;font-weight:700;line-height:1.35;letter-spacing:-.01em}
.instatus[hidden]{display:none}
.instatus .iico{font-size:13px;line-height:1;flex:0 0 auto}
.instatus .itext{flex:1 1 auto;min-width:0}
.instatus .idb{flex:0 0 auto;font-variant-numeric:tabular-nums;font-weight:800;opacity:.9;white-space:nowrap}
.instatus .idb[hidden]{display:none}
.instatus .iret{border:1px solid rgba(255,255,255,.16);background:rgba(255,255,255,.08);color:inherit;
  font:inherit;font-size:11px;font-weight:800;padding:5px 8px;border-radius:8px;cursor:pointer;
  flex:0 0 auto;white-space:nowrap;transition:.15s}
.instatus .iret:hover{background:rgba(255,255,255,.16)}
.instatus .iret:disabled{opacity:.45;cursor:default}
.instatus .iret[hidden]{display:none}
.instatus.ok{background:rgba(34,197,94,.1);border-color:rgba(34,197,94,.3);color:#c2f2d6}
.instatus.check{background:rgba(99,102,241,.13);border-color:rgba(99,102,241,.34);color:#d3d6ff}
.instatus.warn{background:rgba(245,158,11,.12);border-color:rgba(245,158,11,.34);color:#fde1a9}
.instatus.err{background:rgba(244,63,94,.1);border-color:rgba(244,63,94,.34);color:#ffd0d7}
/* ---------- schedule ---------- */
.switch{position:relative;display:inline-block;width:44px;height:25px;flex:0 0 auto}
.switch input{opacity:0;width:100%;height:100%;margin:0;cursor:pointer;position:absolute;z-index:2}
.switch i{position:absolute;inset:0;background:rgba(100,116,139,.42);border-radius:999px;transition:.2s;pointer-events:none}
.switch i:before{content:"";position:absolute;width:19px;height:19px;left:3px;top:3px;background:#e2e8f0;
  border-radius:50%;transition:.2s;box-shadow:0 1px 3px rgba(0,0,0,.3)}
.switch input:checked+i{background:linear-gradient(145deg,#6366f1,#8b5cf6)}
.switch input:checked+i:before{transform:translateX(19px)}
.days{display:grid;grid-template-columns:repeat(7,1fr);gap:5px;margin:2px 0 10px}
.day{border:1px solid var(--line);background:rgba(2,6,23,.38);color:var(--muted);border-radius:10px;
  padding:11px 0;font:inherit;font-weight:800;font-size:13.5px;cursor:pointer;transition:.15s}
.day:hover{color:#dbe4f5;border-color:var(--line2)}
.day.on{background:linear-gradient(145deg,rgba(99,102,241,.9),rgba(139,92,246,.85));color:#fff;
  border-color:transparent;box-shadow:0 5px 13px rgba(99,102,241,.28)}
.next{display:flex;align-items:center;gap:10px;padding:13px 13px;border-radius:12px;
  background:linear-gradient(145deg,rgba(99,102,241,.16),rgba(139,92,246,.09));border:1px solid rgba(129,140,248,.26)}
.next .nicon{font-size:19px;flex:0 0 auto}
.next .ntext{font-size:14px;font-weight:800;letter-spacing:-.01em}
.next .nsub{font-size:11px;color:var(--muted);margin-top:2px}
/* ---------- settings ---------- */
.inline{display:flex;gap:8px;align-items:center}
.inline input{flex:1 1 auto}
.testmeter{display:flex;gap:2.5px;height:16px;margin:11px 0 7px}
.testmeter i{flex:1 1 auto;border-radius:3px;background:rgba(148,163,184,.15);transition:background .09s}
.testmeter i.on.g{background:#22c55e;box-shadow:0 0 8px rgba(34,197,94,.5)}
.testmeter i.on.y{background:#f59e0b;box-shadow:0 0 8px rgba(245,158,11,.5)}
.testmeter i.on.r{background:#f43f5e;box-shadow:0 0 8px rgba(244,63,94,.5)}
.logbox{height:176px;overflow-y:auto;background:rgba(2,6,23,.58);border:1px solid var(--line);
  border-radius:11px;padding:9px 10px;font-family:ui-monospace,"Consolas","D2Coding",monospace;
  font-size:10.5px;line-height:1.6;color:#a5b6d4;white-space:pre-wrap;word-break:break-word;
  scrollbar-width:thin;scrollbar-color:rgba(148,163,184,.35) transparent}
.logbox::-webkit-scrollbar{width:7px}
.logbox::-webkit-scrollbar-thumb{background:rgba(148,163,184,.28);border-radius:99px}
.link-btn{border:0;background:transparent;color:#a5b6d4;font:inherit;font-size:11.5px;font-weight:700;
  cursor:pointer;padding:2px 4px;border-radius:6px}
.link-btn:hover{color:#e8eefc;background:rgba(148,163,184,.12)}
/* ---------- banner ---------- */
.banner{border-radius:13px;padding:11px 12px;font-size:12px;line-height:1.5;display:flex;gap:9px;
  align-items:flex-start;border:1px solid;animation:fade .2s ease}
.banner[hidden]{display:none}
.banner .bico{font-size:15px;line-height:1.2;flex:0 0 auto}
.banner b{display:block;font-size:12.5px;margin-bottom:2px}
.banner .bsub2{color:inherit;opacity:.78;font-size:11px}
.banner.ok{background:rgba(34,197,94,.1);border-color:rgba(34,197,94,.32);color:#c2f2d6}
.banner.err{background:rgba(244,63,94,.1);border-color:rgba(244,63,94,.34);color:#ffd0d7}
.banner.info{background:rgba(148,163,184,.08);border-color:rgba(148,163,184,.2);color:#c3cfe4}
.banner.work{background:rgba(99,102,241,.12);border-color:rgba(99,102,241,.34);color:#d3d6ff}
.prog{height:4px;border-radius:99px;background:rgba(255,255,255,.12);margin-top:7px;overflow:hidden}
.prog i{display:block;height:100%;width:0;border-radius:99px;background:linear-gradient(90deg,#818cf8,#c4b5fd);transition:width .18s}
/* ---------- toast / offline ---------- */
.toast{position:fixed;left:50%;bottom:18px;transform:translate(-50%,18px);z-index:60;max-width:88%;
  padding:10px 15px;border-radius:11px;font-size:12.5px;font-weight:700;background:#1e293b;
  border:1px solid var(--line2);color:#e8eefc;box-shadow:0 12px 30px rgba(2,6,23,.5);
  opacity:0;pointer-events:none;transition:.22s;text-align:center}
.toast.show{opacity:1;transform:translate(-50%,0)}
.toast.err{background:#3f1420;border-color:rgba(244,63,94,.45);color:#ffd0d7}
.toast.ok{background:#12301f;border-color:rgba(34,197,94,.4);color:#c2f2d6}
.offline{position:fixed;inset:0;z-index:80;display:none;place-items:center;background:rgba(6,11,22,.9);
  backdrop-filter:blur(6px);text-align:center;padding:24px}
.offline.on{display:grid}
.offline h3{margin:0 0 6px;font-size:15px}
.offline p{margin:0;color:var(--muted);font-size:12.5px;line-height:1.6}
@media (max-height:660px){
  .timer{font-size:37px;margin:3px 0 0}
  .hdr{padding:10px 14px 7px}
  .card{padding:11px 12px}
  .btn.rec{padding:12px;font-size:14px}
}
@media (max-width:430px){
  .timer{font-size:38px}
  .grid2{grid-template-columns:1fr}
  .tab{font-size:11.5px}
}
</style>
</head>
<body>
<div class="app">
  <header class="hdr">
    <div class="hrow">
      <div class="logo">🎙️</div>
      <div class="btext">
        <h1>KYSPC 설교 녹음기</h1>
        <div class="bsub">새벽 설교 · 날샘 자동 업로드</div>
      </div>
      <button class="qbtn" id="quitTop" title="앱 종료">⏻</button>
    </div>
    <div class="badges">
      <span class="badge b-idle" id="badge"><span class="dot"></span>대기 중</span>
      <span class="chip" id="deviceChip" title="입력 장치">🎚️ 장치 확인 중…</span>
    </div>
  </header>

  <nav class="tabs" role="tablist">
    <button class="tab on" data-tab="record" role="tab">🎙️ 녹음</button>
    <button class="tab" data-tab="schedule" role="tab">⏰ 자동 예약</button>
    <button class="tab" data-tab="settings" role="tab">⚙️ 장치·설정</button>
  </nav>

  <main class="main" id="main">
    <!-- ================= 녹음 ================= -->
    <section class="pane on" id="pane-record">
      <div class="card timer-card" id="timerCard">
        <div class="trow">
          <span class="rdot" id="recDot"></span>
          <span class="tlabel" id="timerLabel">녹음 대기</span>
          <span class="tright" id="timerRight"></span>
        </div>
        <div class="timer" id="timer">00:00:00</div>
        <div class="meter" id="meter"></div>
        <div class="tfoot">
          <span><span id="sizeLabel">예상</span> <b id="estSize">0KB</b></span>
          <span id="meterNote">64kbps 모노 · 45분 ≈ 21MB</span>
        </div>
      </div>

      <div class="card">
        <div class="grid2">
          <label class="field"><span class="flabel"><span>설교 날짜</span><button type="button" class="todaycue" id="todayBtn" hidden>오늘로</button></span>
            <input type="date" id="dateInput"></label>
          <label class="field"><span>설교 제목 <em>선택</em></span>
            <input type="text" id="titleInput" maxlength="120" placeholder="예: 마가복음 1장"></label>
        </div>
      </div>

      <div class="instatus check" id="inputBanner" hidden>
        <span class="iico" id="inputIco">🎚️</span>
        <span class="itext" id="inputText">입력 신호 확인 중…</span>
        <span class="idb" id="inputDb" hidden></span>
        <button class="iret" id="inputRetry" type="button" hidden>다시 테스트</button>
      </div>

      <div class="actions">
        <button class="btn rec" id="startBtn">🔴 녹음 시작</button>
        <div class="row2">
          <button class="btn amber" id="pauseBtn" disabled>⏸️ 일시정지</button>
          <button class="btn slate" id="stopBtn" disabled>⏹️ 녹음 끝 &amp; 날샘 올리기</button>
        </div>
        <button class="btn ghost" id="fileBtn">📂 기존 파일 올리기</button>
        <input type="file" id="fileInput" accept=".mp3,.m4a,.wav,.aac,.ogg,audio/*" hidden>
        <div class="hint" id="deviceHint">먼저 ⚙️ 장치·설정 탭에서 입력 장치를 골라 주세요.</div>
      </div>

      <div class="banner ok" id="uploadBanner" hidden></div>

      <div class="card minirow">
        <span class="mico">⏰</span>
        <div class="mtext">
          <div class="mt1" id="recNextText">다음 자동 예약 —</div>
          <div class="mt2" id="recNextSub">자동 예약 탭에서 요일·시간을 바꿀 수 있습니다</div>
        </div>
        <button class="link-btn" data-goto="schedule">변경</button>
      </div>
    </section>

    <!-- ================= 자동 예약 ================= -->
    <section class="pane" id="pane-schedule">
      <div class="card">
        <div class="card-head">
          <div><h2>주중 자동 예약</h2><p>정한 시각에 자동으로 녹음하고 올립니다.</p></div>
          <label class="switch"><input type="checkbox" id="schedEnabled"><i></i></label>
        </div>
        <div class="days" id="dayChips"></div>
        <div class="grid2">
          <label class="field"><span>시작</span><input type="time" id="startTime"></label>
          <label class="field"><span>종료</span><input type="time" id="endTime"></label>
        </div>
        <div style="margin-top:10px"><button class="btn indigo small" id="saveSchedBtn">저장</button></div>
      </div>

      <div class="card">
        <div class="card-head"><h2>다음 예약</h2></div>
        <div class="next" id="nextBox">
          <span class="nicon">⏰</span>
          <div><div class="ntext" id="nextText">—</div><div class="nsub" id="nextSub"></div></div>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div><h2>Windows 시작 시 자동 실행</h2><p>PC를 켜 두면 예약 녹음이 저절로 돌아갑니다.</p></div>
          <label class="switch"><input type="checkbox" id="startupToggle"><i></i></label>
        </div>
      </div>
      <div class="card tip">
        <span class="tico">💡</span>
        <div>예약 녹음 중에는 PC가 절전으로 잠들지 않습니다. 전원은 켜 두세요.</div>
      </div>
    </section>

    <!-- ================= 장치·설정 ================= -->
    <section class="pane" id="pane-settings">
      <div class="card">
        <div class="card-head"><h2>오디오 입력 장치</h2><span class="small muted" id="ffmpegNote"></span></div>
        <select id="deviceSelect"></select>
        <div class="row2" style="margin-top:8px">
          <button class="btn slate small" id="refreshBtn">🔄 새로고침</button>
          <button class="btn slate small" id="testBtn">🎚️ 입력 테스트 (5초)</button>
        </div>
        <div class="testmeter" id="testMeter"></div>
        <div class="small muted" id="testResult">장치를 고른 뒤 입력 테스트로 소리를 확인하세요. (5초)</div>
      </div>

      <div class="card">
        <div class="card-head"><h2>서버 연결</h2></div>
        <div class="inline">
          <input id="pinInput" type="password" inputmode="numeric" autocomplete="off" placeholder="방송실 PIN">
          <button class="btn slate mini" id="connBtn">🔗 연결 확인</button>
        </div>
        <div class="small muted" id="connResult" style="margin-top:7px">기본 PIN 은 15015 입니다.</div>
      </div>

      <div class="card">
        <div class="card-head"><h2>활동 기록</h2>
          <button class="link-btn" id="openFolderBtn">📁 녹음 폴더</button></div>
        <div class="logbox" id="logBox"></div>
      </div>

      <div class="card">
        <div class="card-head">
          <div><h2>앱 종료</h2><p>창만 닫으면 예약 녹음은 계속 돌아갑니다.<br>완전히 끄려면 여기를 누르세요.</p></div>
        </div>
        <button class="btn danger small" id="quitBtn">⏻ 앱 완전히 종료</button>
      </div>
    </section>
  </main>
</div>

<div class="toast" id="toast"></div>
<div class="offline" id="offline">
  <div>
    <h3>녹음기와 연결이 끊겼습니다</h3>
    <p>프로그램이 꺼졌거나 다시 시작되는 중입니다.<br>바탕화면의 <b>KYSPC 설교 녹음기</b>를 다시 눌러 주세요.</p>
  </div>
</div>

<script>
(function(){
"use strict";
var TOKEN="__TOKEN__";
function $(s){return document.querySelector(s)}
function $$(s){return Array.prototype.slice.call(document.querySelectorAll(s))}
var S={state:null, at:0, tab:"record", dirty:false, uploadPct:null,
       devicesKey:null, logKey:"", pinSet:false, lastTestAt:0, online:true,
       logPinned:true, metaInit:false, userEditedDate:false, lastDate:"", lastDay:"",
       lastTitle:""};

function apiGet(path){
  return fetch(path,{method:"GET",headers:{}}).then(readJson);
}
function apiPost(path, body){
  return fetch(path,{
    method:"POST",
    headers:{"Content-Type":"application/json","X-KYSPC-Token":TOKEN},
    body:JSON.stringify(body||{})
  }).then(readJson);
}
function readJson(r){
  return r.json().catch(function(){return {ok:false,error:"서버 응답을 읽지 못했습니다."}})
  .then(function(j){
    if(!r.ok || j.ok===false){throw new Error(j.error||("HTTP "+r.status))}
    return j;
  });
}

function toast(msg, kind){
  var t=$("#toast");
  t.textContent=msg;
  t.className="toast show "+(kind||"");
  clearTimeout(t._h);
  t._h=setTimeout(function(){t.className="toast"},3400);
}

function pad(n){return (n<10?"0":"")+n}
function fmt(sec){
  sec=Math.max(0,Math.floor(sec||0));
  return pad(Math.floor(sec/3600))+":"+pad(Math.floor(sec%3600/60))+":"+pad(sec%60);
}
function fmtIn(sec){
  sec=Math.max(0,Math.round(sec||0));
  if(sec<60){return sec+"초 후"}
  var m=Math.round(sec/60);
  if(m<60){return m+"분 후"}
  var h=Math.floor(m/60), mm=m%60;
  if(h<24){return mm? h+"시간 "+mm+"분 후" : h+"시간 후"}
  var d=Math.floor(h/24);
  return d+"일 "+(h%24)+"시간 후";
}
function clamp(v,a,b){return v<a?a:(v>b?b:v)}
function sizeInfo(s, el){
  var est=(el*8000/1048576);
  if(s.status==="recording"||s.status==="paused"||s.status==="stopping"){return ["예상", fmtSize(est)]}
  if(s.lastUpload && s.lastUpload.ok){return ["업로드", fmtSize(s.lastUpload.mb)]}
  if(s.lastDuration){return ["마지막", fmtSize(est)]}
  return ["예상", "0KB"];
}
function fmtSize(mb){
  if(!isFinite(mb)||mb<=0){return "0KB"}
  return mb>=0.1? mb.toFixed(1)+"MB" : Math.round(mb*1024)+"KB";
}

/* ---------- meters ---------- */
function buildMeter(el, n){
  var html="";
  for(var i=0;i<n;i++){
    var cls = i<Math.round(n*0.6)?"g":(i<Math.round(n*0.85)?"y":"r");
    html+='<i class="'+cls+'"></i>';
  }
  el.innerHTML=html;
}
function paintMeter(el, db){
  var bars=el.children, n=bars.length, active=0;
  if(db!==null && db!==undefined && isFinite(db)){
    active=Math.round(clamp((db+60)/60,0,1)*n);
  }
  for(var i=0;i<n;i++){
    var b=bars[i];
    if(i<active){ if(!b.classList.contains("on")) b.classList.add("on"); }
    else if(b.classList.contains("on")){ b.classList.remove("on"); }
  }
}

/* ---------- tabs ---------- */
function setTab(name){
  S.tab=name;
  $$(".tab").forEach(function(b){b.classList.toggle("on", b.dataset.tab===name)});
  $$(".pane").forEach(function(p){p.classList.toggle("on", p.id==="pane-"+name)});
  $("#main").scrollTop=0;
  if(name==="settings"){                 // 숨겨져 있을 때는 scrollHeight 가 0 이라
    var box=$("#logBox");                // 탭을 열 때 맨 최신 기록으로 맞춘다
    if(box){S.logPinned=true; box.scrollTop=box.scrollHeight}
  }
}
$$(".tab").forEach(function(b){b.addEventListener("click",function(){setTab(b.dataset.tab)})});
$$("[data-goto]").forEach(function(b){b.addEventListener("click",function(){setTab(b.dataset.goto)})});
$("#deviceChip").addEventListener("click",function(){setTab("settings")});

/* ---------- render ---------- */
function state(){return S.state}

function renderBadge(s){
  var b=$("#badge");
  var map={
    idle:{cls:"b-idle", text:"대기 중"},
    recording:{cls:"b-rec", text:"🔴 녹음 중"},
    paused:{cls:"b-pause", text:"⏸️ 일시정지"},
    uploading:{cls:"b-up", text:"☁️ 업로드 중"},
    stopping:{cls:"b-up", text:"⏳ 마무리 중"}
  };
  var m=map[s.status]||map.idle;
  var text=m.text, cls=m.cls;
  if(s.status==="idle" && s.schedule && s.schedule.enabled){cls="b-wait";text="⏰ 자동 예약 대기"}
  if(s.status==="uploading" && s.uploadStage==="converting"){text="☁️ 변환 중"}
  b.className="badge "+cls;
  b.innerHTML=(cls==="b-idle"? '<span class="dot"></span>' : '<span class="dot"></span>')+text;

  var chip=$("#deviceChip");
  var dev=s.device||"";
  chip.textContent="🎚️ "+(dev||"장치 없음");
  chip.title=dev? dev : "입력 장치를 고르지 못했습니다";
  chip.className="chip"+(dev?"":" warn");
}

function currentElapsed(s){
  if(s.status==="recording"||s.status==="paused"){
    var v=s.elapsed||0;
    if(s.status==="recording"){v+=(performance.now()-S.at)/1000}
    return v;
  }
  return s.lastDuration||0;
}

function renderTimer(s){
  var el=currentElapsed(s);
  var t=$("#timer");
  t.textContent=fmt(el);
  var running=s.status==="recording", paused=s.status==="paused",
      busy=(s.status==="uploading"||s.status==="stopping");
  t.className="timer"+(running?" rec":(paused?" pause":""));
  $("#timerCard").className="card timer-card"+(running?" rec":"");
  $("#recDot").className="rdot"+(running?" on":(paused?" pause":""));
  $("#timerLabel").textContent = running? "녹음 중"
    : paused? "일시정지"
    : busy? (s.uploadStage==="converting"? "파일 변환 중" : "업로드 중")
    : (s.lastDuration? "마지막 녹음" : "녹음 대기");
  $("#timerRight").textContent = s.auto? "자동 예약" : (s.title? s.title : (s.date||""));

  var si=sizeInfo(s, el);
  $("#sizeLabel").textContent=si[0];
  $("#estSize").textContent=si[1];
  $("#meterNote").textContent = (running && s.meterOk===false)? "음량 미터 없이 녹음 중"
    : "64kbps 모노 · 45분 ≈ 21MB";
  paintMeter($("#meter"), running? s.level : null);
}

function renderButtons(s){
  var rec=(s.status==="recording"), paused=(s.status==="paused"),
      busy=(s.status==="uploading"||s.status==="stopping"),
      hasDev=!!s.device;
  var start=$("#startBtn");
  var testing=!!(s.test && s.test.running);
  start.disabled = !(s.status==="idle") || !hasDev || testing;
  start.textContent = busy? "⏳ 처리 중…" : "🔴 녹음 시작";
  // 녹음 중에는 큰 시작 버튼을 감추고 일시정지·끝 버튼만 남긴다
  start.classList.toggle("gone", rec || paused || s.status==="stopping");
  $("#deviceHint").className="hint"+(hasDev?"":" on");
  var p=$("#pauseBtn");
  p.disabled=!(rec||paused);
  p.textContent = paused? "▶️ 재개" : "⏸️ 일시정지";
  p.className="btn "+(paused?"indigo":"amber");
  var st=$("#stopBtn");
  st.disabled=!(rec||paused);
  st.textContent = (s.status==="stopping")? "⏳ 저장 중…" : "⏹️ 녹음 끝 & 날샘 올리기";
  $("#fileBtn").disabled = (s.status!=="idle") || s.uploading;
  $("#fileInput").disabled = $("#fileBtn").disabled;
}

function syncTodayCue(s){
  var d=$("#dateInput"), b=$("#todayBtn");
  if(!d||!b){return}
  var today=(s&&s.today)||"";
  b.hidden = !(today && d.value && d.value!==today);
}

function renderMeta(s){
  var d=$("#dateInput"), ti=$("#titleInput");
  var sd=s.date||"", st=s.today||sd;
  if(!S.metaInit){
    S.metaInit=true; S.lastDate=sd; S.lastDay=st; S.lastTitle=s.title||"";
    if(sd){d.value=sd}
    if(s.title){ti.value=s.title}
    syncTodayCue(s);
    return;
  }
  // 자정이 지나 서버 날짜가 '오늘'로 넘어가면 화면의 날짜 칸도 따라 바꾼다.
  // (사용자가 날짜 칸에 입력 중이거나 직접 고른 날짜가 남아 있으면 건드리지 않는다)
  var dayChanged=!!(st && S.lastDay && st!==S.lastDay);
  if(st && st!==S.lastDay){S.lastDay=st}
  if(dayChanged){S.userEditedDate=false}
  if(sd && sd!==S.lastDate && document.activeElement!==d && (dayChanged || !S.userEditedDate)){
    d.value=sd; S.lastDate=sd;
  }
  if((s.title||"")!==(S.lastTitle||"")){
    S.lastTitle=s.title||"";
    if(document.activeElement!==ti){ti.value=S.lastTitle}
  }
  syncTodayCue(s);
}

function renderInputStatus(s){
  var el=$("#inputBanner"), ico=$("#inputIco"), txt=$("#inputText"),
      db=$("#inputDb"), retry=$("#inputRetry");
  if(!el){return}
  var t=s.test||{}, ff=(s.ffmpeg||{}).ok;
  var hasDevs=(s.devices||[]).length>0;
  var idle=(s.status==="idle");
  var cls="check", ic="🎚️", msg="입력 신호 확인 중…", dbtxt="", showRetry=false;
  var hasMax=(t.max!==null&&t.max!==undefined);
  var hasMean=(t.mean!==null&&t.mean!==undefined);
  if(ff===false){
    cls="err"; ic="⚠️"; msg="ffmpeg 를 찾지 못했습니다 — install.bat 을 실행해 주세요";
  }else if(t.running){
    cls="check"; ic="🎚️"; msg="입력 신호 확인 중…";
    dbtxt=(t.remaining>0? Math.max(1,Math.ceil(t.remaining))+"초" : "");
  }else if(s.deviceError){
    cls="err"; ic="⚠️";
    msg="장치 목록을 읽지 못했어요 — "+String(s.deviceError).replace(/\n/g," ");
    showRetry=true;
  }else if(s.devicesLoading && !hasDevs){
    cls="check"; ic="🎚️"; msg="입력 장치를 찾는 중…";
  }else if(!hasDevs){
    cls="warn"; ic="🔌"; msg="입력 장치를 찾지 못했어요 — 케이블을 다시 꽂아 보세요";
    showRetry=true;
  }else if(t.error){
    cls="err"; ic="⚠️"; msg="입력 확인 실패 — "+String(t.error).replace(/\n/g," ");
    showRetry=true;
  }else if(hasMax || hasMean){
    var mx=Number(hasMax? t.max : t.mean);
    if(isFinite(mx) && mx < -45){
      cls="warn"; ic="🔌"; msg="소리가 거의 없어요 — 케이블을 다시 꽂아 보세요";
      dbtxt="최대 "+Math.round(mx)+" dB"; showRetry=true;
    }else{
      cls="ok"; ic="✅"; msg="입력 정상";
      dbtxt="최대 "+Math.round(mx)+" dB"; showRetry=true;
    }
  }else if(s.startupTestPending){
    cls="check"; ic="🎚️"; msg="입력 신호 확인 중…";
  }else{
    cls="warn"; ic="🎚️"; msg="입력 신호를 아직 확인하지 않았어요";
    showRetry=true;
  }
  el.hidden=false;
  el.className="instatus "+cls;
  ico.textContent=ic;
  txt.textContent=msg;
  db.textContent=dbtxt;
  db.hidden=!dbtxt;
  retry.hidden=!(showRetry && idle);
  retry.disabled=!!t.running;
}

function renderUpload(s){
  var el=$("#uploadBanner");
  var work=s.uploading, lu=s.lastUpload;
  if(S.uploadPct!==null){
    el.hidden=false; el.className="banner work";
    el.innerHTML='<span class="bico">📤</span><div><b>파일을 보내는 중… '+S.uploadPct+'%</b>'+
      '<div class="prog"><i style="width:'+S.uploadPct+'%"></i></div></div>';
    return;
  }
  if(work){
    el.hidden=false; el.className="banner work";
    el.innerHTML='<span class="bico">☁️</span><div><b>'+
      (s.uploadStage==="converting"? "mp3 로 변환하고 있어요…" : "날샘 앱에 올리는 중이에요…")+
      '</b><div class="bsub2">창을 닫아도 업로드는 계속됩니다.</div></div>';
    return;
  }
  if(!lu){
    el.hidden=false; el.className="banner info";
    el.innerHTML='<span class="bico">📤</span><div><b>녹음이 끝나면 자동으로 올라갑니다</b>'+
      '<div class="bsub2">날샘 앱(KYSPC_설교음성)에 YYYY-MM-DD.mp3 로 저장됩니다. 45분 ≈ 21MB.</div></div>';
    return;
  }
  el.hidden=false;
  if(lu.ok){
    el.className="banner ok";
    el.innerHTML='<span class="bico">✅</span><div><b>'+lu.date+' 업로드 완료 · '+fmtSize(lu.mb)+'</b>'+
      '<div class="bsub2">'+lu.at+' · '+lu.fileName+(lu.replaced? " · 기존 파일 교체":"")+
      (lu.title? " · "+lu.title:"")+'</div></div>';
  }else{
    el.className="banner err";
    el.innerHTML='<span class="bico">⚠️</span><div><b>업로드 실패 — 파일은 PC에 있습니다</b>'+
      '<div class="bsub2">'+lu.at+' · '+String(lu.message||"").replace(/\n/g," ")+'</div></div>';
  }
}

function renderSchedule(s){
  var sch=s.schedule||{days:[],start:"05:30",end:"06:15",enabled:true};
  $("#schedEnabled").checked=!!sch.enabled;
  $("#startupToggle").checked=!!s.startup;
  if(!S.dirty){
    if(document.activeElement!==$("#startTime")) $("#startTime").value=sch.start||"05:30";
    if(document.activeElement!==$("#endTime")) $("#endTime").value=sch.end||"06:15";
    var days=sch.days||[];
    $$("#dayChips .day").forEach(function(b){
      b.classList.toggle("on", days.indexOf(parseInt(b.dataset.d,10))>=0);
    });
  }
  var n=s.nextRun;
  $("#recNextText").textContent = n? ("다음 자동 예약 — "+n.label+", "+fmtIn(n.inSec)+" 시작")
    : (sch.enabled? "다음 자동 예약 — 요일을 골라 주세요" : "자동 예약이 꺼져 있습니다");
  $("#recNextSub").textContent = sch.enabled
    ? ("요일 "+((sch.days||[]).map(function(d){return ["월","화","수","목","금","토","일"][d]}).join("·")||"없음")
       +" · "+(sch.start||"")+"~"+(sch.end||""))
    : "자동 예약 탭에서 켤 수 있습니다";
  if(n){
    $("#nextText").textContent=n.label;
    $("#nextSub").textContent=fmtIn(n.inSec)+" 시작 · "+(sch.start||"")+"~"+(sch.end||"");
  }else{
    $("#nextText").textContent = sch.enabled? "예약 요일을 골라 주세요" : "예약이 꺼져 있습니다";
    $("#nextSub").textContent = sch.enabled? "요일을 하나 이상 선택해야 예약이 돕니다." : "";
  }
}

function renderSettings(s){
  var sel=$("#deviceSelect");
  var key=(s.devices||[]).join("|");
  if(key!==S.devicesKey){
    S.devicesKey=key;
    sel.innerHTML="";
    if(!s.devices.length){
      var o=document.createElement("option");
      o.value=""; o.textContent=(s.devicesLoading? "장치를 찾는 중…" : "장치 없음 — 새로고침을 눌러 주세요");
      sel.appendChild(o);
    }else{
      s.devices.forEach(function(name){
        var op=document.createElement("option");
        op.value=name; op.textContent=name; sel.appendChild(op);
      });
    }
  }
  if(s.device && sel.value!==s.device){sel.value=s.device}
  $("#ffmpegNote").textContent = s.ffmpeg && s.ffmpeg.ok? "" : "ffmpeg 없음";
  if(!S.pinSet && s.pin){$("#pinInput").value=s.pin; S.pinSet=true}

  var t=s.test||{};
  var db=(t.running? t.level : t.mean);
  paintMeter($("#testMeter"), t.running? t.level : (t.mean!==null&&t.mean!==undefined? t.mean : null));
  if(t.running){
    $("#testResult").textContent="소리를 재는 중… "+ (t.remaining>0? t.remaining+"초" : "");
  }else if(t.error){
    $("#testResult").textContent="테스트 실패 — "+String(t.error).replace(/\n/g," ");
  }else if(t.mean!==null&&t.mean!==undefined){
    var msg="평균 "+t.mean+" dB · 최대 "+t.max+" dB";
    if(t.max!==null&&t.max<-45){msg+="  ⚠ 소리가 거의 없습니다"}
    $("#testResult").textContent=msg;
  }
}

function renderLogs(s){
  var logs=s.logs||[];
  var key=logs.length+":"+(logs[logs.length-1]||"");
  if(key===S.logKey){return}
  S.logKey=key;
  var box=$("#logBox");
  box.textContent=logs.join("\n");
  if(S.logPinned){box.scrollTop=box.scrollHeight}   // 사용자가 위로 올렸으면 그대로 둔다
}

function render(){
  var s=S.state;
  if(!s){return}
  try{
    renderBadge(s); renderTimer(s); renderButtons(s); renderMeta(s);
    renderInputStatus(s);
    renderUpload(s); renderSchedule(s); renderSettings(s); renderLogs(s);
  }catch(e){ if(window.console){console.error(e)} }
}

/* ---------- polling ---------- */
var busy=false;
function refresh(){
  if(busy){return}
  busy=true;
  apiGet("/api/state").then(function(j){
    if(j && j.state){
      S.state=j.state; S.at=performance.now();
      if(!S.online){S.online=true; $("#offline").classList.remove("on")}
      render();
    }
  }).catch(function(){
    if(S.online){S.online=false; $("#offline").classList.add("on")}
  }).then(function(){busy=false});
}

/* ---------- actions ---------- */
function act(promise, okMsg){
  return promise.then(function(j){
    if(j && j.state){S.state=j.state; S.at=performance.now(); render()}
    if(okMsg){toast(okMsg,"ok")}
    return j;
  }).catch(function(e){
    toast(e.message||"실패했습니다","err");
    refresh();
    throw e;
  });
}

$("#startBtn").addEventListener("click",function(){
  var btn=this; btn.disabled=true;
  var dv=$("#dateInput").value || ((S.state&&S.state.date)||"");
  act(apiPost("/api/start",{date:dv, title:$("#titleInput").value}),
      "녹음을 시작했습니다")
    .catch(function(){}).then(function(){refresh()});
});

$("#pauseBtn").addEventListener("click",function(){
  // 화면 상태가 잠깐 낡아도 서버가 실제 상태를 보고 일시정지/재개를 고른다
  apiPost("/api/toggle-pause",{}).then(function(j){
    if(j.state){S.state=j.state; S.at=performance.now(); render()}
    toast(j.status==="paused"? "일시정지했습니다" : "재개했습니다", "ok");
  }).catch(function(e){
    toast(e.message||"실패했습니다","err");
    refresh();
  });
});

$("#stopBtn").addEventListener("click",function(){
  act(apiPost("/api/stop",{}), "녹음을 마치고 업로드를 시작합니다")
    .catch(function(){}).then(function(){refresh()});
});

$("#fileBtn").addEventListener("click",function(){$("#fileInput").click()});
$("#dateInput").addEventListener("input",function(){
  var s=S.state||{};
  S.userEditedDate = !!(this.value && s.today && this.value!==s.today);
  syncTodayCue(s);
});
$("#dateInput").addEventListener("change",function(){
  var s=S.state||{};
  S.userEditedDate = !!(this.value && s.today && this.value!==s.today);
  syncTodayCue(s);
});
$("#todayBtn").addEventListener("click",function(e){
  e.preventDefault(); e.stopPropagation();
  var s=S.state||{};
  var d=$("#dateInput");
  if(s.today){d.value=s.today; S.lastDate=s.today}
  S.userEditedDate=false;
  syncTodayCue(s);
});
$("#inputRetry").addEventListener("click",function(){
  var btn=this; btn.disabled=true;
  apiPost("/api/input-test",{duration:3, rescan:true}).then(function(j){
    if(j && j.state){S.state=j.state; S.at=performance.now(); render()}
  }).catch(function(e){
    toast(e.message||"입력 확인을 시작하지 못했습니다","err");
    refresh();
  });
});
$("#fileInput").addEventListener("change",function(e){
  var f=e.target.files&&e.target.files[0];
  e.target.value="";
  if(!f){return}
  uploadFile(f);
});

function uploadFile(f){
  var s=state()||{};
  var q="?name="+encodeURIComponent(f.name)+"&date="+encodeURIComponent(s.date||"")+
        "&title="+encodeURIComponent($("#titleInput").value||"");
  var xhr=new XMLHttpRequest();
  xhr.open("POST","/api/upload"+q,true);
  xhr.setRequestHeader("Content-Type","application/octet-stream");
  xhr.setRequestHeader("X-KYSPC-Token",TOKEN);
  S.uploadPct=0; renderUpload(s);
  xhr.upload.onprogress=function(ev){
    if(ev.lengthComputable){
      S.uploadPct=Math.round(ev.loaded/ev.total*100);
      renderUpload(state()||{});
    }
  };
  xhr.onload=function(){
    S.uploadPct=null;
    var j={};
    try{j=JSON.parse(xhr.responseText||"{}")}catch(_){}
    if(xhr.status>=400 || j.ok===false){
      var el=$("#uploadBanner");
      el.hidden=false; el.className="banner err";
      el.innerHTML='<span class="bico">⚠️</span><div><b>파일을 올리지 못했습니다</b>'+
        '<div class="bsub2">'+String(j.error||("HTTP "+xhr.status)).replace(/\n/g," ")+'</div></div>';
      toast(j.error||"파일을 올리지 못했습니다","err");
    }else{
      toast("업로드를 시작했습니다","ok");
    }
    refresh();
  };
  xhr.onerror=function(){
    S.uploadPct=null;
    toast("파일을 보내지 못했습니다","err");
    refresh();
  };
  xhr.send(f);
}

$("#dayChips").innerHTML=["월","화","수","목","금","토","일"].map(function(d,i){
  return '<button class="day" data-d="'+i+'" type="button">'+d+'</button>';
}).join("");
$$("#dayChips .day").forEach(function(b){
  b.addEventListener("click",function(){
    b.classList.toggle("on");
    S.dirty=true;
  });
});
["#startTime","#endTime"].forEach(function(sel){
  $(sel).addEventListener("input",function(){S.dirty=true});
});
$("#schedEnabled").addEventListener("change",function(){S.dirty=true; saveSchedule()});

function saveSchedule(){
  var days=[];
  $$("#dayChips .day").forEach(function(b){
    if(b.classList.contains("on")){days.push(parseInt(b.dataset.d,10))}
  });
  act(apiPost("/api/schedule",{
    enabled:$("#schedEnabled").checked,
    days:days,
    start:$("#startTime").value,
    end:$("#endTime").value
  }),"예약을 저장했습니다").then(function(){
    S.dirty=false;
  }).catch(function(){});
}

$("#saveSchedBtn").addEventListener("click",saveSchedule);

$("#startupToggle").addEventListener("change",function(){
  var on=this.checked;
  act(apiPost("/api/startup",{enabled:on}), on? "시작 시 자동 실행을 켰습니다" : "시작 시 자동 실행을 껐습니다")
    .catch(function(){}).then(function(){refresh()});
});

$("#deviceSelect").addEventListener("change",function(){
  var name=this.value;
  if(!name){return}
  act(apiPost("/api/device",{name:name}), "입력 장치: "+name).catch(function(){});
});

$("#refreshBtn").addEventListener("click",function(){
  act(apiPost("/api/devices/refresh",{}), null).then(function(){toast("장치 목록을 다시 읽습니다","ok")})
    .catch(function(){});
});

$("#testBtn").addEventListener("click",function(){
  $("#testResult").textContent="소리를 재는 중…";
  act(apiPost("/api/input-test",{duration:5, rescan:true}), null).catch(function(){});
});

$("#connBtn").addEventListener("click",function(){
  var pin=$("#pinInput").value.trim();
  $("#connResult").textContent="확인 중…";
  apiPost("/api/pin",{pin:pin}).then(function(){return apiPost("/api/check-connection",{})})
    .then(function(){
      $("#connResult").textContent="연결 확인을 시작했습니다. 결과는 활동 기록에 나옵니다.";
      toast("서버 연결을 확인합니다","ok");
      setTimeout(refresh,1500); setTimeout(refresh,4000);
    }).catch(function(e){
      $("#connResult").textContent="실패 — "+(e.message||"");
    });
});

$("#openFolderBtn").addEventListener("click",function(){
  apiPost("/api/open-folder",{}).then(function(j){
    if(j.ok===false){toast(j.error||"폴더를 열지 못했습니다","err")}
  }).catch(function(e){toast(e.message,"err")});
});

function doQuit(){
  var s=state()||{};
  var msg = (s.status==="recording"||s.status==="paused")
    ? "아직 녹음 중입니다. 녹음을 저장하고 앱을 끌까요? (업로드는 되지 않습니다)"
    : "앱을 완전히 끌까요? 예약 녹음도 함께 멈춥니다.";
  if(!window.confirm(msg)){return}
  apiPost("/api/quit",{}).then(function(){
    $("#offline").classList.add("on");
    $("#offline").innerHTML="<div><h3>녹음기를 종료했습니다</h3><p>이 창을 닫으셔도 됩니다.</p></div>";
    try{window.close()}catch(_){}
  }).catch(function(e){toast(e.message,"err")});
}
$("#quitBtn").addEventListener("click",doQuit);
$("#quitTop").addEventListener("click",doQuit);

/* ---------- boot ---------- */
$("#logBox").addEventListener("scroll", function(){
  var b=this;
  S.logPinned=(b.scrollHeight-b.scrollTop-b.clientHeight)<40;
});
buildMeter($("#meter"),20);
buildMeter($("#testMeter"),24);
window.addEventListener("focus",function(){refresh()});
document.addEventListener("visibilitychange",function(){if(!document.hidden){refresh()}});
refresh();
setInterval(refresh,600);
// 타이머만 250ms 마다 부드럽게 갱신(전체 다시 그리기는 상태가 바뀔 때만)
setInterval(function(){
  var s=S.state;
  if(!s){return}
  var el=currentElapsed(s);
  $("#timer").textContent=fmt(el);
  var si=sizeInfo(s, el);
  $("\u0023sizeLabel").textContent=si[0];
  $("\u0023estSize").textContent=si[1];
  paintMeter($("#meter"), s.status==="recording"? s.level : null);
},250);
})();
</script>
</body>
</html>
"""


# ------------------------------------------------------------------ 실행

def probe_health(port, timeout=2.0):
    """그 포트에 우리 앱이 떠 있는지 확인. 떠 있으면 응답 dict."""
    try:
        req = urllib.request.Request("http://%s:%d/api/health" % (HOST, port),
                                     headers={"User-Agent": "kyspc-sermon-recorder/" + APP_VERSION})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads((r.read() or b"{}").decode("utf-8", "replace"))
        if data.get("app") == APP_NAME:
            return data
    except Exception:
        return None
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--no-browser", action="store_true",
                        help="창을 띄우지 않고 서버만 연다(점검용)")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-bind-check", action="store_true",
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    ensure_dirs()
    state = AppState()

    httpd = None
    chosen = None
    first_error = None
    for i in range(PORT_TRIES):
        cand = args.port + i
        try:
            httpd = RecorderHTTPServer((HOST, cand), Handler, state)
            chosen = cand
            break
        except OSError as e:
            first_error = first_error or e
            existing = probe_health(cand)
            if existing:
                url = "http://%s:%d/" % (HOST, cand)
                if args.no_browser:
                    sys.stdout.write("이미 실행 중입니다: %s\n" % url)
                elif not focus_existing_window():
                    open_app_window(url)
                return 0
            continue

    if httpd is None or chosen is None:
        show_error_box(APP_NAME,
                       "녹음기를 열지 못했습니다.\n\n포트 %d~%d 를 다른 프로그램이 쓰고 있습니다.\n"
                       "PC를 다시 시작한 뒤 다시 실행해 주세요.\n\n(%s)"
                       % (args.port, args.port + PORT_TRIES - 1, first_error))
        return 1

    state.port = chosen
    url = "http://%s:%d/" % (HOST, chosen)
    state.log("%s v%s 시작 — %s (포트 %d, ffmpeg: %s)"
              % (APP_NAME, APP_VERSION, APP_DIR, chosen, state.ffmpeg))
    if not state.ffmpeg_ok:
        state.log("⚠ ffmpeg 를 확인하지 못했습니다. install.bat 을 실행해 주세요.")

    server_thread = threading.Thread(target=httpd.serve_forever, name="http",
                                     daemon=True)
    server_thread.start()
    sched_thread = threading.Thread(target=state.scheduler_loop,
                                    args=(state.stop_event,), name="sched",
                                    daemon=True)
    sched_thread.start()
    state.log("입력 장치 목록을 읽는 중…")
    state.refresh_devices_async()

    if not args.no_browser:
        mode = open_app_window(url)
        if mode == "app":
            state.log("앱 창을 열었습니다 (%s)" % url)
        elif mode == "browser":
            state.log("기본 브라우저로 열었습니다 (%s)" % url)
        else:
            state.log("창을 열지 못했습니다. 직접 여세요: %s" % url)

    try:
        while not state.stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        state.log("Ctrl+C — 종료합니다.")
    state.shutdown_all()
    try:
        httpd.shutdown()
    except Exception:
        pass
    try:
        httpd.server_close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
