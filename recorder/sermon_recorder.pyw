#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KYSPC 설교 녹음기 — 방송실 Windows PC용

  · 믹서(또는 오디오 인터페이스)의 소리를 64kbps 모노 MP3로 녹음
  · 녹음이 끝나면 `KYSPC 날샘 묵상` 앱의 구글 드라이브 `KYSPC_설교음성` 폴더에
    `YYYY-MM-DD.mp3` 이름으로 자동 업로드 (날샘 앱이 자동으로 연결)
  · 월~금 05:30~06:15 자동 녹음 예약 (요일·시간 수정 가능)
  · 녹음 파일은 PC의 recordings 폴더에도 백업

필요한 것: Python 3.9+ (tkinter 포함), ffmpeg
설치: install.bat 더블클릭 1회 → 바탕화면 `KYSPC 설교 녹음기` 바로가기
"""

import base64
import ctypes
import glob
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import deque
from datetime import date, datetime

# tkinter 는 Windows 파이썬에 기본 포함된다. 없는 환경(테스트 등)에서도
# 아래 순수 함수들은 그대로 쓸 수 있도록 import 실패를 견딘다.
GUI_IMPORT_ERROR = None
try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    GUI_AVAILABLE = True
except Exception as _e:  # pragma: no cover
    tk = None
    filedialog = messagebox = ttk = None
    GUI_AVAILABLE = False
    GUI_IMPORT_ERROR = _e

# ---------------------------------------------------------------- 기본 설정

APP_NAME = "KYSPC 설교 녹음기"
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
MAX_UPLOAD_MB = 32       # 이보다 크면 64k 모노 mp3로 다시 인코딩

DAY_NAMES = ["월", "화", "수", "목", "금", "토", "일"]   # datetime.weekday() 0=월

MIME_BY_EXT = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".aac": "audio/aac",
}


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
    found = []
    try:
        pattern = os.path.join(base, "**", "bin", exe)
        found = glob.glob(pattern, recursive=True)
    except Exception:
        found = []
    return found


def find_ffmpeg():
    """ffmpeg 실행 파일을 찾는다(설치 폴더 → PATH → winget 폴더 순)."""
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    candidates = [
        os.path.join(APP_DIR, exe),
        os.path.join(APP_DIR, "bin", exe),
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
                    candidates += glob.glob(os.path.join(base, name, "**", "bin", exe), recursive=False)
        candidates += [r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\ffmpeg\ffmpeg.exe"]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return exe   # PATH 에 있을 것으로 기대하고 그대로 시도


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
    """자동 녹음을 시작해야 하는가."""
    if not in_schedule_window(schedule, now):
        return False
    return str(last_auto_date or "") != now.strftime("%Y-%m-%d")


# ----------------------------------------------------------------- 녹음기

class RecordingError(RuntimeError):
    pass


class Recorder(object):
    """ffmpeg dshow 로 세그먼트를 이어 붙여 MP3 한 파일을 만든다.
    일시정지 = 현재 세그먼트 종료, 재개 = 새 세그먼트 시작 → 마지막에 concat.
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

    # --- 내부 -------------------------------------------------------
    def _drain(self, pipe):
        try:
            for raw in iter(pipe.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._stderr.append(line)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _input_args(self):
        return ["-f", "dshow", "-i", "audio=%s" % self.device]

    def _start_segment(self):
        idx = len(self.parts) + 1
        path = os.path.join(self.tmp_dir, "%s_part%02d.mp3" % (self.date_str, idx))
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-y"] + self._input_args() + [
            "-ac", CHANNELS, "-ar", SAMPLE_RATE,
            "-c:a", "libmp3lame", "-b:a", BITRATE,
            path,
        ]
        self._stderr.clear()
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=_run_flags(),
            )
        except FileNotFoundError:
            raise RecordingError("ffmpeg 를 실행할 수 없습니다: %s" % self.ffmpeg)
        self._reader = threading.Thread(target=self._drain, args=(self.proc.stderr,),
                                        daemon=True)
        self._reader.start()
        self.parts.append(path)
        self.seg_started = time.monotonic()
        # 장치 이름이 틀리면 ffmpeg 가 곧바로 죽는다 → 1.5초 뒤 확인
        time.sleep(1.5)
        if self.proc.poll() is not None:
            msg = " / ".join(list(self._stderr)[-3:]) or "알 수 없는 오류"
            try:
                os.remove(path)
            except Exception:
                pass
            if self.parts and self.parts[-1] == path:
                self.parts.pop()
            raise RecordingError(
                "녹음을 시작하지 못했습니다.\n입력 장치 이름을 확인해 주세요.\n\n%s" % msg)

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
        for stream in (proc.stdin,):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass

    # --- 공개 -------------------------------------------------------
    def start(self):
        if self.proc:
            return
        self.started_at = datetime.now()
        self.paused = False
        self._start_segment()

    def pause(self):
        if not self.proc:
            return
        self._stop_segment()
        self.paused = True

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
    """파일 길이(초). ffprobe 가 없으면 ffmpeg 로 대신 읽는다."""
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe.exe" if os.name == "nt" else "ffprobe")
    if not os.path.isfile(ffprobe):
        ffprobe = shutil.which("ffprobe") or ffprobe
    try:
        p = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, timeout=timeout, creationflags=_run_flags())
        return float((p.stdout or b"0").decode().strip() or 0)
    except Exception:
        return 0.0


def input_test(ffmpeg, device, seconds=5, timeout=60):
    """입력 레벨 확인 — 5초 동안 녹음해 평균/최대 음량을 돌려준다."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "info",
           "-f", "dshow", "-i", "audio=%s" % device,
           "-t", str(seconds), "-af", "volumedetect", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_run_flags())
    except Exception as e:
        raise RecordingError("입력 테스트 실패: %s" % e)
    text = (p.stderr or b"").decode("utf-8", "replace")
    mean = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", text)
    peak = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", text)
    if not mean and not peak:
        tail = text.strip().splitlines()[-4:]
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


def upload_audio(api_url, pin, date_str, file_path, sermon_title="", timeout=900, log=None):
    """Apps Script doPost 로 mp3 를 올린다. 성공하면 응답 dict 를 돌려준다."""
    size = os.path.getsize(file_path)
    if size <= 0:
        raise UploadError("파일이 비어 있습니다: %s" % file_path)
    with open(file_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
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
    req = urllib.request.Request(api_url, data=body, method="POST", headers={
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "kyspc-sermon-recorder/1.0",
    })
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        try:
            resp = opener.open(req, timeout=timeout)
            status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                location = e.headers.get("Location")
                if not location:
                    raise UploadError("서버가 결과 주소를 주지 않았습니다 (HTTP %s)" % e.code)
                get_req = urllib.request.Request(location, headers={
                    "User-Agent": "kyspc-sermon-recorder/1.0"})
                resp2 = urllib.request.build_opener().open(get_req, timeout=timeout)
                status, raw = resp2.status, resp2.read()
            else:
                detail = (e.read() or b"")[:400].decode("utf-8", "replace")
                raise UploadError("서버 오류 HTTP %s\n%s" % (e.code, detail))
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
    req = urllib.request.Request(api_url, data=body, method="POST", headers={
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "kyspc-sermon-recorder/1.0",
    })
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        try:
            resp = opener.open(req, timeout=timeout)
            raw = resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                location = e.headers.get("Location")
                resp2 = urllib.request.build_opener().open(
                    urllib.request.Request(location, headers={
                        "User-Agent": "kyspc-sermon-recorder/1.0"}), timeout=timeout)
                raw = resp2.read()
            else:
                raise UploadError("HTTP %s" % e.code)
    except urllib.error.URLError as e:
        raise UploadError("인터넷 연결을 확인해 주세요. (%s)" % e.reason)
    data = json.loads((raw or b"{}").decode("utf-8", "replace"))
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
    return os.path.isfile(startup_shortcut_path())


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


# ------------------------------------------------------------------- GUI

class RecorderApp(object):
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.ffmpeg = find_ffmpeg()
        self.recorder = None
        self.auto_mode = False
        self.uploading = False
        self.devices = []
        self.clock_job = None
        self._last_len = 0
        self._ui_queue = queue.Queue()

        ensure_dirs()
        self._build_ui()
        self._apply_config()
        try:
            if not os.path.isfile(CONFIG_PATH):
                save_config(self.cfg)
        except Exception:
            pass
        self.root.after(400, self._tick)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.log("%s 열림 — ffmpeg: %s" % (APP_NAME, self.ffmpeg))
        if not ffmpeg_available(self.ffmpeg):
            self.log("⚠ ffmpeg 를 확인하지 못했습니다. install.bat 을 실행해 주세요.")
        self.root.after(600, self.refresh_devices)

    # --- 화면 -------------------------------------------------------
    def _build_ui(self):
        root = self.root
        root.title(APP_NAME)
        root.geometry("620x800")
        root.minsize(600, 720)

        style = ttk.Style(root)
        try:
            style.theme_use("vista")
        except Exception:
            pass
        base_font = ("Malgun Gothic", 10)
        big_font = ("Malgun Gothic", 20, "bold")
        style.configure("TLabel", font=base_font)
        style.configure("TButton", font=base_font, padding=(8, 6))
        style.configure("Big.TButton", font=("Malgun Gothic", 12, "bold"), padding=(10, 10))
        style.configure("TLabelframe.Label", font=("Malgun Gothic", 10, "bold"))
        style.configure("TCheckbutton", font=base_font)

        outer = ttk.Frame(root, padding=12)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="KYSPC 설교 녹음기",
                  font=("Malgun Gothic", 16, "bold")).pack(anchor="w")
        ttk.Label(outer,
                  text="녹음이 끝나면 날샘 앱(KYSPC_설교음성)에 YYYY-MM-DD.mp3 로 자동 업로드합니다.",
                  foreground="#555").pack(anchor="w", pady=(0, 8))

        # 입력 장치
        dev_box = ttk.LabelFrame(outer, text="1. 입력 장치 (믹서)", padding=8)
        dev_box.pack(fill="x", pady=4)
        row = ttk.Frame(dev_box)
        row.pack(fill="x")
        self.device_var = tk.StringVar()
        self.device_combo = ttk.Combobox(row, textvariable=self.device_var,
                                         state="readonly", width=42)
        self.device_combo.pack(side="left", fill="x", expand=True)
        self.device_combo.bind("<<ComboboxSelected>>", self.on_device_selected)
        ttk.Button(row, text="새로고침", command=self.refresh_devices).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="입력 테스트", command=self.on_input_test).pack(side="left", padx=(6, 0))

        # 녹음 정보
        info_box = ttk.LabelFrame(outer, text="2. 녹음 정보", padding=8)
        info_box.pack(fill="x", pady=4)
        line = ttk.Frame(info_box)
        line.pack(fill="x")
        ttk.Label(line, text="날짜").pack(side="left")
        self.date_var = tk.StringVar(value=date.today().strftime("%Y-%m-%d"))
        ttk.Entry(line, textvariable=self.date_var, width=12).pack(side="left", padx=(6, 4))
        ttk.Button(line, text="오늘", width=6, command=self.on_today).pack(side="left")
        ttk.Label(line, text="   설교 제목(선택)").pack(side="left")
        self.title_var = tk.StringVar()
        ttk.Entry(line, textvariable=self.title_var, width=24).pack(side="left", padx=(6, 0), fill="x", expand=True)

        # 버튼
        btn_box = ttk.Frame(outer)
        btn_box.pack(fill="x", pady=8)
        self.start_btn = ttk.Button(btn_box, text="● 녹음 시작", style="Big.TButton",
                                    command=self.on_start)
        self.start_btn.pack(fill="x", pady=3)
        self.pause_btn = ttk.Button(btn_box, text="⏸ 일시정지", style="Big.TButton",
                                    command=self.on_pause, state="disabled")
        self.pause_btn.pack(fill="x", pady=3)
        self.stop_btn = ttk.Button(btn_box, text="■ 녹음 끝 & 날샘 앱 올리기", style="Big.TButton",
                                   command=self.on_stop, state="disabled")
        self.stop_btn.pack(fill="x", pady=3)
        self.pick_btn = ttk.Button(btn_box, text="📂 기존 파일 올리기", command=self.on_upload_file)
        self.pick_btn.pack(fill="x", pady=3)

        # 상태
        self.status_var = tk.StringVar(value="대기 중")
        self.status_label = tk.Label(outer, textvariable=self.status_var,
                                     font=big_font, fg="#1a6fb5", anchor="w")
        self.status_label.pack(fill="x", pady=(4, 8))

        # 예약
        sch_box = ttk.LabelFrame(outer, text="3. 자동 녹음 예약", padding=8)
        sch_box.pack(fill="x", pady=4)
        self.sched_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(sch_box, text="자동 녹음 사용", variable=self.sched_enabled,
                        command=self.on_save_schedule).pack(anchor="w")
        day_row = ttk.Frame(sch_box)
        day_row.pack(fill="x", pady=(6, 0))
        self.day_vars = []
        for i, name in enumerate(DAY_NAMES):
            v = tk.BooleanVar(value=(i <= 4))
            ttk.Checkbutton(day_row, text=name, variable=v, width=3,
                            command=self.on_save_schedule).pack(side="left")
            self.day_vars.append(v)
        time_row = ttk.Frame(sch_box)
        time_row.pack(fill="x", pady=(6, 0))
        ttk.Label(time_row, text="시작").pack(side="left")
        self.start_time_var = tk.StringVar(value="05:30")
        ttk.Entry(time_row, textvariable=self.start_time_var, width=7).pack(side="left", padx=(4, 10))
        ttk.Label(time_row, text="종료").pack(side="left")
        self.end_time_var = tk.StringVar(value="06:15")
        ttk.Entry(time_row, textvariable=self.end_time_var, width=7).pack(side="left", padx=(4, 10))
        ttk.Button(time_row, text="저장", command=self.on_save_schedule).pack(side="left")

        # 설정
        set_box = ttk.LabelFrame(outer, text="4. 설정", padding=8)
        set_box.pack(fill="x", pady=4)
        srow = ttk.Frame(set_box)
        srow.pack(fill="x")
        ttk.Label(srow, text="방송실 PIN").pack(side="left")
        self.pin_var = tk.StringVar(value=DEFAULT_PIN)
        ttk.Entry(srow, textvariable=self.pin_var, width=10, show="*").pack(side="left", padx=(6, 10))
        ttk.Button(srow, text="연결 확인", command=self.on_check_conn).pack(side="left")
        self.startup_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(set_box, text="Windows 시작 시 자동 실행 (예약 녹음을 위해 권장)",
                        variable=self.startup_var,
                        command=self.on_toggle_startup).pack(anchor="w", pady=(6, 0))

        # 로그
        log_box = ttk.LabelFrame(outer, text="기록", padding=6)
        log_box.pack(fill="both", expand=True, pady=(4, 0))
        self.log_text = tk.Text(log_box, height=8, wrap="word", state="disabled",
                                font=("Consolas", 9))
        scroll = ttk.Scrollbar(log_box, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _apply_config(self):
        cfg = self.cfg
        sch = cfg.get("schedule") or {}
        self.sched_enabled.set(bool(sch.get("enabled", True)))
        days = [int(d) for d in (sch.get("days") or [])]
        for i, v in enumerate(self.day_vars):
            v.set(i in days)
        self.start_time_var.set(sch.get("start", "05:30"))
        self.end_time_var.set(sch.get("end", "06:15"))
        self.pin_var.set(str(cfg.get("pin") or DEFAULT_PIN))
        self.title_var.set("")
        try:
            self.startup_var.set(windows_startup_enabled())
        except Exception:
            self.startup_var.set(False)

    # --- 로그 -------------------------------------------------------
    def log(self, message):
        line = "[%s] %s" % (datetime.now().strftime("%H:%M:%S"), message)
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line + "\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass
        try:
            ensure_dirs()
            with open(os.path.join(LOG_DIR, datetime.now().strftime("%Y-%m-%d") + ".log"),
                      "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        print(line)

    def log_safe(self, message):
        """다른 스레드에서 부른다 — UI 작업 큐를 거친다."""
        self.post(lambda: self.log(message))

    def post(self, fn):
        """다른 스레드 → 화면 스레드로 작업을 넘긴다(_tick 이 처리)."""
        try:
            self._ui_queue.put(fn)
        except Exception:
            pass

    def _drain_ui_queue(self):
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                return
            except Exception:
                return
            try:
                fn()
            except Exception:
                pass

    # --- 장치 -------------------------------------------------------
    def refresh_devices(self):
        def work():
            try:
                devices = list_audio_devices(self.ffmpeg)
            except Exception as e:
                msg = str(e)
                self.post(lambda: self.log("장치 목록을 읽지 못했습니다: %s" % msg))
                return
            self.post(lambda: self._set_devices(devices))
        self.log("입력 장치 목록을 읽는 중…")
        threading.Thread(target=work, daemon=True).start()

    def _set_devices(self, devices):
        self.devices = devices
        labels = [d["name"] for d in devices]
        self.device_combo["values"] = labels
        if not labels:
            self.log("오디오 입력 장치를 찾지 못했습니다. 믹서/USB 오디오 연결을 확인하세요.")
            return
        want = (self.cfg.get("device") or "").strip()
        picked = ""
        if want:
            for name in labels:
                if name == want:
                    picked = name
                    break
        if not picked:
            # '마이크'가 아닌 장치(믹서/라인 입력)를 먼저 고른다
            for name in labels:
                low = name.lower()
                if any(k in low for k in ("line", "mix", "usb", "interface", "스테레오", "stereo", "aux")):
                    picked = name
                    break
        if not picked:
            picked = labels[0]
        self.device_var.set(picked)
        self.on_device_selected()
        self.log("입력 장치 %d개: %s" % (len(labels), ", ".join(labels)))

    def on_device_selected(self, event=None):
        name = self.device_var.get().strip()
        if not name:
            return
        self.cfg["device"] = name
        for d in self.devices:
            if d["name"] == name:
                self.cfg["alt_device"] = d.get("alt", "")
        try:
            save_config(self.cfg)
        except Exception as e:
            self.log("설정 저장 실패: %s" % e)

    def on_input_test(self):
        device = self.device_var.get().strip()
        if not device:
            messagebox.showwarning(APP_NAME, "먼저 입력 장치를 골라 주세요.")
            return
        self.log("입력 테스트: 5초 동안 소리를 재는 중…")

        def work():
            try:
                r = input_test(self.ffmpeg, device, seconds=5)
                msg = "입력 테스트 — 평균 %s dB / 최대 %s dB" % (r["mean"], r["max"])
                if r["max"] is not None and r["max"] < -45:
                    msg += "  ⚠ 소리가 거의 없습니다. 믹서 출력·케이블을 확인하세요."
                self.post(lambda: self.log(msg))
            except Exception as e:
                text = str(e)
                self.post(lambda: self.log("입력 테스트 실패: %s" % text))
        threading.Thread(target=work, daemon=True).start()

    # --- 녹음 -------------------------------------------------------
    def on_today(self):
        self.date_var.set(date.today().strftime("%Y-%m-%d"))

    def _valid_date(self):
        text = self.date_var.get().strip()
        try:
            datetime.strptime(text, "%Y-%m-%d")
            return text
        except Exception:
            messagebox.showerror(APP_NAME,
                                 "날짜를 YYYY-MM-DD 형식으로 적어 주세요.\n예: %s"
                                 % date.today().strftime("%Y-%m-%d"))
            return None

    def _start_recording(self, auto=False):
        if self.recorder and self.recorder.is_running():
            return
        device = self.device_var.get().strip()
        if not device:
            self.log("입력 장치가 없습니다. '새로고침'을 눌러 장치를 골라 주세요.")
            if not auto:
                messagebox.showwarning(APP_NAME, "입력 장치를 먼저 골라 주세요.")
            return
        date_str = self._valid_date() if not auto else datetime.now().strftime("%Y-%m-%d")
        if not date_str:
            return
        self.date_var.set(date_str)
        self.recorder = Recorder(self.ffmpeg, device, date_str)
        try:
            self.recorder.start()
        except Exception as e:
            self.recorder = None
            self.log("녹음 시작 실패: %s" % e)
            messagebox.showerror(APP_NAME, str(e))
            return
        self.auto_mode = bool(auto)
        prevent_sleep()
        self.start_btn.configure(state="disabled")
        self.pause_btn.configure(state="normal", text="⏸ 일시정지")
        self.stop_btn.configure(state="normal")
        self.pick_btn.configure(state="disabled")
        self.log(("자동 " if auto else "") + "녹음 시작 — 장치: %s, 날짜: %s"
                 % (device, date_str))

    def on_start(self):
        self._start_recording(auto=False)

    def on_pause(self):
        if not self.recorder:
            return
        if self.recorder.is_running():
            self.recorder.pause()
            self.pause_btn.configure(text="▶ 재개")
            self.log("일시정지 (%s초 녹음됨)" % int(self.recorder.elapsed()))
        else:
            try:
                self.recorder.resume()
            except Exception as e:
                self.log("재개 실패: %s" % e)
                messagebox.showerror(APP_NAME, str(e))
                return
            self.pause_btn.configure(text="⏸ 일시정지")
            self.log("재개")

    def on_stop(self):
        self._stop_and_upload()

    def _stop_and_upload(self):
        if not self.recorder:
            return
        was_auto = self.auto_mode
        self.auto_mode = False
        rec = self.recorder
        elapsed = rec.elapsed()
        date_str = rec.date_str
        try:
            out = os.path.join(REC_DIR, "%s.mp3" % date_str)
            rec.stop(out)
        except Exception as e:
            self.recorder = None
            allow_sleep()
            self._reset_buttons()
            self.log("녹음 마무리 실패: %s" % e)
            messagebox.showerror(APP_NAME, str(e))
            return
        self.recorder = None
        allow_sleep()
        self._reset_buttons()
        size_mb = os.path.getsize(out) / 1048576.0
        self.log("%s녹음 끝 — %d분 %02d초, %.1fMB → %s"
                 % ("[자동 예약] " if was_auto else "", elapsed // 60, elapsed % 60, size_mb, out))
        self._upload(out, date_str)

    def _reset_buttons(self):
        self.start_btn.configure(state="normal")
        self.pause_btn.configure(state="disabled", text="⏸ 일시정지")
        self.stop_btn.configure(state="disabled")
        self.pick_btn.configure(state="normal")
        self.status_var.set("대기 중")
        self.status_label.configure(fg="#1a6fb5")

    # --- 업로드 -----------------------------------------------------
    def _upload(self, path, date_str, sermon_title=None):
        if self.uploading:
            self.log("이미 업로드 중입니다.")
            return
        title = self.title_var.get().strip() if sermon_title is None else sermon_title
        pin = self.pin_var.get().strip() or DEFAULT_PIN
        api_url = (self.cfg.get("api_url") or API_URL).strip()
        self._save_settings_quietly()
        self.uploading = True
        self.start_btn.configure(state="disabled")
        self.pick_btn.configure(state="disabled")
        self.status_var.set("업로드 중… (파일이 크면 30초 정도 걸립니다)")
        self.status_label.configure(fg="#c47f00")

        def worker():
            try:
                if os.path.getsize(path) > MAX_UPLOAD_MB * 1024 * 1024:
                    path2 = ensure_mp3(self.ffmpeg, path, date_str, log=self.log_safe)
                else:
                    path2 = path
                data = upload_audio(api_url, pin, date_str, path2,
                                    sermon_title=title, log=self.log_safe)
                self.post(lambda: self._upload_done(data, date_str))
            except Exception as e:
                text = str(e)
                self.post(lambda: self._upload_failed(text, path, date_str))
        threading.Thread(target=worker, daemon=True).start()

    def _upload_done(self, data, date_str):
        self.uploading = False
        self.pick_btn.configure(state="normal")
        self.start_btn.configure(state="normal")
        self.status_var.set("업로드 완료 ✓  %s" % date_str)
        self.status_label.configure(fg="#1a8f3c")
        self.log("업로드 완료 — %s (%.1fMB), 교체 %s개, 시트반영 %s"
                 % (data.get("fileName"), (data.get("sizeBytes") or 0) / 1048576.0,
                    data.get("replaced"), "예" if data.get("qtRowUpdated") else "해당 날짜 행 없음"))
        self.log("파일 주소: %s" % data.get("url"))

    def _upload_failed(self, message, path, date_str):
        self.uploading = False
        self.pick_btn.configure(state="normal")
        self.start_btn.configure(state="normal")
        self.status_var.set("업로드 실패 — 파일은 PC에 있습니다")
        self.status_label.configure(fg="#b3261e")
        self.log("업로드 실패: %s" % message)
        self.log("파일 위치: %s" % path)
        if messagebox.askyesno(APP_NAME,
                               "업로드하지 못했습니다.\n\n%s\n\n파일은 PC(%s)에 저장되어 있습니다.\n지금 다시 시도할까요?"
                               % (message, os.path.basename(path))):
            self._upload(path, date_str)

    def on_upload_file(self):
        path = filedialog.askopenfilename(
            title="올릴 오디오 파일 선택",
            initialdir=REC_DIR if os.path.isdir(REC_DIR) else APP_DIR,
            filetypes=[("오디오 파일", "*.mp3 *.m4a *.wav *.aac *.ogg"), ("모든 파일", "*.*")])
        if not path:
            return
        base = os.path.basename(path)
        m = re.search(r"(\d{4})[-_.]?(\d{2})[-_.]?(\d{2})", base)
        date_str = None
        if m:
            date_str = "%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except Exception:
                date_str = None
        if not date_str:
            date_str = self._valid_date()
            if not date_str:
                return
        self.date_var.set(date_str)
        self.log("기존 파일 올리기: %s → %s" % (base, date_str))
        try:
            dst = ensure_mp3(self.ffmpeg, path, date_str, log=self.log)
            self.log("저장: %s (%.1fMB)" % (dst, os.path.getsize(dst) / 1048576.0))
        except Exception as e:
            messagebox.showerror(APP_NAME, str(e))
            return
        self._upload(dst, date_str)

    def on_check_conn(self):
        url = (self.cfg.get("api_url") or API_URL).strip()
        self.log("서버 연결 확인 중…")

        def work():
            try:
                data = check_connection(url)
                msg = "서버 정상 (서버 시각 %s)" % data.get("serverTime", "?")
                self.post(lambda: self.log(msg))
            except Exception as e:
                text = str(e)
                self.post(lambda: self.log("서버 연결 실패: %s" % text))
        threading.Thread(target=work, daemon=True).start()

    # --- 예약 -------------------------------------------------------
    def on_save_schedule(self):
        start = normalize_hhmm(self.start_time_var.get(), "05:30")
        end = normalize_hhmm(self.end_time_var.get(), "06:15")
        self.start_time_var.set(start)
        self.end_time_var.set(end)
        days = [i for i, v in enumerate(self.day_vars) if v.get()]
        self.cfg["schedule"] = {
            "enabled": bool(self.sched_enabled.get()),
            "days": days,
            "start": start,
            "end": end,
        }
        self._save_settings_quietly()
        label = ", ".join(DAY_NAMES[d] for d in days) or "없음"
        self.log("예약 저장 — %s %s~%s (%s)"
                 % ("사용" if self.sched_enabled.get() else "사용 안 함", start, end, label))

    def on_toggle_startup(self):
        try:
            on = set_windows_startup(bool(self.startup_var.get()))
            self.log("Windows 시작 시 자동 실행: %s" % ("켜짐" if on else "꺼짐"))
        except Exception as e:
            self.startup_var.set(windows_startup_enabled())
            self.log("자동 실행 설정 실패: %s" % e)

    def _save_settings_quietly(self):
        self.cfg["pin"] = self.pin_var.get().strip() or DEFAULT_PIN
        try:
            save_config(self.cfg)
        except Exception as e:
            self.log("설정 저장 실패: %s" % e)

    # --- 1초 타이머 -------------------------------------------------
    def _tick(self):
        try:
            self._drain_ui_queue()
        except Exception:
            pass
        try:
            self._update_status()
            self._check_schedule()
        except Exception:
            self.log("타이머 오류: %s" % traceback.format_exc(limit=1))
        self.root.after(1000, self._tick)

    def _update_status(self):
        rec = self.recorder
        if not rec:
            return
        if self.uploading:
            return
        sec = int(rec.elapsed())
        size = 0
        for p in rec.parts:
            try:
                size += os.path.getsize(p)
            except Exception:
                pass
        state = "일시정지" if not rec.is_running() else "녹음 중"
        self.status_var.set("%s %02d:%02d:%02d · %.1fMB%s"
                            % ("●" if rec.is_running() else "⏸", sec // 3600,
                               (sec % 3600) // 60, sec % 60, size / 1048576.0,
                               "  (자동 예약)" if self.auto_mode else ""))
        self.status_label.configure(fg="#c62828" if rec.is_running() else "#8a6d00")

    def _check_schedule(self):
        sch = self.cfg.get("schedule") or {}
        now = datetime.now()
        if self.recorder and self.auto_mode:
            if not in_schedule_window(sch, now):
                self.log("예약 종료 시각 — 자동 녹음을 마치고 업로드합니다.")
                self._stop_and_upload()
                self.auto_mode = False
            return
        if self.recorder or self.uploading:
            return
        if should_auto_start(sch, now, self.cfg.get("last_auto_date")):
            self.cfg["last_auto_date"] = now.strftime("%Y-%m-%d")
            self._save_settings_quietly()
            if not self.device_var.get().strip():
                self.log("예약 시각이지만 입력 장치가 없어 녹음하지 못했습니다.")
                return
            self.log("예약 시각 — 자동 녹음을 시작합니다.")
            self._start_recording(auto=True)

    # --- 종료 -------------------------------------------------------
    def on_close(self):
        if self.recorder:
            if not messagebox.askyesno(APP_NAME,
                                       "아직 녹음 중입니다.\n끄면 녹음이 끝나고 저장만 됩니다(업로드는 안 됨).\n끌까요?"):
                return
            try:
                out = os.path.join(REC_DIR, "%s.mp3" % self.recorder.date_str)
                self.recorder.stop(out)
                self.log("종료하며 저장: %s" % out)
            except Exception as e:
                self.log("종료 중 저장 실패: %s" % e)
            self.recorder = None
        allow_sleep()
        try:
            self.root.destroy()
        except Exception:
            pass


def main():
    if not GUI_AVAILABLE:
        sys.stderr.write("tkinter 를 불러오지 못했습니다: %s\n" % GUI_IMPORT_ERROR)
        return 1
    ensure_dirs()
    root = tk.Tk()
    app = RecorderApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
