"""Extra Discord commands for bot.py — kept in a separate module.

Setup — add these two lines to bot.py, directly above ``client.run(TOKEN)``::

    import bot_features
    bot_features.attach(client)

Dependencies already used by bot.py: discord.py, pyautogui, pygetwindow.
Optional extras: psutil (processes / sysinfo / battery), pyperclip (clipboard).
Install with:  pip install psutil pyperclip

Security note: this module adds remote shell execution. Run the bot in a
private channel and set ``bot_features.ALLOWED_USER_IDS = {<your id>}`` so
only your account can drive it.
"""

from __future__ import annotations

import asyncio
import ctypes
import datetime
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import discord

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

PREFIX = "!"
MAX_MSG = 1900          # Discord hard limit is 2000
MAX_CHUNKS = 6          # cap for huge command output
MAX_UPLOAD = 8 * 1024 * 1024
CMD_TIMEOUT = 60        # seconds

# Empty set = every user in the channel may run commands (matches bot.py).
# Fill with your Discord user id to lock the bot down to yourself.
ALLOWED_USER_IDS: set[int] = set()

# Commands that can destroy data or expose files. Still allowed when
# ALLOWED_USER_IDS is empty, but flagged in !features output.
DESTRUCTIVE: set[str] = {"shutdown", "restart", "cancel", "kill", "download"}

# Grouping used by the !help menu.
CATEGORY_ORDER = [
    "Shell",
    "Input",
    "Clipboard",
    "Files",
    "System",
    "Network",
    "Windows",
    "Notifications",
    "Power",
    "General",
]

CATEGORIES: dict[str, str] = {
    "cmd": "Shell",
    "ps": "Shell",
    "type": "Input",
    "key": "Input",
    "mouse": "Input",
    "clip": "Clipboard",
    "clipset": "Clipboard",
    "ls": "Files",
    "download": "Files",
    "upload": "Files",
    "processes": "System",
    "kill": "System",
    "sysinfo": "System",
    "battery": "System",
    "elevated": "System",
    "env": "System",
    "ip": "Network",
    "wifi": "Network",
    "wifipass": "Network",
    "windows": "Windows",
    "focus": "Windows",
    "open": "Windows",
    "volume": "Windows",
    "notify": "Notifications",
    "say": "Notifications",
    "shutdown": "Power",
    "restart": "Power",
    "cancel": "Power",
    "features": "General",
    "help": "General",
}

# Commands that still live in bot.py, shown first in !help.
CORE_COMMANDS = [
    ("screenshot", "", "Screenshot desktop."),
    ("photo", "", "Webcam photo."),
    ("activewindow", "", "Active window title."),
    ("lock", "", "Lock screen."),
    ("osinfo", "", "OS information."),
]

# --------------------------------------------------------------------------- #
# Runtime state / safety controls
# --------------------------------------------------------------------------- #

PANIC = False                 # blocks every command except !panic off
DM_ONLY = False               # ignore guild channels
COOLDOWN_SECONDS = 0.8        # per-user throttle; 0 disables
AUDIT_PATH = Path(__file__).with_name("bot_audit.log")

# Commands that need a reaction confirmation before executing.
CONFIRM_REQUIRED: set[str] = {"shutdown", "restart", "kill", "download"}

# Extra pre-dispatch hooks (message) -> consumed?
PRE_HOOKS: list[Callable[[discord.Message], Awaitable[bool]]] = []

_last_cmd: dict[int, float] = {}


def _audit(message: discord.Message, name: str, raw: str, status: str = "ok") -> None:
    try:
        stamp = datetime.datetime.now().isoformat(timespec="seconds")
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} | {message.author} ({getattr(message.author, 'id', '?')}) | {name} | {raw[:200]!r} | {status}\n")
    except OSError:
        pass


async def _ask_confirm(message: discord.Message, name: str, content: str) -> bool:
    prompt = await message.channel.send(
        f"⚠️ `{content[:90]}` — react ✅ within 30s to run, ❌ to cancel."
    )
    for emoji in ("✅", "❌"):
        try:
            await prompt.add_reaction(emoji)
        except discord.HTTPException:
            return False

    def check(reaction: discord.Reaction, user: discord.User) -> bool:
        return (
            reaction.message.id == prompt.id
            and user.id == message.author.id
            and str(reaction.emoji) in ("✅", "❌")
        )

    try:
        reaction, _ = await message.client.wait_for("reaction_add", timeout=30, check=check)
    except asyncio.TimeoutError:
        await message.channel.send("⌛ Confirmation timed out — cancelled.")
        return False
    return str(reaction.emoji) == "✅"


COMMANDS: dict[str, "Command"] = {}
ALIASES: dict[str, str] = {}


@dataclass(frozen=True)
class Command:
    func: Callable[[discord.Message, list[str], str], Awaitable[None]]
    usage: str = ""
    help: str = ""
    aliases: tuple[str, ...] = field(default_factory=tuple)


def command(name: str, usage: str = "", help: str = "", aliases: tuple[str, ...] = ()):
    """Register a command function."""

    def wrapper(func):
        COMMANDS[name] = Command(func=func, usage=usage, help=help, aliases=aliases)
        for alias in aliases:
            ALIASES[alias] = name
        return func

    return wrapper


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _decode(data: bytes) -> str:
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        encoding = "mbcs" if os.name == "nt" else "latin-1"
        return data.decode(encoding, errors="replace")


def _run_shell(command: str, timeout: int = CMD_TIMEOUT) -> tuple[int, str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            timeout=timeout,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired:
        return -1, f"[timed out after {timeout}s]"
    except Exception as exc:  # noqa: BLE001 - surfaced to Discord
        return -1, f"[error] {exc}"
    return proc.returncode, _decode(proc.stdout + proc.stderr)


def _run_ps(script: str, timeout: int = CMD_TIMEOUT, detach: bool = False) -> tuple[int, str]:
    exe = shutil.which("powershell") or "powershell"
    cmd = [
        exe,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        script,
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if detach:
        subprocess.Popen(cmd, creationflags=flags)
        return 0, ""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=flags)
    except subprocess.TimeoutExpired:
        return -1, f"[timed out after {timeout}s]"
    except Exception as exc:  # noqa: BLE001
        return -1, f"[error] {exc}"
    return proc.returncode, _decode(proc.stdout + proc.stderr)


async def _send_output(message: discord.Message, text: str, code: bool = True) -> None:
    text = (text or "").rstrip() or "(no output)"
    size = MAX_MSG - 20
    chunks = [text[i : i + size] for i in range(0, len(text), size)][:MAX_CHUNKS]
    for index, chunk in enumerate(chunks):
        body = f"```\n{chunk}\n```" if code else chunk
        await message.channel.send(body)
        if index < len(chunks) - 1:
            await asyncio.sleep(0.25)


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _is_admin() -> bool:
    if os.name != "nt":
        return os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- #
# Shell / execution
# --------------------------------------------------------------------------- #


@command("cmd", usage="<command>", help="Run a shell command (cmd.exe).", aliases=("shell", "sh"))
async def cmd_shell(message: discord.Message, args: list[str], raw: str) -> None:
    if not raw.strip():
        await message.channel.send("usage: `!cmd <command>`")
        return
    code, out = await asyncio.to_thread(_run_shell, raw)
    if code not in (0, -1):
        out = f"{out}\n[exit {code}]" if out else f"[exit {code}]"
    await _send_output(message, out)


@command("ps", usage="<script>", help="Run PowerShell.", aliases=("powershell", "pwsh"))
async def cmd_powershell(message: discord.Message, args: list[str], raw: str) -> None:
    if not raw.strip():
        await message.channel.send("usage: `!ps <script>`")
        return
    code, out = await asyncio.to_thread(_run_ps, raw)
    if code not in (0, -1):
        out = f"{out}\n[exit {code}]" if out else f"[exit {code}]"
    await _send_output(message, out)


@command("type", usage="<text>", help="Type text into the focused window.")
async def cmd_type(message: discord.Message, args: list[str], raw: str) -> None:
    if not raw:
        await message.channel.send("usage: `!type <text>`")
        return
    await asyncio.to_thread(_type_text, raw)
    await message.channel.send(f"⌨️ Typed {len(raw)} chars.")


def _type_text(text: str) -> None:
    import pyautogui

    if text.isascii():
        pyautogui.write(text, interval=0.01)
        return
    import pyperclip

    pyperclip.copy(text)
    pyautogui.hotkey("ctrl", "v")


@command("key", usage="<ctrl+s | enter>", help="Press a key or hotkey combination.")
async def cmd_key(message: discord.Message, args: list[str], raw: str) -> None:
    spec = raw.strip()
    if not spec:
        await message.channel.send("usage: `!key ctrl+s` or `!key enter`")
        return
    await asyncio.to_thread(_press_keys, spec)
    await message.channel.send(f"🎹 Pressed `{spec}`.")


def _press_keys(spec: str) -> None:
    import pyautogui

    keys = [k.strip().lower() for k in re.split(r"[+\s]+", spec) if k.strip()]
    if not keys:
        raise ValueError("no keys given")
    if len(keys) == 1:
        pyautogui.press(keys[0])
    else:
        pyautogui.hotkey(*keys)


@command("mouse", usage="pos | move X Y | click [l|r|m] | scroll N", help="Control the mouse.")
async def cmd_mouse(message: discord.Message, args: list[str], raw: str) -> None:
    import pyautogui

    if not args:
        await message.channel.send("usage: `!mouse pos|move X Y|click [left|right|middle]|scroll N`")
        return
    action = args[0].lower()
    if action == "pos":
        pos = pyautogui.position()
        await message.channel.send(f"🖱️ Mouse at **{pos.x}, {pos.y}**.")
    elif action == "move" and len(args) >= 3:
        x, y = int(args[1]), int(args[2])
        await asyncio.to_thread(pyautogui.moveTo, x, y, 0.2)
        await message.channel.send(f"🖱️ Moved to **{x}, {y}**.")
    elif action == "click":
        button = {"l": "left", "r": "right", "m": "middle"}.get(
            args[1].lower() if len(args) > 1 else "left", "left"
        )
        await asyncio.to_thread(pyautogui.click, button=button)
        await message.channel.send(f"🖱️ {button} click.")
    elif action == "scroll":
        amount = int(args[1]) if len(args) > 1 else 3
        await asyncio.to_thread(pyautogui.scroll, amount)
        await message.channel.send(f"🖱️ Scrolled {amount}.")
    else:
        await message.channel.send("usage: `!mouse pos|move X Y|click [left|right|middle]|scroll N`")


@command("clip", help="Read the clipboard.", aliases=("paste",))
async def cmd_clip(message: discord.Message, args: list[str], raw: str) -> None:
    import pyperclip

    try:
        text = pyperclip.paste()
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Clipboard unavailable: {exc}")
        return
    await _send_output(message, text or "(clipboard empty)", code=False)


@command("clipset", usage="<text>", help="Write text to the clipboard.", aliases=("copy",))
async def cmd_clipset(message: discord.Message, args: list[str], raw: str) -> None:
    import pyperclip

    if not raw:
        await message.channel.send("usage: `!clipset <text>`")
        return
    pyperclip.copy(raw)
    await message.channel.send("📋 Clipboard updated.")


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #


@command("ls", usage="[path]", help="List a directory.")
async def cmd_ls(message: discord.Message, args: list[str], raw: str) -> None:
    target = Path(raw.strip().strip('"') or ".")
    if not target.exists():
        await message.channel.send(f"Not found: `{target}`")
        return
    if target.is_file():
        await message.channel.send(f"`{target}` — {_human_size(target.stat().st_size)}")
        return
    rows: list[str] = [f"{target.resolve()}", ""]
    try:
        entries = sorted(target.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))[:80]
    except Exception as exc:  # noqa: BLE001
        await message.channel.send(f"Cannot list: {exc}")
        return
    for entry in entries:
        try:
            if entry.is_dir():
                rows.append(f"[DIR]  {entry.name}")
            else:
                rows.append(f"{_human_size(entry.stat().st_size):>9}  {entry.name}")
        except OSError:
            rows.append(f"{'?':>9}  {entry.name}")
    await _send_output(message, "\n".join(rows))


def _human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.1f}{unit}" if unit != "B" else f"{int(num)}B"
        num /= 1024
    return f"{num:.1f}TB"


@command("download", usage="<path>", help="Send a file from this PC to Discord.")
async def cmd_download(message: discord.Message, args: list[str], raw: str) -> None:
    target = Path(raw.strip().strip('"'))
    if not raw.strip():
        await message.channel.send("usage: `!download <path>`")
        return
    if not target.is_file():
        await message.channel.send(f"Not a file: `{target}`")
        return
    size = target.stat().st_size
    if size > MAX_UPLOAD:
        await message.channel.send(f"File too big: {_human_size(size)} (limit {_human_size(MAX_UPLOAD)}).")
        return
    await message.channel.send(file=discord.File(str(target)))


@command("upload", usage="[dir]", help="Save attachments from the same message to disk.")
async def cmd_upload(message: discord.Message, args: list[str], raw: str) -> None:
    if not message.attachments:
        await message.channel.send("Usage: attach file(s) and send with `!upload [dest dir]`.")
        return
    dest = Path(raw.strip().strip('"') or ".")
    dest.mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    for attachment in message.attachments:
        if attachment.size > MAX_UPLOAD:
            saved.append(f"skipped {attachment.filename} (too big)")
            continue
        name = os.path.basename(attachment.filename) or "upload.bin"
        path = dest / name
        await attachment.save(path)
        saved.append(f"{path} ({_human_size(attachment.size)})")
    await message.channel.send("📥 Saved:\n" + "\n".join(f"`{line}`" for line in saved))


# --------------------------------------------------------------------------- #
# Processes / system
# --------------------------------------------------------------------------- #


@command("processes", usage="[n]", help="Top processes by memory.", aliases=("pslist",))
async def cmd_processes(message: discord.Message, args: list[str], raw: str) -> None:
    limit = int(args[0]) if args and args[0].isdigit() else 15
    try:
        import psutil
    except ImportError:
        code, out = await asyncio.to_thread(_run_shell, "tasklist")
        await _send_output(message, out)
        return

    def collect() -> str:
        rows = ["{:>7} {:>10} {:>6}  {}".format("PID", "MEM", "CPU%", "NAME")]
        procs = []
        for proc in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
            try:
                mem = proc.info["memory_info"].rss if proc.info["memory_info"] else 0
                procs.append((mem, proc.info["pid"], proc.info["name"], proc.info["cpu_percent"] or 0))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        procs.sort(reverse=True)
        for mem, pid, name, cpu in procs[:limit]:
            rows.append(f"{pid:>7} {_human_size(mem):>10} {cpu:>6.1f}  {name}")
        return "\n".join(rows)

    await _send_output(message, await asyncio.to_thread(collect))


@command("kill", usage="<pid|name>", help="Terminate a process by PID or image name.")
async def cmd_kill(message: discord.Message, args: list[str], raw: str) -> None:
    target = raw.strip()
    if not target:
        await message.channel.send("usage: `!kill <pid|name>`")
        return
    try:
        import psutil
    except ImportError:
        await message.channel.send("psutil missing: `pip install psutil`")
        return

    killed: list[str] = []
    if target.isdigit():
        try:
            proc = psutil.Process(int(target))
            proc.terminate()
            killed.append(f"{proc.pid} {proc.name()}")
        except Exception as exc:  # noqa: BLE001
            await message.channel.send(f"Failed: {exc}")
            return
    else:
        needle = target.lower().removesuffix(".exe")
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                name = (proc.info["name"] or "").lower().removesuffix(".exe")
                if name == needle:
                    proc.terminate()
                    killed.append(f"{proc.info['pid']} {proc.info['name']}")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    if killed:
        await message.channel.send("🔪 Terminated:\n" + "\n".join(f"`{k}`" for k in killed[:20]))
    else:
        await message.channel.send(f"No process matched `{target}`.")


@command("sysinfo", help="CPU, RAM and disk usage.", aliases=("health",))
async def cmd_sysinfo(message: discord.Message, args: list[str], raw: str) -> None:
    try:
        import psutil
    except ImportError:
        await message.channel.send("psutil missing: `pip install psutil`")
        return

    def collect() -> str:
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(os.path.abspath(os.sep))
        boot = __import__("datetime").datetime.fromtimestamp(psutil.boot_time())
        uptime = __import__("datetime").datetime.now() - boot
        cpu = psutil.cpu_percent(interval=0.5)
        return "\n".join(
            [
                f"CPU:    {psutil.cpu_count(logical=True)} logical, {cpu:.1f}% used",
                f"RAM:    {_human_size(vm.used)} / {_human_size(vm.total)} ({vm.percent:.1f}%)",
                f"Disk:   {_human_size(disk.used)} / {_human_size(disk.total)} ({disk.percent:.1f}%)",
                f"Uptime: {str(uptime).split('.')[0]}",
                f"Admin:  {_is_admin()}",
            ]
        )

    await _send_output(message, await asyncio.to_thread(collect), code=False)


@command("battery", help="Battery charge and power state.")
async def cmd_battery(message: discord.Message, args: list[str], raw: str) -> None:
    try:
        import psutil
    except ImportError:
        await message.channel.send("psutil missing: `pip install psutil`")
        return
    battery = psutil.sensors_battery()
    if battery is None:
        await message.channel.send("No battery detected (desktop?).")
        return
    state = "charging" if battery.power_plugged else "on battery"
    await message.channel.send(f"🔋 **{battery.percent:.0f}%** — {state}.")


@command("ip", help="Local and public IP addresses.")
async def cmd_ip(message: discord.Message, args: list[str], raw: str) -> None:
    def collect() -> str:
        locals_: set[str] = set()
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None):
                locals_.add(str(info[4][0]))
        except Exception:  # noqa: BLE001
            locals_.add("unavailable")
        public = "unavailable"
        try:
            import urllib.request

            with urllib.request.urlopen("https://api.ipify.org", timeout=5) as resp:
                public = resp.read().decode().strip()
        except Exception as exc:  # noqa: BLE001
            public = f"unavailable ({exc})"
        local_list = ", ".join(sorted(locals_))
        return f"Local:  {local_list}\nPublic: {public}"

    await _send_output(message, await asyncio.to_thread(collect), code=False)


@command("wifi", help="List saved Wi-Fi profiles.")
async def cmd_wifi(message: discord.Message, args: list[str], raw: str) -> None:
    code, out = await asyncio.to_thread(_run_shell, "netsh wlan show profiles")
    await _send_output(message, out)


@command("wifipass", usage="<profile>", help="Show a saved Wi-Fi password.")
async def cmd_wifipass(message: discord.Message, args: list[str], raw: str) -> None:
    name = raw.strip().strip('"')
    if not name:
        await message.channel.send("usage: `!wifipass <profile name>`")
        return
    code, out = await asyncio.to_thread(_run_shell, f'netsh wlan show profile name="{name}" key=clear')
    match = re.search(r"(?:Key Content|Contenido de la clave|Schl\u00fcsselinhalt)\s*:\s*(.+)", out)
    if match:
        await message.channel.send(f"🔑 **{name}**: `{match.group(1).strip()}`")
    else:
        await _send_output(message, out)


@command("elevated", help="Check whether the bot runs as administrator.", aliases=("admin",))
async def cmd_elevated(message: discord.Message, args: list[str], raw: str) -> None:
    await message.channel.send(f"Admin privileges: **{_is_admin()}**")


@command("env", usage="[filter]", help="Show environment variables (secrets redacted).")
async def cmd_env(message: discord.Message, args: list[str], raw: str) -> None:
    needle = raw.strip().lower()
    secret_key = re.compile(r"(KEY|TOKEN|SECRET|PASS|CRED|AUTH)", re.IGNORECASE)
    rows = []
    for key, value in sorted(os.environ.items()):
        if needle and needle not in key.lower() and needle not in value.lower():
            continue
        rows.append(f"{key}={'***' if secret_key.search(key) else value}")
    await _send_output(message, "\n".join(rows) or "(nothing matched)")


# --------------------------------------------------------------------------- #
# Windows / UI
# --------------------------------------------------------------------------- #


@command("windows", help="List open window titles.", aliases=("win",))
async def cmd_windows(message: discord.Message, args: list[str], raw: str) -> None:
    import pygetwindow as gw

    titles = [t for t in gw.getAllTitles() if t.strip()]
    if not titles:
        await message.channel.send("No visible windows.")
        return
    await _send_output(message, "\n".join(f"- {t}" for t in titles))


@command("focus", usage="<title fragment>", help="Focus a window by title fragment.")
async def cmd_focus(message: discord.Message, args: list[str], raw: str) -> None:
    import pygetwindow as gw

    needle = raw.strip().lower()
    if not needle:
        await message.channel.send("usage: `!focus <title part>`")
        return
    for window in gw.getAllWindows():
        if needle in (window.title or "").lower():
            try:
                if window.isMinimized:
                    window.restore()
                window.activate()
                await message.channel.send(f"🪟 Focused **{window.title}**")
                return
            except Exception as exc:  # noqa: BLE001
                await message.channel.send(f"Found but could not focus: {exc}")
                return
    await message.channel.send(f"No window matching `{raw.strip()}`.")


@command("open", usage="<url|path>", help="Open a URL or file with the default app.")
async def cmd_open(message: discord.Message, args: list[str], raw: str) -> None:
    target = raw.strip()
    if not target:
        await message.channel.send("usage: `!open <url|path>`")
        return
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", target):
        target = str(Path(target).expanduser())
        if not Path(target).exists():
            await message.channel.send(f"Path not found: `{target}`")
            return
    os.startfile(target)  # noqa: S606 - intentional remote open
    await message.channel.send(f"🚀 Opened `{target}`")


@command("volume", usage="up|down|mute [n]", help="Change system volume.", aliases=("vol",))
async def cmd_volume(message: discord.Message, args: list[str], raw: str) -> None:
    import pyautogui

    action = (args[0].lower() if args else "up")
    count = int(args[1]) if len(args) > 1 and args[1].isdigit() else 2
    key = {"up": "volumeup", "down": "volumedown", "mute": "volumemute"}.get(action)
    if key is None:
        await message.channel.send("usage: `!volume up|down|mute [n]`")
        return
    presses = 1 if key == "volumemute" else max(1, min(count, 50))
    await asyncio.to_thread(pyautogui.press, key, presses)
    await message.channel.send(f"🔊 Volume {action}.")


# --------------------------------------------------------------------------- #
# Notifications / speech
# --------------------------------------------------------------------------- #


@command("notify", usage="<text>", help="Show a Windows balloon notification.")
async def cmd_notify(message: discord.Message, args: list[str], raw: str) -> None:
    text = raw.strip()
    if not text:
        await message.channel.send("usage: `!notify <text>`")
        return
    script = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "Add-Type -AssemblyName System.Drawing;"
        "$n = New-Object System.Windows.Forms.NotifyIcon;"
        "$n.Icon = [System.Drawing.SystemIcons]::Information;"
        "$n.Visible = $true;"
        f"$n.ShowBalloonTip(5000, 'Remote bot', {_ps_quote(text)}, 'Info');"
        "Start-Sleep -Seconds 6;"
        "$n.Dispose()"
    )
    await asyncio.to_thread(_run_ps, script, detach=True)
    await message.channel.send("🔔 Notification shown.")


@command("say", usage="<text>", help="Speak text out loud (Windows TTS).", aliases=("tts",))
async def cmd_say(message: discord.Message, args: list[str], raw: str) -> None:
    text = raw.strip()
    if not text:
        await message.channel.send("usage: `!say <text>`")
        return
    script = (
        "Add-Type -AssemblyName System.Speech;"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"$s.Speak({_ps_quote(text)})"
    )
    await asyncio.to_thread(_run_ps, script, detach=True)
    await message.channel.send("🗣️ Speaking.")


# --------------------------------------------------------------------------- #
# Power
# --------------------------------------------------------------------------- #


@command("shutdown", usage="[seconds]", help="Schedule a shutdown (default 60s).")
async def cmd_shutdown(message: discord.Message, args: list[str], raw: str) -> None:
    delay = int(args[0]) if args and args[0].isdigit() else 60
    await asyncio.to_thread(_run_shell, f"shutdown /s /t {delay}")
    await message.channel.send(f"⏻ Shutdown in {delay}s. Use `!cancel` to abort.")


@command("restart", usage="[seconds]", help="Schedule a restart (default 60s).", aliases=("reboot",))
async def cmd_restart(message: discord.Message, args: list[str], raw: str) -> None:
    delay = int(args[0]) if args and args[0].isdigit() else 60
    await asyncio.to_thread(_run_shell, f"shutdown /r /t {delay}")
    await message.channel.send(f"🔄 Restart in {delay}s. Use `!cancel` to abort.")


@command("cancel", help="Cancel a pending shutdown/restart.", aliases=("abort",))
async def cmd_cancel(message: discord.Message, args: list[str], raw: str) -> None:
    code, out = await asyncio.to_thread(_run_shell, "shutdown /a")
    await message.channel.send("✅ Pending shutdown cancelled." if code == 0 else f"Nothing to cancel. {out}".strip())


# --------------------------------------------------------------------------- #
# Help
# --------------------------------------------------------------------------- #


@command("features", help="List commands added by bot_features.py.", aliases=("cmds", "fhelp"))
async def cmd_features(message: discord.Message, args: list[str], raw: str) -> None:
    lines = ["**🧰 Extra commands (bot_features.py)**", ""]
    for name in sorted(COMMANDS):
        meta = COMMANDS[name]
        usage = f" {meta.usage}" if meta.usage else ""
        flags = " ⚠️" if name in DESTRUCTIVE else ""
        lines.append(f"`!{name}{usage}` — {meta.help}{flags}")
    lines.append("")
    lines.append("⚠️ = destructive / file-exposing")
    await _send_output(message, "\n".join(lines), code=False)


def _help_text() -> str:
    lines = ["**🛡️ Remote Assistant Bot**", "", "**Core**"]
    for name, usage, desc in CORE_COMMANDS:
        suffix = f" {usage}" if usage else ""
        lines.append(f"`!{name}{suffix}` — {desc}")

    grouped: dict[str, list[str]] = {}
    for name in sorted(COMMANDS):
        if name == "help":
            continue
        meta = COMMANDS[name]
        usage = f" {meta.usage}" if meta.usage else ""
        flags = " ⚠️" if name in DESTRUCTIVE else ""
        line = f"`!{name}{usage}` — {meta.help}{flags}"
        grouped.setdefault(CATEGORIES.get(name, "General"), []).append(line)

    for category in CATEGORY_ORDER:
        if category not in grouped:
            continue
        lines.append("")
        lines.append(f"**{category}**")
        lines.extend(grouped[category])
        grouped.pop(category)

    for category, items in grouped.items():
        lines.append("")
        lines.append(f"**{category}**")
        lines.extend(items)

    lines.append("")
    lines.append("⚠️ = destructive / file-exposing")
    return "\n".join(lines)


@command("help", help="Show every command, old and new.", aliases=("h", "commands"))
async def cmd_help(message: discord.Message, args: list[str], raw: str) -> None:
    await _send_output(message, _help_text(), code=False)


# --------------------------------------------------------------------------- #
# Dispatch / attach
# --------------------------------------------------------------------------- #


def _authorized(message: discord.Message) -> bool:
    return not ALLOWED_USER_IDS or message.author.id in ALLOWED_USER_IDS


async def handle(message: discord.Message) -> bool:
    """Run one extra command. Returns True when the message was consumed."""
    content = (message.content or "").strip()
    if not content or not _authorized(message):
        return False

    # Panic freezes everything except !panic off.
    if PANIC:
        if content.lower() == "!panic off":
            pass
        else:
            return True

    # DM-only mode: swallow guild traffic entirely.
    if DM_ONLY and getattr(message, "guild", None) is not None:
        return True

    # Pre-dispatch hooks (interactive shell mode lives here).
    for hook in list(PRE_HOOKS):
        try:
            if await hook(message):
                return True
        except Exception:  # noqa: BLE001 - a broken hook must not kill dispatch
            continue

    if not content.startswith(PREFIX):
        return False

    head, _, rest = content[1:].partition(" ")
    name = head.lower()
    if name not in COMMANDS:
        name = ALIASES.get(name, name)
    meta = COMMANDS.get(name)
    if meta is None:
        return False

    try:
        args = shlex.split(rest)
    except ValueError:
        args = rest.split()

    auto = bool(getattr(message, "auto", False))
    if not auto:
        now = time.monotonic()
        last = _last_cmd.get(message.author.id, 0.0)
        if COOLDOWN_SECONDS and now - last < COOLDOWN_SECONDS:
            return True
        _last_cmd[message.author.id] = now

    if name in CONFIRM_REQUIRED and not auto:
        try:
            approved = await _ask_confirm(message, name, content)
        except Exception:  # noqa: BLE001
            approved = False
        if not approved:
            _audit(message, name, rest, "denied")
            return True

    try:
        await meta.func(message, args, rest)
        _audit(message, name, rest, "ok")
    except Exception as exc:  # noqa: BLE001 - never crash the client
        _audit(message, name, rest, f"error: {exc}")
        await message.channel.send(f"`!{name}` failed: {exc}")
    return True


def attach(client: discord.Client) -> discord.Client:
    """Chain the extra commands onto an existing discord.Client."""
    previous_message = getattr(client, "on_message", None)
    previous_ready = getattr(client, "on_ready", None)

    async def on_message(message: discord.Message) -> None:
        if await handle(message):
            return
        if previous_message is not None:
            await previous_message(message)

    async def on_ready() -> None:
        if previous_ready is not None:
            await previous_ready()
        print(f"[bot_features] {len(COMMANDS)} extra commands loaded")
        if not ALLOWED_USER_IDS:
            print("[bot_features] WARNING: ALLOWED_USER_IDS empty - anyone in the channel can run shell commands")

    client.on_message = on_message
    client.on_ready = on_ready
    return client
