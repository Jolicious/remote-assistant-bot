"""Advanced feature pack for the remote-assistant bot.

Imported after bot_features; registers ~55 extra commands into the same
registry, so !help, confirmations, audit logging and dispatch stay unified.

Wiring in bot.py (after the bot_features lines, before client.run):

    import bot_advanced
    bot_advanced.init(client)

New optional deps (auto-installed by bootstrap from requirements.txt):
    sounddevice  - microphone recording (!listen)
    pytesseract  - OCR (!ocr, !clicktext), needs the Tesseract binary installed
    numpy        - already present via opencv-python
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import wave
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import discord

import bot_features as bf

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "bot_config.json"
MACROS_FILE = HERE / "macros.json"
TASKS_FILE = HERE / "tasks.json"
MAIN_FILE = HERE / "bot.py"

CLIENT: discord.Client | None = None
START_TIME = time.time()
VERSION = "2.0"

SHELL_CHANNELS: set[int] = set()
PAGES: dict[int, list[list[str]]] = {}
WATCHES: dict[str, asyncio.Task] = {}
TASKS: dict[int, asyncio.Task] = {}
TASK_DEFS: dict[int, dict] = {}
NEXT_TASK_ID = 1
KEEPawake_ON = False
HEARTBEAT_TASK: asyncio.Task | None = None

CONFIG: dict = {"host": socket.gethostname().split(".")[0], "fleet_channel": 0}
MACROS: dict[str, str] = {}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _save_json(path: Path, data) -> None:
    try:
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def _load_config() -> None:
    data = _load_json(CONFIG_FILE, {})
    if isinstance(data, dict):
        CONFIG.update({k: data[k] for k in ("host", "fleet_channel") if k in data})
    macros = _load_json(MACROS_FILE, {})
    if isinstance(macros, dict):
        MACROS.update({str(k): str(v) for k, v in macros.items()})


async def _send_output(message, text: str, code: bool = True) -> None:
    await bf._send_output(message, text, code=code)


def _page_text(message, text: str) -> str:
    pages = [text[i : i + 1700] for i in range(0, len(text), 1700)] or ["(empty)"]
    PAGES[message.channel.id] = pages
    return pages[0]


def _delete_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _human(num: float) -> str:
    return bf._human_size(num)


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _run_ps(script: str, timeout: int = 60) -> tuple[int, str]:
    return bf._run_ps(script, timeout=timeout)


def _run_shell(cmd: str, timeout: int = 60) -> tuple[int, str]:
    return bf._run_shell(cmd, timeout=timeout)


def _is_windows() -> bool:
    return os.name == "nt"


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    dest = dest.resolve()
    for member in zf.infolist():
        target = (dest / member.filename).resolve()
        if dest != target and dest not in target.parents:
            raise ValueError(f"unsafe path in archive: {member.filename}")
    zf.extractall(dest)


class _FakeMessage:
    def __init__(self, channel, author_id: int, content: str, auto: bool = True) -> None:
        self.channel = channel
        self.author = SimpleNamespace(id=author_id, display_name=f"user {author_id}", bot=False)
        self.content = content
        self.attachments: list = []
        self.guild = getattr(channel, "guild", None)
        self.client = CLIENT
        self.auto = auto


async def _dispatch(text: str, channel, author_id: int, auto: bool = True) -> None:
    if CLIENT is None or channel is None:
        return
    if not text.startswith(bf.PREFIX):
        text = bf.PREFIX + text
    await bf.handle(_FakeMessage(channel, author_id, text, auto=auto))


# --------------------------------------------------------------------------- #
# Shell plus
# --------------------------------------------------------------------------- #


@bf.command("sudo", usage="<command>", help="Run a command elevated (UAC prompt).")
async def cmd_sudo(message, args, raw):
    if not raw.strip():
        await message.channel.send("usage: `!sudo <command>`")
        return
    script = (
        "Start-Process -FilePath 'cmd.exe' -ArgumentList '/c',"
        + _ps_quote(raw)
        + " -Verb RunAs"
    )
    code, out = await asyncio.to_thread(_run_ps, script, 30)
    if code != 0:
        await message.channel.send(f"Elevation failed: {out.strip()[:300]}")
    else:
        await message.channel.send("🛡️ Elevated command launched. Approve the UAC prompt on the PC.")


@bf.command("shell", usage="start|stop|status", help="Interactive mode: raw lines run as shell commands.")
async def cmd_shell(message, args, raw):
    action = (args[0].lower() if args else "status")
    cid = message.channel.id
    if action == "start":
        SHELL_CHANNELS.add(cid)
        await message.channel.send("🐚 Shell mode ON. Plain lines run as commands. `!shell stop` to exit.")
    elif action == "stop":
        SHELL_CHANNELS.discard(cid)
        await message.channel.send("🐚 Shell mode OFF.")
    else:
        state = "ON" if cid in SHELL_CHANNELS else "OFF"
        await message.channel.send(f"🐚 Shell mode {state}. Usage: `!shell start|stop`")


async def _shell_hook(message) -> bool:
    if not SHELL_CHANNELS or message.channel.id not in SHELL_CHANNELS:
        return False
    content = (message.content or "").strip()
    if not content or content.startswith(bf.PREFIX):
        return False
    code, out = await asyncio.to_thread(_run_shell, content)
    if code not in (0, -1):
        out = f"{out}\n[exit {code}]" if out else f"[exit {code}]"
    await _send_output(message, out or "(no output)")
    return True


@bf.command("cd", usage="<path>", help="Change working directory for shell/file commands.")
async def cmd_cd(message, args, raw):
    target = raw.strip().strip('"') or str(Path.home())
    path = Path(os.path.expandvars(os.path.expanduser(target)))
    if not path.is_dir():
        await message.channel.send(f"Not a directory: `{path}`")
        return
    os.chdir(path)
    await message.channel.send(f"📁 cwd = `{os.getcwd()}`")


@bf.command("pwd", help="Show current working directory.")
async def cmd_pwd(message, args, raw):
    await message.channel.send(f"📁 `{os.getcwd()}`")


@bf.command("netstat", help="Raw netstat snapshot.")
async def cmd_netstat(message, args, raw):
    code, out = await asyncio.to_thread(_run_shell, "netstat -ano")
    lines = out.splitlines()[:90]
    await _send_output(message, "\n".join(lines))


@bf.command("ports", help="Listening TCP/UDP ports with owning process.")
async def cmd_ports(message, args, raw):
    def collect() -> str:
        import psutil

        rows = [f"{'PROTO':<6}{'LOCAL':<24}{'PID':>7}  PROCESS"]
        for conn in psutil.net_connections(kind="inet"):
            if conn.status != psutil.CONN_LISTEN:
                continue
            try:
                name = psutil.Process(conn.pid).name() if conn.pid else "?"
            except Exception:  # noqa: BLE001
                name = "?"
            local = f"{conn.laddr.ip}:{conn.laddr.port}" if conn.laddr else "?"
            rows.append(f"{'TCP' if conn.type == 1 else 'UDP':<6}{local:<24}{conn.pid or 0:>7}  {name}")
        return "\n".join(rows[:80])

    await _send_output(message, await asyncio.to_thread(collect))


@bf.command("connections", help="Established connections with remote address.")
async def cmd_connections(message, args, raw):
    def collect() -> str:
        import psutil

        rows = [f"{'LOCAL':<24}{'REMOTE':<24}{'PID':>7}  PROCESS"]
        for conn in psutil.net_connections(kind="inet"):
            if conn.status != psutil.CONN_ESTABLISHED or not conn.raddr:
                continue
            try:
                name = psutil.Process(conn.pid).name() if conn.pid else "?"
            except Exception:  # noqa: BLE001
                name = "?"
            local = f"{conn.laddr.ip}:{conn.laddr.port}" if conn.laddr else "?"
            remote = f"{conn.raddr.ip}:{conn.raddr.port}"
            rows.append(f"{local:<24}{remote:<24}{conn.pid or 0:>7}  {name}")
        return "\n".join(rows[:80])

    await _send_output(message, await asyncio.to_thread(collect))


@bf.command("services", usage="[filter]", help="List Windows services.")
async def cmd_services(message, args, raw):
    flt = raw.strip()
    where = ""
    if flt:
        where = " | Where-Object { $_.Name -like " + _ps_quote("*" + flt + "*") + " -or $_.DisplayName -like " + _ps_quote("*" + flt + "*") + " }"
    script = (
        "Get-Service" + where + " | Sort-Object Status,Name | "
        "Select-Object Status,Name,DisplayName | Format-Table -AutoSize | Out-String -Width 200"
    )
    code, out = await asyncio.to_thread(_run_ps, script)
    await _send_output(message, _page_text(message, out))


@bf.command("svcstart", usage="<name>", help="Start a Windows service.")
async def cmd_svcstart(message, args, raw):
    name = raw.strip()
    if not name:
        await message.channel.send("usage: `!svcstart <service name>`")
        return
    code, out = await asyncio.to_thread(
        _run_ps, "Start-Service -Name " + _ps_quote(name) + " -ErrorAction Stop; 'started'"
    )
    await message.channel.send(f"✅ Service `{name}` start requested." if code == 0 else f"Failed: {out.strip()[:300]}")


@bf.command("svcstop", usage="<name>", help="Stop a Windows service.")
async def cmd_svcstop(message, args, raw):
    name = raw.strip()
    if not name:
        await message.channel.send("usage: `!svcstop <service name>`")
        return
    code, out = await asyncio.to_thread(
        _run_ps, "Stop-Service -Name " + _ps_quote(name) + " -Force -ErrorAction Stop; 'stopped'"
    )
    await message.channel.send(f"🛑 Service `{name}` stop requested." if code == 0 else f"Failed: {out.strip()[:300]}")


@bf.command("startup", help="List autorun entries (Run keys + Startup folders).")
async def cmd_startup(message, args, raw):
    script = r"""
$keys = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run','HKLM:\Software\Microsoft\Windows\CurrentVersion\Run'
foreach ($k in $keys) {
  if (Test-Path $k) {
    (Get-ItemProperty $k).PSObject.Properties | Where-Object { $_.Name -notlike 'PS*' } | ForEach-Object {
      "RUN  $k :: $($_.Name) = $($_.Value)"
    }
  }
}
$folders = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup","$env:ProgramData\Microsoft\Windows\Start Menu\Programs\Startup"
foreach ($f in $folders) {
  if (Test-Path $f) { Get-ChildItem $f | ForEach-Object { "DIR  $f :: $($_.Name)" } }
}
"""
    code, out = await asyncio.to_thread(_run_ps, script)
    await _send_output(message, _page_text(message, out or "(none)"))


@bf.command("installed", usage="[filter]", help="Installed programs.")
async def cmd_installed(message, args, raw):
    flt = raw.strip()
    where = ""
    if flt:
        where = " | Where-Object { $_.DisplayName -like " + _ps_quote("*" + flt + "*") + " }"
    script = (
        "$roots='HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*',"
        "'HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*',"
        "'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*';"
        "Get-ItemProperty $roots -ErrorAction SilentlyContinue" + where
        + " | Where-Object { $_.DisplayName } | Sort-Object DisplayName | Select-Object -First 120 DisplayName,DisplayVersion"
        " | Format-Table -AutoSize | Out-String -Width 160"
    )
    code, out = await asyncio.to_thread(_run_ps, script)
    await _send_output(message, _page_text(message, out or "(none)"))


@bf.command("users", help="Local user accounts.")
async def cmd_users(message, args, raw):
    script = (
        "if (Get-Command Get-LocalUser -ErrorAction SilentlyContinue) {"
        " Get-LocalUser | Select-Object Name,Enabled,LastLogon | Format-Table -AutoSize | Out-String -Width 160"
        " } else { net user }"
    )
    code, out = await asyncio.to_thread(_run_ps, script)
    await _send_output(message, out or "(none)")


@bf.command("eventlog", usage="[count] [Error|Warning]", help="Recent System event log entries.")
async def cmd_eventlog(message, args, raw):
    count = 15
    level = ""
    for arg in args:
        if arg.isdigit():
            count = min(int(arg), 60)
        elif arg.lower() in ("error", "warning", "information"):
            level = arg.capitalize()
    script = "Get-WinEvent -LogName System -MaxEvents " + str(count)
    if level:
        script += " -Level " + level
    script += (
        " | Select-Object TimeCreated,LevelDisplayName,ProviderName,Id"
        " | Format-Table -AutoSize | Out-String -Width 200"
    )
    code, out = await asyncio.to_thread(_run_ps, script, 90)
    await _send_output(message, _page_text(message, out or "(none)"))


@bf.command("hash", usage="<path>", help="SHA256 of a file.")
async def cmd_hash(message, args, raw):
    path = Path(raw.strip().strip('"'))
    if not path.is_file():
        await message.channel.send(f"Not a file: `{path}`")
        return

    def digest() -> str:
        sha = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 256), b""):
                sha.update(chunk)
        stat = path.stat()
        return (
            f"File:   {path}\nSize:   {_human(stat.st_size)}\n"
            f"Mod:    {datetime.fromtimestamp(stat.st_mtime):%Y-%m-%d %H:%M:%S}\nSHA256: {sha.hexdigest()}"
        )

    await _send_output(message, await asyncio.to_thread(digest), code=False)


@bf.command("zip", usage="<path> [out.zip]", help="Zip a file or folder.")
async def cmd_zip(message, args, raw):
    if not raw.strip():
        await message.channel.send("usage: `!zip <path> [out.zip]`")
        return
    target = Path(args[0].strip('"'))
    if not target.exists():
        await message.channel.send(f"Not found: `{target}`")
        return

    def build() -> Path:
        out_arg = raw[len(args[0]) :].strip().strip('"')
        out = Path(out_arg) if out_arg else Path.cwd() / f"{target.name}.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            if target.is_file():
                zf.write(target, target.name)
            else:
                for item in target.rglob("*"):
                    if item.is_file():
                        zf.write(item, item.relative_to(target.parent))
        return out

    out = await asyncio.to_thread(build)
    await message.channel.send(f"📦 Created `{out}` ({_human(out.stat().st_size)})")


@bf.command("unzip", usage="<archive> [dest]", help="Extract a zip safely.")
async def cmd_unzip(message, args, raw):
    if not raw.strip():
        await message.channel.send("usage: `!unzip <archive> [dest]`")
        return
    archive = Path(args[0].strip('"'))
    dest = Path(raw[len(args[0]) :].strip().strip('"') or ".")
    if not archive.is_file():
        await message.channel.send(f"Not found: `{archive}`")
        return

    def extract() -> int:
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as zf:
            _safe_extract(zf, dest)
            return len(zf.infolist())

    try:
        count = await asyncio.to_thread(extract)
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Extract failed: {exc}")
        return
    await message.channel.send(f"📂 Extracted {count} file(s) to `{dest.resolve()}`")


@bf.command("search", usage="<glob> [root]", help="Find files by glob pattern.")
async def cmd_search(message, args, raw):
    if not args:
        await message.channel.send("usage: `!search <glob> [root]`")
        return
    pattern = args[0]
    root = Path(raw[len(pattern) :].strip().strip('"') or ".")

    def find() -> str:
        hits = []
        for item in root.rglob(pattern):
            hits.append(str(item))
            if len(hits) >= 80:
                break
        return "\n".join(hits) or "(no matches)"

    await _send_output(message, await asyncio.to_thread(find))


@bf.command("grep", usage="<text> [root]", help="Search text content inside files.")
async def cmd_grep(message, args, raw):
    if not args:
        await message.channel.send("usage: `!grep <text> [root]`")
        return
    needle = args[0]
    root = Path(raw[len(needle) :].strip().strip('"') or ".")
    exts = {".txt", ".log", ".py", ".js", ".json", ".ini", ".cfg", ".md", ".html", ".csv", ".yml", ".yaml", ".xml"}
    root = root if root.exists() else Path(".")

    def scan() -> str:
        hits: list[str] = []
        needle_l = needle.lower()
        for item in root.rglob("*"):
            if len(hits) >= 50:
                break
            if not item.is_file() or item.suffix.lower() not in exts:
                continue
            try:
                if item.stat().st_size > 2 * 1024 * 1024:
                    continue
                with item.open("rb") as fh:
                    blob = fh.read()
                if b"\x00" in blob:
                    continue
                for num, line in enumerate(blob.decode("utf-8", errors="replace").splitlines(), 1):
                    if needle_l in line.lower():
                        hits.append(f"{item}:{num}: {line.strip()[:140]}")
                        if len(hits) >= 50:
                            break
            except OSError:
                continue
        return "\n".join(hits) or "(no matches)"

    await _send_output(message, await asyncio.to_thread(scan))


@bf.command("fetch", usage="<url> [dir]", help="Download a URL onto the PC.")
async def cmd_fetch(message, args, raw):
    if not raw.strip():
        await message.channel.send("usage: `!fetch <url> [dir]`")
        return
    url = args[0]
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        await message.channel.send("Only http/https URLs allowed.")
        return
    dest_dir = Path(raw[len(url) :].strip().strip('"') or ".")
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = os.path.basename(urllib.parse.urlparse(url).path) or "download.bin"
    dest = dest_dir / name
    limit = 200 * 1024 * 1024

    def download() -> Path:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        total = 0
        with urllib.request.urlopen(request, timeout=30) as resp, dest.open("wb") as fh:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise ValueError("file exceeds 200MB limit")
                fh.write(chunk)
        return dest

    try:
        saved = await asyncio.to_thread(download)
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Download failed: {exc}")
        return
    size = saved.stat().st_size
    await message.channel.send(f"📥 Saved `{saved}` ({_human(size)})")
    if size <= bf.MAX_UPLOAD:
        await message.channel.send(file=discord.File(str(saved)))


# --------------------------------------------------------------------------- #
# Screen / media
# --------------------------------------------------------------------------- #


def _monitors() -> list[dict]:
    if not _is_windows():
        return []
    from ctypes import wintypes

    class RECT(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    found: list[dict] = []

    def callback(hmon, hdc, lprc, data):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        if ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            rect = info.rcMonitor
            found.append(
                {
                    "left": rect.left,
                    "top": rect.top,
                    "width": rect.right - rect.left,
                    "height": rect.bottom - rect.top,
                    "primary": bool(info.dwFlags & 1),
                }
            )
        return 1

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(RECT), wintypes.LPARAM)
    ctypes.windll.user32.EnumDisplayMonitors(0, 0, proc(callback), 0)
    return found


@bf.command("monitors", help="List displays with bounds.")
async def cmd_monitors(message, args, raw):
    monitors = _monitors()
    if not monitors:
        await message.channel.send("Monitor enumeration unavailable.")
        return
    lines = []
    for index, mon in enumerate(monitors):
        primary = " (primary)" if mon["primary"] else ""
        lines.append(
            f"[{index}] {mon['width']}x{mon['height']} at {mon['left']},{mon['top']}{primary}"
        )
    await _send_output(message, "\n".join(lines), code=False)


@bf.command("grab", usage="[index | x,y,w,h]", help="Screenshot a display or region.")
async def cmd_grab(message, args, raw):
    import pyautogui

    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    spec = raw.strip()
    region = None
    if not spec:
        primary = next((m for m in _monitors() if m["primary"]), None)
        if primary:
            region = (primary["left"], primary["top"], primary["width"], primary["height"])
    elif "," in spec:
        parts = [p.strip() for p in spec.split(",")]
        if len(parts) != 4 or not all(p.lstrip("-").isdigit() for p in parts):
            await message.channel.send("Region must be `x,y,w,h`.")
            return
        region = tuple(int(p) for p in parts)
    elif spec.isdigit():
        monitors = _monitors()
        index = int(spec)
        if index >= len(monitors):
            await message.channel.send(f"No monitor index {index}.")
            return
        mon = monitors[index]
        region = (mon["left"], mon["top"], mon["width"], mon["height"])
    else:
        await message.channel.send("usage: `!grab [index | x,y,w,h]`")
        return

    path = Path(f"grab_{now}.png")
    image = await asyncio.to_thread(pyautogui.screenshot, region=region) if region else await asyncio.to_thread(pyautogui.screenshot)
    image.save(path)
    await message.channel.send(file=discord.File(str(path)))
    _delete_quietly(path)


@bf.command("record", usage="[seconds]", help="Record the screen to MP4 (max 30s).")
async def cmd_record(message, args, raw):
    import cv2
    import numpy as np
    import pyautogui

    seconds = int(args[0]) if args and args[0].isdigit() else 10
    seconds = max(1, min(seconds, 30))
    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = Path(f"screen_{now}.mp4")
    width, height = pyautogui.size()
    fps = 8

    def capture() -> Path:
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
        frames = seconds * fps
        for _ in range(frames):
            frame = np.array(pyautogui.screenshot())
            writer.write(cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))
        writer.release()
        return path

    try:
        saved = await asyncio.to_thread(capture)
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Recording failed: {exc}")
        return
    size = saved.stat().st_size
    if size > bf.MAX_UPLOAD:
        await message.channel.send(f"🎥 Saved `{saved}` ({_human(size)}) — too big to upload.")
    else:
        await message.channel.send(f"🎥 {seconds}s screen recording:", file=discord.File(str(saved)))
        _delete_quietly(saved)


@bf.command("videocam", usage="[seconds] [index]", help="Record a webcam clip.")
async def cmd_videocam(message, args, raw):
    import cv2

    seconds = int(args[0]) if args and args[0].isdigit() else 5
    seconds = max(1, min(seconds, 30))
    index = int(args[1]) if len(args) > 1 and args[1].isdigit() else 0
    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = Path(f"cam_{now}.mp4")

    def capture() -> Path | None:
        cam = cv2.VideoCapture(index)
        if not cam.isOpened():
            return None
        fps = cam.get(cv2.CAP_PROP_FPS) or 20
        fps = min(max(fps, 10), 30)
        width = int(cam.get(cv2.CAP_PROP_FRAME_WIDTH)) or 640
        height = int(cam.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 480
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
        frames = int(seconds * fps)
        for _ in range(frames):
            ok, frame = cam.read()
            if not ok:
                break
            writer.write(frame)
        writer.release()
        cam.release()
        return path

    saved = await asyncio.to_thread(capture)
    if saved is None or not saved.exists():
        await message.channel.send(f"Camera {index} unavailable.")
        return
    size = saved.stat().st_size
    if size > bf.MAX_UPLOAD:
        await message.channel.send(f"🎥 Saved `{saved}` ({_human(size)}) — too big to upload.")
    else:
        await message.channel.send(file=discord.File(str(saved)))
        _delete_quietly(saved)


@bf.command("cameras", help="List camera devices.")
async def cmd_cameras(message, args, raw):
    script = (
        "Get-PnpDevice -Class Camera -ErrorAction SilentlyContinue | "
        "Select-Object Status,FriendlyName | Format-Table -AutoSize | Out-String -Width 160"
    )
    code, out = await asyncio.to_thread(_run_ps, script)
    await _send_output(message, out.strip() or "(none)")


@bf.command("listen", usage="[seconds]", help="Record microphone audio (max 30s).")
async def cmd_listen(message, args, raw):
    seconds = int(args[0]) if args and args[0].isdigit() else 5
    seconds = max(1, min(seconds, 30))
    try:
        import numpy as np
        import sounddevice as sd
    except ImportError as exc:
        await message.channel.send(f"Missing package: {exc}. Run `pip install sounddevice numpy`.")
        return

    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = Path(f"mic_{now}.wav")

    def capture() -> Path:
        rate = 44100
        data = sd.rec(int(seconds * rate), samplerate=rate, channels=1, dtype="int16")
        sd.wait()
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(data.tobytes())
        return path

    try:
        saved = await asyncio.to_thread(capture)
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Mic record failed: {exc}")
        return
    size = saved.stat().st_size
    if size > bf.MAX_UPLOAD:
        await message.channel.send(f"🎙️ Saved `{saved}` ({_human(size)}) — too big.")
    else:
        await message.channel.send(file=discord.File(str(saved)))
        _delete_quietly(saved)


@bf.command("play", usage="<file|url>", help="Open media with the default player.")
async def cmd_play(message, args, raw):
    target = raw.strip().strip('"')
    if not target:
        await message.channel.send("usage: `!play <file|url>`")
        return
    if re.match(r"^[a-z]+://", target):
        os.startfile(target)  # noqa: S606
    else:
        path = Path(target)
        if not path.exists():
            await message.channel.send(f"Not found: `{path}`")
            return
        os.startfile(str(path))  # noqa: S606
    await message.channel.send(f"▶️ Playing `{target}`")


@bf.command("media", usage="playpause|next|prev|stop|volup|voldown", help="Media keys.")
async def cmd_media(message, args, raw):
    import pyautogui

    action = (args[0].lower() if args else "")
    mapping = {
        "playpause": ("playpause", 1),
        "play": ("playpause", 1),
        "next": ("nexttrack", 1),
        "prev": ("prevtrack", 1),
        "stop": ("stop", 1),
        "volup": ("volumeup", 5),
        "voldown": ("volumedown", 5),
    }
    if action not in mapping:
        await message.channel.send("usage: `!media playpause|next|prev|stop|volup|voldown`")
        return
    key, presses = mapping[action]
    await asyncio.to_thread(pyautogui.press, key, presses)
    await message.channel.send(f"🎵 {action} sent.")


@bf.command("brightness", usage="[0-100 | +10 | -10]", help="Get or set screen brightness.")
async def cmd_brightness(message, args, raw):
    spec = raw.strip()
    if spec and not re.match(r"^[+-]?\d+$", spec):
        await message.channel.send("usage: `!brightness [0-100 | +10 | -10]`")
        return
    if spec:
        expr = str(int(spec))
        if spec.startswith(("+", "-")):
            expr = "$current + (" + spec + ")"
    else:
        expr = "$current"
    script = (
        "$m = Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightness -ErrorAction Stop;"
        "$current = $m.CurrentBrightness;"
        "$target = [int](" + expr + ");"
        "$target = [Math]::Max(0,[Math]::Min(100,$target));"
        "if ($target -ne $current) {"
        " Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods |"
        " Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{Timeout=1;Brightness=$target} | Out-Null"
        "};"
        "\"BRIGHTNESS $current -> $target\""
    )
    code, out = await asyncio.to_thread(_run_ps, script, 30)
    if code != 0:
        await message.channel.send(f"Brightness unsupported on this display: {out.strip()[:200]}")
        return
    await message.channel.send(f"🔆 {out.strip()}")


@bf.command("nightlight", help="Open the Night light settings page.")
async def cmd_nightlight(message, args, raw):
    os.startfile("ms-settings:nightlight")  # noqa: S606
    await message.channel.send("🌙 Opened Night light settings (toggle not scriptable safely).")


# --------------------------------------------------------------------------- #
# Input automation
# --------------------------------------------------------------------------- #


@bf.command("macro", usage="[set name = steps | del name]", help="Manage saved input macros.")
async def cmd_macro(message, args, raw):
    spec = raw.strip()
    if not spec:
        if not MACROS:
            await message.channel.send("No macros saved. Usage: `!macro set name = k:ctrl+s ; t:hello`")
            return
        lines = [f"`{name}`: {steps[:120]}" for name, steps in sorted(MACROS.items())]
        await _send_output(message, "\n".join(lines), code=False)
        return

    set_match = re.match(r"^set\s+(\S+)\s*=\s*(.+)$", spec, re.IGNORECASE)
    if set_match:
        name, steps = set_match.group(1), set_match.group(2).strip()
        MACROS[name] = steps
        _save_json(MACROS_FILE, MACROS)
        await message.channel.send(f"💾 Macro `{name}` saved ({len(steps.split(';'))} steps).")
        return

    del_match = re.match(r"^(?:del(?:ete)?)\s+(\S+)$", spec, re.IGNORECASE)
    if del_match:
        name = del_match.group(1)
        if MACROS.pop(name, None) is not None:
            _save_json(MACROS_FILE, MACROS)
            await message.channel.send(f"🗑️ Macro `{name}` deleted.")
        else:
            await message.channel.send(f"No macro `{name}`.")
        return

    await message.channel.send("usage: `!macro`, `!macro set name = steps`, `!macro del name`")


@bf.command("run", usage="<macro>", help="Run a saved macro.")
async def cmd_run(message, args, raw):
    name = raw.strip()
    if name not in MACROS:
        await message.channel.send(f"No macro `{name}`.")
        return
    steps = [step.strip() for step in MACROS[name].split(";") if step.strip()]

    def execute() -> None:
        import pyautogui

        for step in steps:
            kind, _, value = step.partition(":")
            kind = kind.strip().lower()
            value = value.strip()
            if kind == "k":
                bf._press_keys(value)
            elif kind == "t":
                bf._type_text(value)
            elif kind == "s":
                time.sleep(float(value))
            elif kind == "m":
                x, y = value.split(",")[:2]
                pyautogui.moveTo(int(x), int(y), 0.2)
            elif kind == "c":
                pyautogui.click(button=value or "left")
            elif kind == "url":
                os.startfile(value)  # noqa: S606

    try:
        await asyncio.to_thread(execute)
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Macro failed: {exc}")
        return
    await message.channel.send(f"▶️ Macro `{name}` finished ({len(steps)} steps).")


@bf.command("drag", usage="<x1> <y1> <x2> <y2>", help="Drag from one point to another.")
async def cmd_drag(message, args, raw):
    if len(args) != 4 or not all(a.lstrip("-").isdigit() for a in args):
        await message.channel.send("usage: `!drag x1 y1 x2 y2`")
        return
    import pyautogui

    x1, y1, x2, y2 = (int(a) for a in args)
    await asyncio.to_thread(pyautogui.moveTo, x1, y1, 0.2)
    await asyncio.to_thread(pyautogui.dragTo, x2, y2, 0.3, button="left")
    await message.channel.send(f"🖱️ Dragged {x1},{y1} → {x2},{y2}.")


@bf.command("dclick", help="Double-click at the current mouse position.")
async def cmd_dclick(message, args, raw):
    import pyautogui

    await asyncio.to_thread(pyautogui.doubleClick)
    await message.channel.send("🖱️ Double-click.")


@bf.command("scrollto", usage="<x> <y> [clicks]", help="Move to a point and scroll.")
async def cmd_scrollto(message, args, raw):
    if len(args) < 2 or not args[0].lstrip("-").isdigit() or not args[1].lstrip("-").isdigit():
        await message.channel.send("usage: `!scrollto x y [clicks]`")
        return
    import pyautogui

    x, y = int(args[0]), int(args[1])
    clicks = int(args[2]) if len(args) > 2 and args[2].lstrip("-").isdigit() else 3
    await asyncio.to_thread(pyautogui.moveTo, x, y, 0.2)
    await asyncio.to_thread(pyautogui.scroll, clicks)
    await message.channel.send(f"🖱️ Scrolled {clicks} at {x},{y}.")


@bf.command("alttab", help="Send Alt+Tab.")
async def cmd_alttab(message, args, raw):
    import pyautogui

    await asyncio.to_thread(pyautogui.hotkey, "alt", "tab")
    await message.channel.send("🔁 Alt+Tab.")


@bf.command("winact", usage="close|min|max", help="Act on the focused window.")
async def cmd_winact(message, args, raw):
    import pygetwindow as gw

    action = (args[0].lower() if args else "")
    window = gw.getActiveWindow()
    if not window:
        await message.channel.send("No active window.")
        return
    try:
        if action == "close":
            window.close()
        elif action in ("min", "minimize"):
            window.minimize()
        elif action in ("max", "maximize"):
            window.maximize()
        else:
            await message.channel.send("usage: `!winact close|min|max`")
            return
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Failed: {exc}")
        return
    await message.channel.send(f"🪟 {action}: **{window.title}**")


@bf.command("vd", usage="prev|next", help="Switch virtual desktop.")
async def cmd_vd(message, args, raw):
    import pyautogui

    action = (args[0].lower() if args else "next")
    if action in ("prev", "left"):
        await asyncio.to_thread(pyautogui.hotkey, "ctrl", "win", "left")
    elif action in ("next", "right"):
        await asyncio.to_thread(pyautogui.hotkey, "ctrl", "win", "right")
    else:
        await message.channel.send("usage: `!vd prev|next`")
        return
    await message.channel.send(f"🖥️ Virtual desktop {action}.")


# --------------------------------------------------------------------------- #
# OCR
# --------------------------------------------------------------------------- #


def _tesseract_ready():
    import pytesseract

    if shutil.which("tesseract"):
        return pytesseract
    for candidate in (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ):
        if Path(candidate).is_file():
            pytesseract.pytesseract.tesseract_cmd = candidate
            return pytesseract
    return None


@bf.command("ocr", usage="[x,y,w,h]", help="OCR the screen (needs Tesseract).")
async def cmd_ocr(message, args, raw):
    try:
        tess = _tesseract_ready()
    except ImportError:
        await message.channel.send("Missing `pytesseract`. Run `pip install pytesseract` + install Tesseract.")
        return
    if tess is None:
        await message.channel.send("Tesseract binary not found. Install from https://github.com/UB-Mannheim/tesseract/wiki")
        return
    import pyautogui

    region = None
    if raw.strip():
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) == 4 and all(p.lstrip("-").isdigit() for p in parts):
            region = tuple(int(p) for p in parts)
    image = await asyncio.to_thread(pyautogui.screenshot, region=region) if region else await asyncio.to_thread(pyautogui.screenshot)
    text = await asyncio.to_thread(tess.image_to_string, image)
    await _send_output(message, text.strip() or "(no text found)", code=False)


@bf.command("clicktext", usage="<text>", help="Find text on screen with OCR and click it.")
async def cmd_clicktext(message, args, raw):
    needle = raw.strip().lower()
    if not needle:
        await message.channel.send("usage: `!clicktext <text>`")
        return
    try:
        tess = _tesseract_ready()
    except ImportError:
        await message.channel.send("Missing `pytesseract`.")
        return
    if tess is None:
        await message.channel.send("Tesseract binary not found.")
        return
    import pyautogui

    image = await asyncio.to_thread(pyautogui.screenshot)
    data = await asyncio.to_thread(tess.image_to_data, image, output_type=tess.Output.DICT)
    for index, word in enumerate(data.get("text", [])):
        if word and needle in word.lower():
            x = data["left"][index] + data["width"][index] // 2
            y = data["top"][index] + data["height"][index] // 2
            await asyncio.to_thread(pyautogui.click, x, y)
            await message.channel.send(f"🖱️ Clicked `{word}` at {x},{y}.")
            return
    await message.channel.send(f"Text `{raw.strip()}` not found on screen.")


# --------------------------------------------------------------------------- #
# System
# --------------------------------------------------------------------------- #


@bf.command("temps", help="Motherboard/ACPI temperature sensors.")
async def cmd_temps(message, args, raw):
    script = r"""
try {
  $z = Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction Stop
  $z | ForEach-Object { "{0}: {1:N1} C" -f $_.InstanceName, (($_.CurrentTemperature / 10) - 273.15) }
} catch { "NO_SENSOR" }
"""
    code, out = await asyncio.to_thread(_run_ps, script, 30)
    await _send_output(message, out.strip() or "NO_SENSOR")


@bf.command("gpu", help="GPU adapter info.")
async def cmd_gpu(message, args, raw):
    script = (
        "Get-CimInstance Win32_VideoController | Select-Object Name,DriverVersion,"
        "@{n='VRAM_GB';e={[math]::Round($_.AdapterRAM/1GB,2)}} | Format-Table -AutoSize | Out-String -Width 200"
    )
    code, out = await asyncio.to_thread(_run_ps, script, 30)
    await _send_output(message, out.strip() or "(none)")


@bf.command("smart", help="Disk health summary.")
async def cmd_smart(message, args, raw):
    script = (
        "Get-PhysicalDisk | Select-Object FriendlyName,MediaType,HealthStatus,OperationalStatus,"
        "@{n='Size_GB';e={[math]::Round($_.Size/1GB,1)}} | Format-Table -AutoSize | Out-String -Width 200"
    )
    code, out = await asyncio.to_thread(_run_ps, script, 30)
    await _send_output(message, out.strip() or "(none)")


@bf.command("disks", help="Volumes and free space.")
async def cmd_disks(message, args, raw):
    def collect() -> str:
        import psutil

        rows = []
        for part in psutil.disk_partitions(all=False):
            try:
                usage = psutil.disk_usage(part.mountpoint)
            except OSError:
                continue
            rows.append(
                f"{part.device:<6} {part.fstype:<6} {_human(usage.used):>9} / {_human(usage.total):>9} "
                f"({usage.percent:.0f}%)"
            )
        return "\n".join(rows) or "(none)"

    await _send_output(message, await asyncio.to_thread(collect), code=False)


@bf.command("updates", help="Pending Windows updates.")
async def cmd_updates(message, args, raw):
    script = (
        "$s = New-Object -ComObject Microsoft.Update.Session;"
        "$q = $s.CreateUpdateSearcher();"
        "$r = $q.Search('IsInstalled=0 and IsHidden=0');"
        "\"PENDING=$($r.Updates.Count)\";"
        "$r.Updates | Select-Object -First 10 Title | Format-Table -AutoSize | Out-String -Width 160"
    )
    code, out = await asyncio.to_thread(_run_ps, script, 120)
    await _send_output(message, out.strip() or "(none)")


@bf.command("wifiscan", help="Scan nearby Wi-Fi networks.")
async def cmd_wifiscan(message, args, raw):
    code, out = await asyncio.to_thread(_run_shell, "netsh wlan show networks mode=bssid")
    lines = out.splitlines()[:100]
    await _send_output(message, "\n".join(lines))


@bf.command("sleep", help="Put the PC to sleep.")
async def cmd_sleep(message, args, raw):
    await asyncio.to_thread(_run_shell, "rundll32.exe powrprof.dll,SetSuspendState 0,1,0")
    await message.channel.send("😴 Sleeping.")


@bf.command("hibernate", help="Hibernate the PC.")
async def cmd_hibernate(message, args, raw):
    await asyncio.to_thread(_run_shell, "shutdown /h")
    await message.channel.send("😴 Hibernating.")


@bf.command("monitoroff", help="Turn the display off.")
async def cmd_monitoroff(message, args, raw):
    if _is_windows():
        ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)
    await message.channel.send("🖥️ Display off.")


@bf.command("monitoron", help="Wake the display.")
async def cmd_monitoron(message, args, raw):
    import pyautogui

    await asyncio.to_thread(pyautogui.moveRel, 2, 0, 0.1)
    await message.channel.send("🖥️ Display wake sent.")


@bf.command("keepawake", usage="on|off", help="Prevent sleep/display-off.")
async def cmd_keepawake(message, args, raw):
    global KEEPawake_ON
    if not _is_windows():
        await message.channel.send("Windows only.")
        return
    action = (args[0].lower() if args else "")
    es_continuous = 0x80000000
    es_system = 0x00000001
    es_display = 0x00000002
    if action == "on":
        ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system | es_display)
        KEEPawake_ON = True
        await message.channel.send("☕ Keep-awake ON.")
    elif action == "off":
        ctypes.windll.kernel32.SetThreadExecutionState(es_continuous)
        KEEPawake_ON = False
        await message.channel.send("☕ Keep-awake OFF.")
    else:
        await message.channel.send(f"Keep-awake is {'ON' if KEEPawake_ON else 'OFF'}. usage: `!keepawake on|off`")


@bf.command("pinghost", usage="<host>", help="Ping a host.")
async def cmd_pinghost(message, args, raw):
    host = raw.strip()
    if not host:
        await message.channel.send("usage: `!pinghost <host>`")
        return
    code, out = await asyncio.to_thread(_run_shell, f"ping -n 4 {host}", 30)
    await _send_output(message, out)


@bf.command("dns", usage="<name>", help="Resolve a name (nslookup).")
async def cmd_dns(message, args, raw):
    name = raw.strip()
    if not name:
        await message.channel.send("usage: `!dns <name>`")
        return
    code, out = await asyncio.to_thread(_run_shell, f"nslookup {name}", 30)
    await _send_output(message, out)


@bf.command("speedtest", help="Quick download speed test (Cloudflare, 10MB).")
async def cmd_speedtest(message, args, raw):
    url = "https://speed.cloudflare.com/__down?bytes=10000000"

    def measure() -> str:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        start = time.perf_counter()
        total = 0
        with urllib.request.urlopen(request, timeout=30) as resp:
            while True:
                chunk = resp.read(128 * 1024)
                if not chunk:
                    break
                total += len(chunk)
        elapsed = max(time.perf_counter() - start, 0.001)
        mbps = (total * 8 / 1_000_000) / elapsed
        return f"Downloaded {_human(total)} in {elapsed:.1f}s → **{mbps:.1f} Mbps**"

    try:
        result = await asyncio.to_thread(measure)
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Speed test failed: {exc}")
        return
    await message.channel.send(result)


# --------------------------------------------------------------------------- #
# Scheduling
# --------------------------------------------------------------------------- #


def _parse_interval(spec: str) -> int | None:
    match = re.match(r"^(\d+)\s*([smh]?)$", spec.strip().lower())
    if not match:
        return None
    value = int(match.group(1))
    unit = match.group(2) or "s"
    return value * {"s": 1, "m": 60, "h": 3600}[unit]


def _persist_tasks() -> None:
    _save_json(
        TASKS_FILE,
        {"next_id": NEXT_TASK_ID, "tasks": [defn for defn in TASK_DEFS.values()]},
    )


async def _task_loop(defn: dict) -> None:
    while True:
        await asyncio.sleep(defn["interval"])
        channel = CLIENT.get_channel(defn["channel_id"]) if CLIENT else None
        if channel is None:
            return
        try:
            await _dispatch(defn["text"], channel, defn["user_id"])
        except Exception:  # noqa: BLE001
            continue


def _start_task(defn: dict) -> None:
    task = asyncio.create_task(_task_loop(defn))
    TASKS[defn["id"]] = task
    TASK_DEFS[defn["id"]] = defn


@bf.command("every", usage="<interval> <command>", help="Repeat a command (5s/10m/1h).")
async def cmd_every(message, args, raw):
    global NEXT_TASK_ID
    if len(args) < 2:
        await message.channel.send("usage: `!every 5m screenshot`")
        return
    interval = _parse_interval(args[0])
    if interval is None or interval < 5:
        await message.channel.send("Interval must be >= 5s, e.g. `5m`, `30s`, `1h`.")
        return
    text = raw[len(args[0]) :].strip()
    defn = {
        "id": NEXT_TASK_ID,
        "channel_id": message.channel.id,
        "text": text,
        "interval": interval,
        "user_id": message.author.id,
    }
    NEXT_TASK_ID += 1
    _start_task(defn)
    _persist_tasks()
    await message.channel.send(f"⏰ Task #{defn['id']} every {args[0]}: `{text}`")


@bf.command("tasks", help="List scheduled tasks.")
async def cmd_tasks(message, args, raw):
    if not TASK_DEFS:
        await message.channel.send("No scheduled tasks.")
        return
    lines = []
    for defn in TASK_DEFS.values():
        lines.append(f"#{defn['id']} every {defn['interval']}s: `{defn['text']}`")
    await _send_output(message, "\n".join(lines), code=False)


@bf.command("stop", usage="<id>", help="Stop a scheduled task.")
async def cmd_stop(message, args, raw):
    if not args or not args[0].isdigit():
        await message.channel.send("usage: `!stop <task id>`")
        return
    task_id = int(args[0])
    task = TASKS.pop(task_id, None)
    if task:
        task.cancel()
    TASK_DEFS.pop(task_id, None)
    _persist_tasks()
    await message.channel.send(f"🛑 Task #{task_id} stopped." if task else f"No task #{task_id}.")


@bf.command("stopall", help="Stop every scheduled task.")
async def cmd_stopall(message, args, raw):
    count = len(TASKS)
    for task in TASKS.values():
        task.cancel()
    TASKS.clear()
    TASK_DEFS.clear()
    _persist_tasks()
    await message.channel.send(f"🛑 Stopped {count} task(s).")


@bf.command("at", usage="<HH:MM> <command>", help="Run a command once at a wall-clock time.")
async def cmd_at(message, args, raw):
    if len(args) < 2:
        await message.channel.send("usage: `!at 23:30 shutdown 120`")
        return
    match = re.match(r"^(\d{1,2}):(\d{2})$", args[0])
    if not match:
        await message.channel.send("Time must be `HH:MM` (24h).")
        return
    hour, minute = int(match.group(1)), int(match.group(2))
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    delay = (target - now).total_seconds()
    text = raw[len(args[0]) :].strip()
    channel = message.channel
    user_id = message.author.id

    async def later() -> None:
        await asyncio.sleep(delay)
        await _dispatch(text, channel, user_id)

    asyncio.create_task(later())
    await message.channel.send(f"⏰ `{text}` scheduled at {target:%Y-%m-%d %H:%M}.")


@bf.command("watch", usage="<path>", help="Notify when a file changes.")
async def cmd_watch(message, args, raw):
    target = Path(raw.strip().strip('"'))
    if not target.exists():
        await message.channel.send(f"Not found: `{target}`")
        return
    key = str(target.resolve())
    if key in WATCHES:
        await message.channel.send("Already watching that path.")
        return
    channel = message.channel

    async def watcher() -> None:
        last = target.stat().st_mtime if target.exists() else 0
        while True:
            await asyncio.sleep(5)
            try:
                current = target.stat().st_mtime if target.exists() else 0
            except OSError:
                current = 0
            if current != last:
                last = current
                try:
                    await channel.send(f"👁️ Changed: `{target}`")
                except Exception:  # noqa: BLE001
                    return

    WATCHES[key] = asyncio.create_task(watcher())
    await message.channel.send(f"👁️ Watching `{target}` (5s poll).")


@bf.command("unwatch", usage="<path>", help="Stop watching a path.")
async def cmd_unwatch(message, args, raw):
    key = str(Path(raw.strip().strip('"')).resolve())
    task = WATCHES.pop(key, None)
    if task:
        task.cancel()
        await message.channel.send(f"👁️ Stopped watching `{key}`.")
    else:
        await message.channel.send("That path is not being watched.")


@bf.command("watches", help="List watched paths.")
async def cmd_watches(message, args, raw):
    if not WATCHES:
        await message.channel.send("No watchers.")
        return
    await _send_output(message, "\n".join(f"`{key}`" for key in WATCHES), code=False)


# --------------------------------------------------------------------------- #
# Discord UX / fleet / maintenance / safety
# --------------------------------------------------------------------------- #


@bf.command("more", help="Show the next page of the last long output.")
async def cmd_more(message, args, raw):
    pages = PAGES.get(message.channel.id)
    if not pages or not isinstance(pages, list):
        await message.channel.send("Nothing to page.")
        return
    del pages[0]
    if not pages:
        PAGES.pop(message.channel.id, None)
        await message.channel.send("End of output.")
        return
    await _send_output(message, pages[0], code=False)


@bf.command("uptime", help="Bot process uptime.")
async def cmd_uptime(message, args, raw):
    seconds = int(time.time() - START_TIME)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    await message.channel.send(f"⏱️ Uptime {hours}h {minutes}m {secs}s | host `{CONFIG['host']}` | pid {os.getpid()}")


@bf.command("version", help="Bot version info.")
async def cmd_version(message, args, raw):
    await message.channel.send(
        f"**Remote Assistant {VERSION}**\n"
        f"Python {platform.python_version()} | discord.py {discord.__version__} | "
        f"commands {len(bf.COMMANDS)} | host `{CONFIG['host']}`"
    )


@bf.command("log", usage="[lines]", help="Tail the command audit log.")
async def cmd_log(message, args, raw):
    count = int(args[0]) if args and args[0].isdigit() else 20
    count = min(count, 100)
    path = bf.AUDIT_PATH
    if not path.is_file():
        await message.channel.send("No audit log yet.")
        return
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-count:]
    await _send_output(message, "\n".join(lines) or "(empty)")


@bf.command("host", usage="<name>", help="Name this machine for fleet commands.")
async def cmd_host(message, args, raw):
    name = raw.strip() or socket.gethostname().split(".")[0]
    CONFIG["host"] = name
    _save_json(CONFIG_FILE, CONFIG)
    await message.channel.send(f"🏷️ Host name = `{name}`")


@bf.command("fleet", usage="<channel_id|off>", help="Set the fleet heartbeat channel.")
async def cmd_fleet(message, args, raw):
    spec = raw.strip()
    if spec.lower() == "off":
        CONFIG["fleet_channel"] = 0
        _save_json(CONFIG_FILE, CONFIG)
        await message.channel.send("Fleet heartbeats off.")
        return
    if not spec.isdigit():
        await message.channel.send("usage: `!fleet <channel_id|off>`")
        return
    CONFIG["fleet_channel"] = int(spec)
    _save_json(CONFIG_FILE, CONFIG)
    await message.channel.send(f"📡 Fleet channel set to `{spec}`.")


async def _heartbeat_loop() -> None:
    while True:
        channel_id = CONFIG.get("fleet_channel") or 0
        channel = CLIENT.get_channel(channel_id) if CLIENT and channel_id else None
        if channel is not None:
            try:
                await channel.send(
                    f"HB host={CONFIG['host']} pid={os.getpid()} ts={datetime.now().isoformat(timespec='seconds')}"
                )
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(60)


@bf.command("peers", help="List machines reporting in the fleet channel.")
async def cmd_peers(message, args, raw):
    channel_id = CONFIG.get("fleet_channel") or 0
    channel = CLIENT.get_channel(channel_id) if CLIENT and channel_id else None
    if channel is None:
        await message.channel.send("Fleet channel not set. Use `!fleet <channel_id>`.")
        return
    latest: dict[str, str] = {}
    async for msg in channel.history(limit=200):
        match = re.search(r"HB host=(\S+) pid=(\d+) ts=(\S+)", msg.content or "")
        if match and match.group(1) not in latest:
            latest[match.group(1)] = f"{match.group(3)} (pid {match.group(2)})"
    if not latest:
        await message.channel.send("No heartbeats found.")
        return
    lines = [f"`{host}` — {stamp}" for host, stamp in sorted(latest.items())]
    await _send_output(message, "\n".join(lines), code=False)


@bf.command("to", usage="<host> <command>", help="Run a command on another fleet machine.")
async def cmd_to(message, args, raw):
    if len(args) < 2:
        await message.channel.send("usage: `!to <host> <command>`")
        return
    target, _, inner = raw.partition(" ")
    if target.lower() != str(CONFIG["host"]).lower():
        return  # not for this machine; stay silent
    await _dispatch(inner.strip(), message.channel, message.author.id, auto=True)
    await message.channel.send(f"✅ Executed local part of `!to {target}`.")


@bf.command("update", usage="<url>", help="Download bot file update from URL.")
async def cmd_update(message, args, raw):
    url = raw.strip()
    if not url:
        await message.channel.send("usage: `!update <https url>`")
        return
    if urllib.parse.urlparse(url).scheme.lower() not in ("http", "https"):
        await message.channel.send("Only http/https URLs allowed.")
        return
    name = os.path.basename(urllib.parse.urlparse(url).path)
    if not name:
        await message.channel.send("URL has no filename.")
        return
    allowed = {"bot.py", "bot_features.py", "bot_advanced.py", "bootstrap.py", "requirements.txt"}
    dest_dir = HERE if name in allowed else HERE / "updates"
    dest_dir.mkdir(exist_ok=True)
    dest = dest_dir / name

    def download() -> Path:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as resp:
            blob = resp.read(2 * 1024 * 1024)
        if name in allowed:
            backup = dest.with_suffix(dest.suffix + ".bak")
            if dest.exists():
                shutil.copy2(dest, backup)
        dest.write_bytes(blob)
        return dest

    try:
        saved = await asyncio.to_thread(download)
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Update failed: {exc}")
        return
    await message.channel.send(
        f"📦 Saved `{saved}` ({_human(saved.stat().st_size)})."
        + (" Restart with `!rebootbot`." if name in allowed else "")
    )


@bf.command("rebootbot", help="Restart the bot process.")
async def cmd_rebootbot(message, args, raw):
    await message.channel.send("♻️ Restarting bot process...")

    async def restart() -> None:
        await asyncio.sleep(2)
        script = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else MAIN_FILE
        os.execv(sys.executable, [sys.executable, str(script)])

    asyncio.create_task(restart())


@bf.command("panic", usage="[off]", help="Freeze all commands until !panic off.")
async def cmd_panic(message, args, raw):
    if args and args[0].lower() == "off":
        bf.PANIC = False
        await message.channel.send("🟢 Panic mode OFF.")
        return
    bf.PANIC = True
    for task in TASKS.values():
        task.cancel()
    TASKS.clear()
    await message.channel.send("🔴 Panic mode ON. All commands ignored except `!panic off`. Tasks stopped.")


@bf.command("cooldown", usage="[seconds]", help="Per-user command cooldown.")
async def cmd_cooldown(message, args, raw):
    if not args or not args[0].isdigit():
        await message.channel.send(f"Cooldown = {bf.COOLDOWN_SECONDS}s. usage: `!cooldown <seconds>`")
        return
    bf.COOLDOWN_SECONDS = float(min(int(args[0]), 60))
    await message.channel.send(f"⏳ Cooldown set to {bf.COOLDOWN_SECONDS:g}s per user.")


@bf.command("dmonly", usage="on|off", help="Only answer direct messages.")
async def cmd_dmonly(message, args, raw):
    action = (args[0].lower() if args else "")
    if action == "on":
        bf.DM_ONLY = True
        await message.channel.send("📬 DM-only ON.")
    elif action == "off":
        bf.DM_ONLY = False
        await message.channel.send("📬 DM-only OFF.")
    else:
        await message.channel.send(f"DM-only is {'ON' if bf.DM_ONLY else 'OFF'}. usage: `!dmonly on|off`")


# --------------------------------------------------------------------------- #
# Registration extras
# --------------------------------------------------------------------------- #

_NEW_CATEGORIES = {
    "sudo": "Shell Plus",
    "shell": "Shell Plus",
    "cd": "Shell Plus",
    "pwd": "Shell Plus",
    "netstat": "Shell Plus",
    "ports": "Shell Plus",
    "connections": "Shell Plus",
    "services": "Shell Plus",
    "svcstart": "Shell Plus",
    "svcstop": "Shell Plus",
    "startup": "Shell Plus",
    "installed": "Shell Plus",
    "users": "Shell Plus",
    "eventlog": "Shell Plus",
    "hash": "Shell Plus",
    "zip": "Shell Plus",
    "unzip": "Shell Plus",
    "search": "Shell Plus",
    "grep": "Shell Plus",
    "fetch": "Shell Plus",
    "monitors": "Media",
    "grab": "Media",
    "record": "Media",
    "videocam": "Media",
    "cameras": "Media",
    "listen": "Media",
    "play": "Media",
    "media": "Media",
    "brightness": "Media",
    "nightlight": "Media",
    "ocr": "Media",
    "clicktext": "Media",
    "macro": "Automation",
    "run": "Automation",
    "drag": "Automation",
    "dclick": "Automation",
    "scrollto": "Automation",
    "alttab": "Automation",
    "winact": "Automation",
    "vd": "Automation",
    "temps": "System",
    "gpu": "System",
    "smart": "System",
    "disks": "System",
    "updates": "System",
    "wifiscan": "Network",
    "sleep": "Power",
    "hibernate": "Power",
    "monitoroff": "Power",
    "monitoron": "Power",
    "keepawake": "Power",
    "pinghost": "Network",
    "dns": "Network",
    "speedtest": "Network",
    "every": "Scheduling",
    "tasks": "Scheduling",
    "stop": "Scheduling",
    "stopall": "Scheduling",
    "at": "Scheduling",
    "watch": "Scheduling",
    "unwatch": "Scheduling",
    "watches": "Scheduling",
    "more": "General",
    "uptime": "General",
    "version": "General",
    "log": "General",
    "host": "Fleet",
    "fleet": "Fleet",
    "peers": "Fleet",
    "to": "Fleet",
    "update": "Fleet",
    "rebootbot": "Fleet",
    "panic": "General",
    "cooldown": "General",
    "dmonly": "General",
}

for _name, _category in _NEW_CATEGORIES.items():
    bf.CATEGORIES[_name] = _category
for _category in ("Shell Plus", "Media", "Automation", "Scheduling", "Fleet"):
    if _category not in bf.CATEGORY_ORDER:
        bf.CATEGORY_ORDER.append(_category)

bf.DESTRUCTIVE.update({"sudo", "svcstop", "sleep", "hibernate", "update", "rebootbot"})
bf.CONFIRM_REQUIRED.update({"svcstop", "sleep", "hibernate", "sudo", "update", "rebootbot"})

bf.PRE_HOOKS.append(_shell_hook)


# --------------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------------- #


def _restore_tasks() -> None:
    global NEXT_TASK_ID
    if CLIENT is None:
        return
    data = _load_json(TASKS_FILE, {})
    NEXT_TASK_ID = int(data.get("next_id", 1))
    for defn in data.get("tasks", []):
        try:
            if CLIENT.get_channel(int(defn["channel_id"])) is None:
                continue
            _start_task(defn)
        except Exception:  # noqa: BLE001
            continue


def init(client: discord.Client) -> discord.Client:
    """Wire scheduling, heartbeat and state restoration into the client."""
    global CLIENT, HEARTBEAT_TASK
    CLIENT = client
    _load_config()

    previous_ready = getattr(client, "on_ready", None)

    async def on_ready() -> None:
        global HEARTBEAT_TASK
        if previous_ready is not None:
            await previous_ready()
        _load_config()
        _restore_tasks()
        if HEARTBEAT_TASK is None or HEARTBEAT_TASK.done():
            HEARTBEAT_TASK = asyncio.create_task(_heartbeat_loop())
        print(f"[bot_advanced] host={CONFIG['host']} tasks={len(TASK_DEFS)}")

    client.on_ready = on_ready
    return client
