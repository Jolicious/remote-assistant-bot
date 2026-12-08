# Remote Assistant Bot

Discord-controlled helper for a single Windows machine you own. Includes
screenshots, webcam, shell/PowerShell, file transfer, clipboard, input
automation, screen recording, OCR, scheduling, fleet heartbeats and
device geolocation.

## Platform support

**Windows only.** The bot currently runs only on Windows 10/11. It depends on
Win32 APIs, PowerShell, WMI, `netsh`, `shutdown.exe` and Discord's Windows
session model, so Linux and macOS are not supported. A Linux port would need
replacement implementations for most of the system, media and automation
commands.

> This tool gives whoever can post in the bot's channel control of the host.
> Run it on hardware you own, in a private Discord server, and lock it down
> with `ALLOWED_USER_IDS` / DM-only mode before real use.

## Files

| File | Purpose |
| --- | --- |
| `bot.py` | Discord client, core commands, token loading |
| `bot_features.py` | Command registry, dispatch, confirmations, audit log, ~30 first-pack commands |
| `bot_advanced.py` | Second pack: shell+, media, automation, scheduling, fleet, maintenance |
| `bot_location.py` | `!location` (Windows Location API → Wi-Fi lookup → IP fallback) |
| `bootstrap.py` | Auto-installs missing packages from `requirements.txt` at startup |
| `requirements.txt` | Dependencies |

## Setup

```powershell
python -m pip install -r requirements.txt
```

Provide the bot token one of two ways:

- environment variable `DISCORD_TOKEN`, or
- a file named `token.txt` next to `bot.py` containing only the token.

`python bot.py` starts the bot. `bootstrap.py` installs anything missing on
first run, and re-installs extras such as `sounddevice` / `pytesseract` as
needed.

Optional: install [Tesseract](https://github.com/UB-Mannheim/tesseract/wiki)
for `!ocr` and `!clicktext`.

## Safety configuration

Edit the top of `bot_features.py`:

```python
ALLOWED_USER_IDS = {123456789012345678}  # your Discord user id
```

Other controls: `!dmonly on`, `!cooldown <seconds>`, `!panic` (freeze all
commands except `!panic off`). Destructive commands require a ✅ reaction
confirmation, and every executed command is appended to `bot_audit.log`.

## Commands

Send `!help` for the full, category-grouped list. Highlights:

- Core: `!screenshot`, `!photo`, `!activewindow`, `!lock`, `!osinfo`
- Shell: `!cmd`, `!ps`, `!sudo`, `!shell`, `!cd`
- Files: `!ls`, `!download`, `!upload`, `!fetch`, `!zip`, `!unzip`, `!search`, `!grep`
- System: `!sysinfo`, `!processes`, `!kill`, `!services`, `!startup`, `!installed`, `!eventlog`
- Media: `!grab`, `!record`, `!videocam`, `!listen`, `!ocr`, `!brightness`
- Input: `!type`, `!key`, `!mouse`, `!macro`, `!run`, `!winact`, `!vd`
- Scheduling: `!every`, `!at`, `!tasks`, `!watch`
- Fleet: `!host`, `!fleet`, `!peers`, `!to <host> ...`
- Location: `!location [wifi|win|ip]`
- Maintenance: `!version`, `!uptime`, `!log`, `!update`, `!rebootbot`

## Notes

- Windows only (see Platform support). Most commands use Win32 APIs, PowerShell,
  `netsh` and WMI.
- `!location win` falls back to public-IP geolocation when the Windows
  Location API is blocked or times out; the reply shows which source was used.
- Wi-Fi mode sends visible BSSIDs to the public BeaconDB API.
- Rotate the Discord token if it was ever shared or committed. This repo does
  not contain one.
