# -*- coding: utf-8 -*-
"""
KanMedia local server for KanBan.
- Binds only to 127.0.0.1.
- Accepts requests only from KanBan/localhost plus a shared local header.
- Uses the Python environment installed by KanTool.bat.
- Media files stay on the local machine.
"""
from __future__ import annotations

import json
import base64
import importlib.util
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

HOST = "127.0.0.1"
PORT = 47632
TOKEN = "linh-kanban-v1"
ROOT = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "KanBanTools"
RUNTIME = ROOT / "runtime"
JOBS = ROOT / "jobs"
UPLOADS = ROOT / "uploads"
BIN = ROOT / "media" / "bin"
NODE_DIR = ROOT / "media" / "node"
NODE = NODE_DIR / "node.exe"
FFMPEG = BIN / "ffmpeg.exe"
FFPROBE = BIN / "ffprobe.exe"
WORKER = RUNTIME / "kanmedia-worker.py"
INSTALLER = ROOT / "KanTool.bat"
KANSCAN_DIR = ROOT / "kanscan"
KANSCAN_APP = KANSCAN_DIR / "app" / "KanScan.py"
KANSCAN_PYTHONW = KANSCAN_DIR / ".venv" / "Scripts" / "pythonw.exe"
KANSCAN_MARKER = KANSCAN_DIR / "installed.json"
KANSCAN_LAUNCH_LOCK = threading.Lock()
KANSCAN_LAST_LAUNCH = 0.0
def windows_desktop() -> Path:
    fallback = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    if os.name != "nt":
        return fallback
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            raw, _ = winreg.QueryValueEx(key, "Desktop")
        expanded = os.path.expandvars(str(raw))
        if expanded:
            return Path(expanded)
    except Exception:
        pass
    return fallback

DEFAULT_DOWNLOADS = windows_desktop() / "KanDownload"
CONFIG = ROOT / "config.json"
LOGS = ROOT / "logs"
LOG = LOGS / "kanmedia-server.log"
ALARM_FILE = ROOT / "alarm-state.json"
ALARM_LOCK = threading.RLock()
ALARM_WAKE = threading.Event()
ALARM_STOP = threading.Event()
ALARM_RINGING = threading.Event()
ALARM_STATE = {
    "ok": True, "scheduled": False, "active": False, "deadlineMs": 0,
    "durationSec": 0, "label": "Hẹn giờ KanBan", "repeat": True,
    "sound": True, "notify": True, "createdAt": 0, "firedAt": 0,
}

for p in (ROOT, RUNTIME, JOBS, UPLOADS, BIN, DEFAULT_DOWNLOADS, LOGS):
    p.mkdir(parents=True, exist_ok=True)

ALLOWED_ORIGINS = {
    "https://lamhoailinh.github.io",
    "http://localhost",
    "http://127.0.0.1",
}
LOCAL_ORIGIN_RE = re.compile(r"^http://(?:localhost|127\.0\.0\.1)(?::\d+)?$", re.I)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000 if os.name == "nt" else 0)
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010 if os.name == "nt" else 0)
YTDLP_LAST_SELF_UPDATE = 0.0

def log(message: str) -> None:
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except Exception:
        pass

def allowed_origin(origin: str | None) -> bool:
    if not origin:
        return True
    return origin in ALLOWED_ORIGINS or bool(LOCAL_ORIGIN_RE.match(origin))

def is_file_lock(exc: OSError) -> bool:
    # Windows sharing/lock violations, including access denied during replace.
    return getattr(exc, "winerror", None) in (5, 32, 33)

def atomic_write_json(path: Path, obj: object, attempts: int = 10) -> None:
    # Each writer owns its temp file; concurrent worker/server writes cannot
    # replace or truncate one another's temp files.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        for attempt in range(attempts):
            try:
                tmp.replace(path)
                return
            except OSError as exc:
                if not is_file_lock(exc) or attempt + 1 >= attempts:
                    raise
                time.sleep(min(0.05 * (2 ** attempt), 0.4))
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

def json_dump(path: Path, obj: object) -> None:
    atomic_write_json(path, obj)

def json_load(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def safe_name(name: str) -> str:
    name = (name or "media.bin").strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")
    if not name:
        name = "media.bin"
    if len(name) > 180:
        stem, ext = os.path.splitext(name)
        name = stem[:150] + ext[:20]
    return name

def get_downloads() -> Path:
    folder = DEFAULT_DOWNLOADS
    try:
        if CONFIG.exists():
            data = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
            raw = str(data.get("downloadDir") or "").strip()
            if raw:
                folder = Path(raw)
    except Exception as exc:
        log("CONFIG READ " + repr(exc))
    folder.mkdir(parents=True, exist_ok=True)
    return folder

def set_downloads(folder: str) -> Path:
    target = Path(str(folder or "").strip())
    if not str(target):
        raise ValueError("Chưa chọn thư mục.")
    target.mkdir(parents=True, exist_ok=True)
    data = {"downloadDir": str(target)}
    CONFIG.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return target

def choose_downloads() -> Path | None:
    current = str(get_downloads()).replace("'", "''")
    ps = shutil.which("powershell.exe") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    script = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
        "$d.Description='Chọn thư mục lưu cho KanMedia';"
        "$d.ShowNewFolderButton=$true;"
        f"$d.SelectedPath='{current}';"
        "if($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK){"
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        "Write-Output $d.SelectedPath}"
    )
    cp = subprocess.run(
        [ps, "-NoProfile", "-STA", "-Command", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    picked = cp.stdout.strip()
    if cp.returncode != 0:
        raise RuntimeError(cp.stderr.strip() or "Không mở được hộp chọn thư mục.")
    if not picked:
        return None
    return set_downloads(picked)

def node_path() -> str:
    if NODE.exists():
        return str(NODE)
    return shutil.which("node.exe") or shutil.which("node") or ""

def tool_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    n = node_path()
    if n:
        env["PATH"] = str(Path(n).parent) + os.pathsep + env.get("PATH", "")
    return env

def run_text(args: list[str], timeout: int = 15) -> tuple[int, str, str]:
    cp = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=tool_env(),
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return cp.returncode, cp.stdout.strip(), cp.stderr.strip()

def cleanup_stale_files() -> None:
    now = time.time()
    # Uploads còn dang dở được giữ 24 giờ để có thể chẩn đoán lỗi.
    for path in UPLOADS.glob("*"):
        try:
            if path.is_file() and now - path.stat().st_mtime > 24 * 3600:
                path.unlink(missing_ok=True)
        except Exception:
            pass
    # Log/job cũ chỉ giữ 7 ngày.
    for path in JOBS.glob("*"):
        try:
            if path.is_file() and now - path.stat().st_mtime > 7 * 24 * 3600:
                path.unlink(missing_ok=True)
        except Exception:
            pass

def read_upload_meta(upload_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", str(upload_id or "")):
        raise ValueError("Mã file tạm không hợp lệ.")
    meta_path = UPLOADS / f"{upload_id}.json"
    if not meta_path.exists():
        raise FileNotFoundError("File tạm không còn tồn tại.")
    meta = json_load(meta_path)
    src = Path(str(meta.get("path") or ""))
    if not src.exists():
        raise FileNotFoundError("Không tìm thấy file media tạm.")
    return meta

def waveform_preview(payload: dict) -> dict:
    upload_id = str(payload.get("uploadId") or "")
    meta = read_upload_meta(upload_id)
    src = Path(str(meta["path"]))
    code, out, err = run_text([
        str(FFPROBE), "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(src)
    ], 30)
    if code != 0:
        raise RuntimeError(err or "Không đọc được thời lượng media.")
    try:
        dur = max(0.0, float((out.strip().splitlines() or ["0"])[-1]))
    except Exception:
        dur = 0.0
    if dur <= 0:
        raise RuntimeError("Không xác định được thời lượng media.")

    png = UPLOADS / f"{upload_id}.wave.png"
    args = [
        str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-filter_complex", "aformat=channel_layouts=mono,showwavespic=s=1600x180:colors=0x78b89c",
        "-frames:v", "1", str(png)
    ]
    cp = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
        env=tool_env(),
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if cp.returncode != 0 or not png.exists() or png.stat().st_size < 100:
        raise RuntimeError(cp.stderr.strip() or "Không tạo được waveform. File có thể không có luồng âm thanh.")
    raw = base64.b64encode(png.read_bytes()).decode("ascii")
    return {
        "ok": True,
        "uploadId": upload_id,
        "duration": dur,
        "width": 1600,
        "height": 180,
        "image": "data:image/png;base64," + raw,
        "name": str(meta.get("name") or src.name),
    }

def process_alive(pid: int) -> bool:
    pid = int(pid or 0)
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False

def mark_orphan_job(path: Path, data: dict, reason: str) -> dict:
    out = dict(data or {})
    out.update({
        "ok": False,
        "state": "error",
        "message": "Tác vụ cũ đã dừng.",
        "error": reason,
        "childPid": 0,
        "updatedAt": time.time(),
    })
    json_dump(path, out)
    return out

def reconcile_jobs() -> None:
    now = time.time()
    for path in JOBS.glob("*.status.json"):
        try:
            data = json_load(path)
            state = str(data.get("state", ""))
            if state not in {"queued", "running"}:
                continue
            pid = int(data.get("workerPid") or 0)
            age = max(0.0, now - path.stat().st_mtime)
            if pid > 0:
                if not process_alive(pid):
                    mark_orphan_job(path, data, "Bộ xử lý của tác vụ này không còn chạy. KanMedia đã tự dọn trạng thái treo.")
            elif age > 20:
                mark_orphan_job(path, data, "Tác vụ không khởi động được worker trong thời gian cho phép.")
        except Exception:
            pass

def active_job() -> dict | None:
    reconcile_jobs()
    candidates = []
    for p in JOBS.glob("*.status.json"):
        try:
            data = json_load(p)
            if str(data.get("state", "")) in {"queued", "running"}:
                candidates.append((p.stat().st_mtime, p, data))
        except Exception:
            pass
    if not candidates:
        return None
    _, p, data = max(candidates, key=lambda x: x[0])
    job_id = p.name.replace(".status.json", "")
    req = {}
    try:
        req = json_load(JOBS / f"{job_id}.request.json")
    except Exception:
        pass
    out = dict(data)
    out["jobId"] = job_id
    out["mode"] = out.get("mode") or req.get("mode") or ""
    return out

def _probe_http(url: str, headers: dict | None = None, timeout: float = 1.2) -> bool:
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= int(getattr(r, "status", 200)) < 300
    except Exception:
        return False

def remote_json(url: str, timeout: float = 5.0) -> dict:
    stamp = int(time.time() * 1000)
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(
        f"{url}{sep}ts={stamp}",
        headers={"User-Agent": "KanBanTools/1.0", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(1024 * 1024)
    return json.loads(raw.decode("utf-8-sig"))

def version_tuple(value: str) -> tuple:
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(x) for x in parts[:4]) if parts else (0,)

def version_status() -> dict:
    try:
        installed = json_load(ROOT / "installed.json") if (ROOT / "installed.json").exists() else {}
    except Exception:
        installed = {}
    latest = {}
    error = ""
    try:
        latest = remote_json(REMOTE_MANIFEST, 5.0)
    except Exception as exc:
        error = str(exc)
    current_v = str(installed.get("kanToolVersion") or installed.get("installerVersion") or "")
    latest_v = str(latest.get("kanToolVersion") or latest.get("installerVersion") or "")
    current_installer = str(installed.get("installerVersion") or "")
    latest_installer = str(latest.get("installerVersion") or "")
    tool_newer = bool(latest_v and (not current_v or version_tuple(current_v) < version_tuple(latest_v)))
    installer_newer = bool(latest_installer and (not current_installer or version_tuple(current_installer) < version_tuple(latest_installer)))
    update_available = tool_newer or installer_newer
    current_components = installed.get("components") or {}
    latest_components = latest.get("components") or {}
    component_versions = {}
    for key in sorted(set(current_components) | set(latest_components)):
        old = str((current_components.get(key) or {}).get("version") or "")
        new = str((latest_components.get(key) or {}).get("version") or "")
        component_versions[key] = {
            "currentVersion": old, "latestVersion": new,
            "updateAvailable": bool(new and (not old or version_tuple(old) < version_tuple(new)))
        }
    return {
        "ok": not bool(error),
        "components": component_versions,
        "currentVersion": current_v,
        "latestVersion": latest_v,
        "currentInstallerVersion": current_installer,
        "latestInstallerVersion": latest_installer,
        "updateAvailable": update_available,
        "error": error,
    }

def kanscan_web_ready() -> bool:
    """Check if a local KanScan web listener is already up (no remote access)."""
    for port in range(18765, 18769):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                return True
        except OSError:
            continue
    return False


def kanscan_status() -> dict:
    version = ""
    try:
        if KANSCAN_MARKER.exists():
            version = str(json_load(KANSCAN_MARKER).get("version") or "")
    except Exception:
        pass
    installed = bool(KANSCAN_PYTHONW.is_file() and KANSCAN_APP.is_file()
                     and KANSCAN_MARKER.is_file())
    return {
        "ok": True, "installed": installed, "version": version,
        "webReady": kanscan_web_ready() if installed else False,
        "message": ("KanScan PC đã cài." if installed else
                    "Chưa tìm thấy KanScan do KanTool quản lý. Nếu đang dùng bản EXE độc lập, hãy mở từ Windows. "
                    "có thể tự tải gói nguồn từ GitHub; nếu thất bại dùng ZIP gốc v1.4 trong Downloads, "
                    "sau đó mở KanTool-Setup.exe và chọn Cập nhật hoặc Sửa lỗi.")
    }


def launch_kanscan() -> dict:
    """Explicit user-triggered desktop launch. Never run at Windows startup."""
    global KANSCAN_LAST_LAUNCH
    if os.name != "nt":
        return {"ok": False, "message": "KanScan PC chỉ chạy trên Windows."}
    state = kanscan_status()
    if not state["installed"]:
        return {"ok": False, "message": state["message"]}
    if state["webReady"]:
        return {"ok": True, "alreadyRunning": True,
                "message": "KanScan đang phục vụ tại máy PC. Chọn Mở giao diện PC hoặc Alt+Tab để xem cửa sổ."}
    with KANSCAN_LAUNCH_LOCK:
        now = time.monotonic()
        if now - KANSCAN_LAST_LAUNCH < 8:
            return {"ok": True, "starting": True,
                    "message": "Đã gửi lệnh khởi động KanScan gần đây. Hãy kiểm tra cửa sổ Windows hoặc Alt+Tab."}
        try:
            proc = subprocess.Popen(
                [str(KANSCAN_PYTHONW), str(KANSCAN_APP)],
                cwd=str(KANSCAN_APP.parent),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            time.sleep(1.0)
            exit_code = proc.poll()
            if exit_code is not None:
                raise RuntimeError(f"KanScan tự đóng ngay sau khi mở (mã {exit_code}).")
            KANSCAN_LAST_LAUNCH = time.monotonic()
            log(f"KANSCAN LAUNCH PID={proc.pid}")
            return {"ok": True, "started": True, "pid": proc.pid,
                    "message": "Đã khởi chạy KanScan trên Windows. Nếu cửa sổ nằm phía sau, nhấn Alt+Tab; sau đó dùng Mở giao diện PC."}
        except Exception as exc:
            log("KANSCAN LAUNCH ERROR " + repr(exc))
            return {"ok": False,
                    "message": "Không khởi chạy được KanScan: " + str(exc)
                    + ". Mở KanTool-Setup.exe và chọn Sửa lỗi / Cài lại."}


def fetch_latest_kantool() -> Path:
    """Download the native Windows GUI installer, never a .bat or cmd shell."""
    source = ("https://github.com/LamHoaiLinh/Kanban-QLCV-Linh/"
              "releases/download/kantool-installer-latest/KanTool-Setup.exe")
    install_dir = ROOT / "installer"
    install_dir.mkdir(parents=True, exist_ok=True)
    # Unique target avoids replacing a running executable on Windows.
    target = install_dir / f"KanTool-Setup-{int(time.time() * 1000)}.exe"
    request = urllib.request.Request(
        source, headers={"User-Agent": "KanBanTools/2.9", "Cache-Control": "no-cache"})
    temp = target.with_suffix(".tmp")
    try:
        with urllib.request.urlopen(request, timeout=60.0) as response, temp.open("wb") as dest:
            total = 0
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 180_000_000:
                    raise RuntimeError("Bộ cài EXE quá lớn, không tải tiếp.")
                dest.write(chunk)
        if total < 3_000_000 or temp.open("rb").read(2) != b"MZ":
            raise RuntimeError("KanTool-Setup.exe tải về không hợp lệ.")
        temp.replace(target)
        # Best effort cleanup of older copies; never delete recently launched setup.
        for other in install_dir.glob("KanTool-Setup-*.exe"):
            if other != target and time.time() - other.stat().st_mtime > 14 * 86400:
                try:
                    other.unlink()
                except OSError:
                    pass
        return target
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def launch_latest_kantool(mode: str) -> Path:
    if os.name != "nt":
        raise RuntimeError("Cập nhật KanBan Tools hiện chỉ hỗ trợ Windows.")
    latest = fetch_latest_kantool()
    # Native WinExe app opens its own GUI and asks for the user's explicit click.
    subprocess.Popen([str(latest)], cwd=str(ROOT),
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return latest


def diagnostics() -> dict:
    checks = []
    def add(key: str, label: str, ok: bool, detail: str = ""):
        checks.append({"key": key, "label": label, "ok": bool(ok), "detail": detail})
    add("python", "Python KanBan Tools", bool(sys.executable and Path(sys.executable).exists()), sys.version.split()[0])
    try:
        code, out, _ = run_text([sys.executable, "-m", "yt_dlp", "--version"], 8)
        add("ytdlp", "Lõi tải yt-dlp", code == 0, out.strip())
    except Exception as exc:
        add("ytdlp", "Lõi tải yt-dlp", False, str(exc))
    n = node_path()
    try:
        code, out, _ = run_text([n, "--version"], 6) if n else (1, "", "")
        add("node", "Node.js", code == 0, out.strip())
    except Exception as exc:
        add("node", "Node.js", False, str(exc))
    add("ffmpeg", "FFmpeg", FFMPEG.exists() and FFPROBE.exists(), str(FFMPEG))
    add("capture", "Chụp màn hình", _probe_http("http://127.0.0.1:47631/ping"), "127.0.0.1:47631")
    add("media", "KanMedia", True, f"127.0.0.1:{PORT}")
    add("alarm", "KanAlarm Windows", os.name == "nt", "Âm thanh và thông báo hệ thống qua KanTool runtime")
    add("signing", "Ký số PDF", _probe_http("http://127.0.0.1:8765/health", {"X-KanBan-Agent": TOKEN}), "127.0.0.1:8765")
    try:
        folder = get_downloads()
        test = folder / ".kanmedia_write_test"
        test.write_text("ok", encoding="utf-8")
        test.unlink(missing_ok=True)
        add("folder", "Thư mục tải", True, str(folder))
    except Exception as exc:
        add("folder", "Thư mục tải", False, str(exc))
    startup = {}
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
                for name in ("KanbanCapture", "KanBanMedia", "KanBanSigning"):
                    try:
                        startup[name] = winreg.QueryValueEx(key, name)[0]
                    except Exception:
                        startup[name] = ""
        except Exception:
            pass
    add("startup", "Tự chạy cùng Windows", all(startup.get(x) for x in ("KanbanCapture","KanBanMedia","KanBanSigning")), " / ".join(k for k,v in startup.items() if v))
    try:
        installed = json_load(ROOT / "installed.json") if (ROOT / "installed.json").exists() else {}
    except Exception:
        installed = {}
    versions = version_status()
    version_ok = bool(versions.get("latestVersion")) and not bool(versions.get("updateAvailable"))
    version_detail = ""
    if versions.get("latestVersion"):
        version_detail = ("Máy " + (versions.get("currentVersion") or "chưa xác định") +
                          " / mới nhất " + versions.get("latestVersion"))
        if versions.get("latestInstallerVersion"):
            version_detail += (" · Installer " + (versions.get("currentInstallerVersion") or "chưa xác định") +
                               " / " + versions.get("latestInstallerVersion"))
    elif versions.get("error"):
        version_detail = "Chưa kiểm tra được GitHub: " + str(versions.get("error"))
    add("version", "Phiên bản KanBan Tools", version_ok, version_detail)
    return {
        "ok": True,
        "allOk": all(x["ok"] for x in checks),
        "checks": checks,
        "installed": installed,
        "versions": versions,
        "activeJob": active_job(),
    }

def _alarm_snapshot() -> dict:
    with ALARM_LOCK:
        return dict(ALARM_STATE)

def _save_alarm_state() -> None:
    try:
        json_dump(ALARM_FILE, _alarm_snapshot())
    except Exception as exc:
        log("ALARM SAVE " + repr(exc))

def _load_alarm_state() -> None:
    if not ALARM_FILE.exists():
        return
    try:
        data = json_load(ALARM_FILE)
        with ALARM_LOCK:
            ALARM_STATE.update({
                "ok": True,
                "scheduled": bool(data.get("scheduled")),
                "active": bool(data.get("active")),
                "deadlineMs": int(data.get("deadlineMs") or 0),
                "durationSec": int(data.get("durationSec") or 0),
                "label": str(data.get("label") or "Hẹn giờ KanBan")[:120],
                "repeat": bool(data.get("repeat", True)),
                "sound": bool(data.get("sound", True)),
                "notify": bool(data.get("notify", True)),
                "createdAt": float(data.get("createdAt") or 0),
                "firedAt": float(data.get("firedAt") or 0),
            })
    except Exception as exc:
        log("ALARM LOAD " + repr(exc))

def _notify_windows_alarm(title: str, message: str) -> None:
    if os.name != "nt":
        return
    try:
        ps = shutil.which("powershell.exe") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        title_ps = str(title).replace("'", "''")
        msg_ps = str(message).replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "Add-Type -AssemblyName System.Drawing;"
            "$n=New-Object System.Windows.Forms.NotifyIcon;"
            "$n.Icon=[System.Drawing.SystemIcons]::Information;"
            f"$n.BalloonTipTitle='{title_ps}';"
            f"$n.BalloonTipText='{msg_ps}';"
            "$n.Visible=$true;$n.ShowBalloonTip(10000);"
            "Start-Sleep -Seconds 11;$n.Dispose()"
        )
        subprocess.Popen(
            [ps, "-NoProfile", "-STA", "-Command", script],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception as exc:
        log("ALARM NOTIFY " + repr(exc))

def _alarm_sound_loop() -> None:
    if ALARM_RINGING.is_set():
        return
    ALARM_RINGING.set()
    try:
        import winsound
    except Exception:
        winsound = None
    try:
        while True:
            state = _alarm_snapshot()
            if not state.get("active") or ALARM_STOP.is_set():
                break
            if state.get("sound") and winsound is not None:
                try:
                    winsound.Beep(880, 220)
                    time.sleep(0.08)
                    winsound.Beep(1175, 300)
                    time.sleep(0.08)
                    winsound.Beep(988, 220)
                except Exception:
                    try:
                        winsound.MessageBeep()
                    except Exception:
                        pass
            if not state.get("repeat"):
                break
            if ALARM_STOP.wait(1.15):
                break
    finally:
        ALARM_RINGING.clear()

def _fire_alarm(reason: str = "deadline") -> dict:
    with ALARM_LOCK:
        if ALARM_STATE.get("active"):
            return dict(ALARM_STATE)
        ALARM_STATE["scheduled"] = False
        ALARM_STATE["active"] = True
        ALARM_STATE["firedAt"] = time.time()
        label = str(ALARM_STATE.get("label") or "Hẹn giờ KanBan")
        duration = int(ALARM_STATE.get("durationSec") or 0)
        notify = bool(ALARM_STATE.get("notify", True))
    _save_alarm_state()
    ALARM_STOP.clear()
    if notify:
        mins, secs = divmod(max(0, duration), 60)
        detail = f"Đã hết {mins} phút {secs} giây." if duration else "Đã hết giờ."
        threading.Thread(
            target=_notify_windows_alarm,
            args=(label, detail + " Mở KanBan để tắt chuông."),
            daemon=True,
        ).start()
    threading.Thread(target=_alarm_sound_loop, daemon=True).start()
    log(f"ALARM FIRE reason={reason} label={label!r}")
    return _alarm_snapshot()

def schedule_alarm(payload: dict) -> dict:
    deadline_ms = int(float(payload.get("deadlineMs") or 0))
    now_ms = int(time.time() * 1000)
    if deadline_ms <= now_ms:
        raise ValueError("Thời điểm báo thức phải ở tương lai.")
    if deadline_ms - now_ms > 7 * 24 * 3600 * 1000:
        raise ValueError("Báo thức vượt quá giới hạn 7 ngày.")
    label = str(payload.get("label") or "Hẹn giờ KanBan").strip()[:120] or "Hẹn giờ KanBan"
    with ALARM_LOCK:
        ALARM_STATE.update({
            "ok": True,
            "scheduled": True,
            "active": False,
            "deadlineMs": deadline_ms,
            "durationSec": max(0, int(payload.get("durationSec") or 0)),
            "label": label,
            "repeat": bool(payload.get("repeat", True)),
            "sound": bool(payload.get("sound", True)),
            "notify": bool(payload.get("notify", True)),
            "createdAt": time.time(),
            "firedAt": 0,
        })
    ALARM_STOP.set()
    ALARM_STOP.clear()
    _save_alarm_state()
    ALARM_WAKE.set()
    return _alarm_snapshot()

def stop_alarm() -> dict:
    ALARM_STOP.set()
    with ALARM_LOCK:
        ALARM_STATE["scheduled"] = False
        ALARM_STATE["active"] = False
        ALARM_STATE["deadlineMs"] = 0
        ALARM_STATE["firedAt"] = 0
    _save_alarm_state()
    ALARM_WAKE.set()
    return _alarm_snapshot()

def test_alarm(payload: dict | None = None) -> dict:
    payload = payload or {}
    with ALARM_LOCK:
        ALARM_STATE.update({
            "ok": True,
            "scheduled": False,
            "active": False,
            "deadlineMs": int(time.time() * 1000),
            "durationSec": int(payload.get("durationSec") or 3),
            "label": str(payload.get("label") or "Thử chuông KanBan")[:120],
            "repeat": bool(payload.get("repeat", False)),
            "sound": bool(payload.get("sound", True)),
            "notify": bool(payload.get("notify", True)),
            "createdAt": time.time(),
            "firedAt": 0,
        })
    return _fire_alarm("test")

def alarm_scheduler_loop() -> None:
    _load_alarm_state()
    while True:
        state = _alarm_snapshot()
        if state.get("active"):
            if state.get("repeat") and not ALARM_STOP.is_set() and not ALARM_RINGING.is_set():
                threading.Thread(target=_alarm_sound_loop, daemon=True).start()
                if state.get("notify"):
                    threading.Thread(
                        target=_notify_windows_alarm,
                        args=(str(state.get("label") or "Hẹn giờ KanBan"), "Báo thức đang hoạt động. Mở KanBan để tắt chuông."),
                        daemon=True,
                    ).start()
            ALARM_WAKE.wait(1.0)
            ALARM_WAKE.clear()
            continue
        if state.get("scheduled") and int(state.get("deadlineMs") or 0) > 0:
            diff = int(state.get("deadlineMs") or 0) / 1000.0 - time.time()
            if diff <= 0:
                # Catch-up after sleep/restart; ignore alarms older than 6 hours.
                if diff >= -6 * 3600:
                    _fire_alarm("catchup" if diff < -1 else "deadline")
                else:
                    stop_alarm()
                continue
            ALARM_WAKE.wait(min(max(diff, 0.05), 1.0))
            ALARM_WAKE.clear()
            continue
        ALARM_WAKE.wait(1.0)
        ALARM_WAKE.clear()

def health() -> dict:
    # Keep this endpoint lightweight. The previous implementation launched
    # yt-dlp, node and ffmpeg on every health request; on slower Windows PCs
    # that could take longer than the browser/installer timeout and falsely
    # report that KanMedia was broken.
    errors: list[str] = []
    yt_ok = importlib.util.find_spec("yt_dlp") is not None
    node_ok = NODE.exists()
    ff_ok = FFMPEG.exists() and FFPROBE.exists()
    worker_ok = WORKER.exists()
    if not yt_ok:
        errors.append("yt-dlp chưa sẵn sàng")
    if not node_ok:
        errors.append("Node.js chưa sẵn sàng")
    if not ff_ok:
        errors.append("FFmpeg/FFprobe chưa sẵn sàng")
    if not worker_ok:
        errors.append("Worker KanMedia chưa sẵn sàng")
    ready = bool(yt_ok and node_ok and ff_ok and worker_ok)
    return {
        "ok": True,
        "version": "KanMedia Agent 1.8.7",
        "mediaReady": ready,
        "ytDlp": "installed" if yt_ok else "",
        "ffmpeg": str(FFMPEG) if ff_ok else "",
        "node": str(NODE) if node_ok else "",
        "worker": worker_ok,
        "alarmReady": os.name == "nt",
        "alarm": _alarm_snapshot(),
        "downloads": str(get_downloads()),
        "port": PORT,
        "errors": errors,
    }

def job_path(job_id: str) -> Path:
    return JOBS / f"{job_id}.status.json"

def running_jobs() -> bool:
    reconcile_jobs()
    for path in JOBS.glob("*.status.json"):
        try:
            state = str(json_load(path).get("state", ""))
            if state in {"queued", "running"}:
                return True
        except Exception:
            pass
    return False

def start_job(mode: str, payload: dict) -> dict:
    if mode not in {"download", "convert", "edit"}:
        raise ValueError("Loại tác vụ không hợp lệ.")
    if not WORKER.exists():
        raise RuntimeError("Thiếu worker KanMedia. Hãy chạy lại KanTool.bat.")
    job_id = uuid.uuid4().hex
    payload = dict(payload or {})
    payload["downloadDir"] = str(get_downloads())
    req = {"jobId": job_id, "mode": mode, "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "payload": payload}
    json_dump(JOBS / f"{job_id}.request.json", req)
    json_dump(job_path(job_id), {
        "ok": True, "state": "queued", "percent": 0, "message": "Đang khởi động bộ xử lý…",
        "workerPid": 0, "childPid": 0, "mode": mode, "updatedAt": time.time(),
    })
    creation = CREATE_NO_WINDOW if os.name == "nt" else 0
    worker_log = JOBS / f"{job_id}.launcher.log"
    log_handle = worker_log.open("a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(WORKER), job_id],
        cwd=str(ROOT),
        env=tool_env(),
        creationflags=creation,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    # The worker owns running status after launch. Do not write the queued
    # snapshot back over a newer progress update.
    def watch():
        code = proc.wait()
        try:
            log_handle.close()
        except Exception:
            pass
        try:
            current = json_load(job_path(job_id))
        except Exception:
            current = {}
        if str(current.get("state", "")) not in {"done", "error", "cancelled"}:
            detail = ""
            for candidate in (JOBS / f"{job_id}.worker.log", worker_log):
                try:
                    lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
                    if lines:
                        detail = " | ".join(lines[-5:])
                        break
                except Exception:
                    pass
            json_dump(job_path(job_id), {
                "ok": False,
                "state": "error",
                "percent": float(current.get("percent") or 0),
                "message": "Worker KanMedia đã dừng.",
                "current": str(current.get("current") or ""),
                "index": int(current.get("index") or 0),
                "total": int(current.get("total") or 0),
                "output": "",
                "error": detail or (f"Worker kết thúc với mã {code}." if code != 0 else "Worker đã thoát nhưng chưa trả trạng thái hoàn tất."),
                "workerPid": proc.pid,
                "childPid": 0,
                "updatedAt": time.time(),
            })
    threading.Thread(target=watch, daemon=True).start()
    return {"ok": True, "jobId": job_id, "workerPid": proc.pid}

def cancel_job(job_id: str) -> bool:
    status_path = job_path(job_id)
    if not status_path.exists():
        return False
    (JOBS / f"{job_id}.cancel").touch()
    try:
        data = json_load(status_path)
    except Exception:
        data = {}
    for key in ("childPid", "workerPid"):
        try:
            pid = int(data.get(key) or 0)
            if pid > 0 and process_alive(pid):
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=CREATE_NO_WINDOW,
                        timeout=8,
                    )
                else:
                    os.kill(pid, 9)
        except Exception:
            pass
    data.update({
        "ok": True,
        "state": "cancelled",
        "percent": float(data.get("percent") or 0),
        "message": "Đã hủy tác vụ.",
        "childPid": 0,
        "updatedAt": time.time(),
    })
    json_dump(status_path, data)
    return True

def server_ytdlp_breakage(text: str) -> bool:
    low = str(text or "").lower()
    blocked = (
        "private video", "members-only", "members only", "sign in to confirm",
        "age-restricted", "age restricted", "not available in your country",
        "geo-restricted", "copyright", "video unavailable", "login required",
    )
    if any(x in low for x in blocked):
        return False
    signals = (
        "signature extraction failed", "nsig extraction failed",
        "unable to extract", "failed to extract", "extractorerror",
        "challenge solving failed", "player response",
        "http error 403", "forbidden",
    )
    return any(x in low for x in signals)

def server_update_ytdlp() -> bool:
    global YTDLP_LAST_SELF_UPDATE
    now = time.time()
    if now - YTDLP_LAST_SELF_UPDATE < 300:
        return False
    YTDLP_LAST_SELF_UPDATE = now
    try:
        code, out, err = run_text([
            sys.executable, "-m", "pip", "install",
            "--disable-pip-version-check", "-U", "--pre", "yt-dlp[default]"
        ], 240)
        log("yt-dlp auto-update from probe: " + (out or err or ""))
        return code == 0
    except Exception as exc:
        log("yt-dlp auto-update from probe failed: " + repr(exc))
        return False

def probe(payload: dict) -> dict:
    urls = []
    for u in payload.get("urls") or []:
        if isinstance(u, str) and re.match(r"^https?://", u, re.I):
            urls.append(u)
        if len(urls) >= 20:
            break
    if not urls:
        raise ValueError("Không có link hợp lệ.")
    all_playlist = bool(payload.get("allPlaylist"))
    items = []
    heights: set[int] = set()
    max_height = 0
    playlist_total = 0
    playlist_titles = []
    for url in urls:
        args = [sys.executable, "-m", "yt_dlp", "--skip-download", "--js-runtimes", "node"]
        if all_playlist:
            args += ["--yes-playlist", "--flat-playlist", "-J", url]
        else:
            args += ["--no-playlist", "-J", url]
        code, out, err = run_text(args, 90)
        combined = (out or "") + "\n" + (err or "")
        if code != 0 and re.search(r"(?:youtube\.com|youtu\.be)", url, re.I) and server_ytdlp_breakage(combined):
            if server_update_ytdlp():
                code, out, err = run_text(args, 90)
        if code != 0 or not out:
            raise RuntimeError(err or out or "Không đọc được thông tin nguồn.")
        try:
            info = json.loads(out.lstrip("\ufeff").strip())
        except json.JSONDecodeError as exc:
            detail = (err or out or "yt-dlp không trả dữ liệu").strip().splitlines()[-1:]
            raise RuntimeError("Không đọc được dữ liệu video từ yt-dlp. " + (detail[0][:600] if detail else "Phản hồi rỗng.")) from exc
        if not isinstance(info, dict):
            raise RuntimeError("yt-dlp trả về dữ liệu video không hợp lệ.")
        if all_playlist and (info.get("_type") == "playlist" or info.get("entries")):
            entries = [x for x in (info.get("entries") or []) if x]
            count = len(entries)
            title = info.get("title") or info.get("playlist_title") or "Playlist"
            playlist_total += count
            playlist_titles.append(title)
            items.append({"url": url, "title": title, "playlist": True, "playlistCount": count, "heights": []})
            continue
        hs = sorted({
            int(f.get("height")) for f in (info.get("formats") or [])
            if f.get("height") not in (None, "")
        })
        heights.update(hs)
        if hs:
            max_height = max(max_height, max(hs))
        items.append({
            "url": url,
            "title": info.get("title") or "",
            "duration": info.get("duration"),
            "heights": hs,
            "thumbnail": info.get("thumbnail") or "",
            "playlist": False,
            "playlistCount": 0,
        })
    return {
        "ok": True,
        "items": items,
        "heights": sorted(heights),
        "maxHeight": max_height,
        "playlistCount": playlist_total,
        "playlistTitles": playlist_titles,
    }

class KanMediaHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

class Handler(BaseHTTPRequestHandler):
    server_version = "KanMedia/1.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(f"{self.client_address[0]} {fmt % args}")

    def _origin(self) -> str:
        origin = self.headers.get("Origin", "")
        return origin if origin and allowed_origin(origin) else "https://lamhoailinh.github.io"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", self._origin())
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-KanBan-Agent, X-KanBan-File-Name, X-KanBan-File-Type, X-KanBan-File-Size",
        )
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Private-Network-Access-Name", "kanban-media-agent")
        self.send_header("Private-Network-Access-ID", "4b:4d:41:00:01")
        self.send_header("Cache-Control", "no-store")

    def _json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _error(self, msg, status=400):
        self._json({"ok": False, "error": str(msg)}, status)

    def _authorized(self) -> bool:
        origin = self.headers.get("Origin", "")
        if not allowed_origin(origin):
            self._error("Origin không được phép.", 403)
            return False
        if self.headers.get("X-KanBan-Agent", "") != TOKEN:
            self._error("Thiếu mã nhận diện KanBan.", 403)
            return False
        return True

    def _content_length(self) -> int:
        try:
            return int(self.headers.get("Content-Length", "0") or 0)
        except Exception:
            return 0

    def _read_json(self, max_bytes=8 * 1024 * 1024) -> dict:
        n = self._content_length()
        if n <= 0:
            return {}
        if n > max_bytes:
            raise ValueError("Dữ liệu gửi lên quá lớn.")
        raw = self.rfile.read(n)
        if len(raw) != n:
            raise ValueError("Dữ liệu gửi lên bị thiếu.")
        return json.loads(raw.decode("utf-8"))

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        if not allowed_origin(origin):
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._authorized():
            return
        path = urlparse(self.path).path
        try:
            if path == "/ping":
                self._json({"ok": True, "service": "KanMedia", "port": PORT})
                return
            if path == "/health":
                self._json(health())
                return
            if path == "/jobs/active":
                self._json({"ok": True, "job": active_job()})
                return
            if path == "/alarm/state":
                self._json(_alarm_snapshot())
                return
            if path == "/system/diagnostics":
                self._json(diagnostics())
                return
            if path == "/system/version":
                self._json(version_status())
                return
            if path == "/system/kanscan/status":
                self._json(kanscan_status())
                return
            m = re.fullmatch(r"/jobs/([a-f0-9]{32})", path)
            if m:
                p = job_path(m.group(1))
                if not p.exists():
                    self._error("Không tìm thấy tác vụ.", 404)
                    return
                self._json(json_load(p))
                return
            self._error("Endpoint không tồn tại.", 404)
        except Exception as exc:
            log("GET ERROR " + traceback.format_exc())
            self._error(exc, 500)

    def do_POST(self):
        if not self._authorized():
            return
        path = urlparse(self.path).path
        try:
            if path == "/media/upload":
                self._handle_upload()
                return
            if path == "/alarm/schedule":
                self._json(schedule_alarm(self._read_json()))
                return
            if path == "/alarm/stop":
                self._read_json()
                self._json(stop_alarm())
                return
            if path == "/alarm/test":
                self._json(test_alarm(self._read_json()))
                return
            if path == "/media/probe":
                self._json(probe(self._read_json()))
                return
            if path == "/media/waveform":
                self._json(waveform_preview(self._read_json()))
                return
            if path in {"/media/download", "/media/convert", "/media/edit"}:
                mode = path.rsplit("/", 1)[-1]
                self._json(start_job(mode, self._read_json()), 201)
                return
            m = re.fullmatch(r"/jobs/([a-f0-9]{32})/cancel", path)
            if m:
                self._read_json()
                if cancel_job(m.group(1)):
                    self._json({"ok": True})
                else:
                    self._error("Không tìm thấy tác vụ.", 404)
                return
            if path == "/system/open-folder":
                self._read_json()
                folder = get_downloads()
                if os.name == "nt":
                    os.startfile(str(folder))
                else:
                    subprocess.Popen(["xdg-open", str(folder)])
                self._json({"ok": True, "path": str(folder)})
                return
            if path == "/system/select-folder":
                self._read_json()
                folder = choose_downloads()
                if folder is None:
                    self._json({"ok": True, "cancelled": True, "path": str(get_downloads())})
                else:
                    self._json({"ok": True, "cancelled": False, "path": str(folder)})
                return
            if path == "/system/diagnostics":
                self._read_json()
                self._json(diagnostics())
                return
            if path == "/system/kanscan/launch":
                self._read_json()
                result = launch_kanscan()
                self._json(result, 200 if result["ok"] else 409)
                return
            if path == "/system/repair":
                self._read_json()
                if running_jobs():
                    self._error("Hãy chờ tác vụ Media hiện tại hoàn tất rồi sửa công cụ.", 409)
                    return
                latest = launch_latest_kantool("/repair")
                self._json({"ok": True, "bootstrap": str(latest), "source": "github-main"})
                return
            if path == "/system/update":
                self._read_json()
                if running_jobs():
                    self._error("Hãy chờ tác vụ Media hiện tại hoàn tất rồi cập nhật.", 409)
                    return
                latest = launch_latest_kantool("/update")
                self._json({"ok": True, "bootstrap": str(latest), "source": "github-main"})
                return
            if path == "/shutdown":
                self._read_json()
                self._json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self._error("Endpoint không tồn tại.", 404)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            if path != "/media/probe":
                raise
            log("MEDIA PROBE: client closed connection before response completed")
        except Exception as exc:
            log("POST ERROR " + traceback.format_exc())
            if path == "/media/probe" and isinstance(exc, subprocess.TimeoutExpired):
                self._error("Quá thời gian đọc thông tin video. Hãy thử lại từng link.", 504)
            else:
                self._error(exc, 500)

    def _handle_upload(self):
        n = self._content_length()
        if n <= 0:
            raise ValueError("Không đọc được dung lượng file.")
        if n > 8 * 1024 * 1024 * 1024:
            raise ValueError("File lớn hơn giới hạn 8 GB.")
        raw_name = self.headers.get("X-KanBan-File-Name", "media.bin")
        name = safe_name(unquote(raw_name))
        ext = Path(name).suffix
        upload_id = uuid.uuid4().hex
        path = UPLOADS / f"{upload_id}{ext}"
        remaining = n
        with path.open("wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise IOError("Kết nối bị ngắt khi gửi file.")
                f.write(chunk)
                remaining -= len(chunk)
        meta = {
            "uploadId": upload_id,
            "name": name,
            "path": str(path),
            "size": n,
            "type": self.headers.get("X-KanBan-File-Type", ""),
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        json_dump(UPLOADS / f"{upload_id}.json", meta)
        self._json(meta, 201)

def main():
    cleanup_stale_files()
    reconcile_jobs()
    threading.Thread(target=alarm_scheduler_loop, daemon=True, name="KanAlarmScheduler").start()
    log(f"START Python={sys.executable} port={PORT}")
    try:
        server = KanMediaHTTPServer((HOST, PORT), Handler)
    except Exception:
        log("BIND ERROR " + traceback.format_exc())
        raise
    log("READY")
    try:
        server.serve_forever(poll_interval=0.3)
    finally:
        server.server_close()
        log("STOP")

if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("FATAL " + traceback.format_exc())
        raise
