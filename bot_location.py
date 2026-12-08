"""Device location commands for the remote-assistant bot.

Registers !location into the shared bot_features registry, so help,
confirmations and audit logging apply automatically.

Wiring in bot.py (with the other imports, before client.run):

    import bot_location

Modes:
    !location        auto: Wi-Fi BSSID lookup -> Windows geolocator -> IP
    !location wifi   Wi-Fi scan only (BeaconDB, sends BSSIDs to a public API)
    !location win    Windows Location API only (needs location permission)
    !location ip     Public-IP city-level only
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.parse
import urllib.request

import bot_features as bf

BEACONDB_URL = "https://api.beacondb.net/v1/geolocate"
IPINFO_URL = "https://ipinfo.io/json"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
USER_AGENT = "remote-assistant-bot/2.0"


def _http_json(url: str, payload: dict | None = None, timeout: int = 10) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
        method="POST" if data else "GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


# --------------------------------------------------------------------------- #
# Wi-Fi BSSID lookup
# --------------------------------------------------------------------------- #


def _wifi_points() -> list[dict]:
    code, out = bf._run_shell("netsh wlan show networks mode=bssid", timeout=20)
    points: list[dict] = []
    current: str | None = None
    for line in out.splitlines():
        mac = re.search(r"BSSID\s+\d+\s*:\s*([0-9a-fA-F:-]{17})", line)
        if mac:
            current = mac.group(1).replace("-", ":").lower()
            continue
        signal = re.search(r"Signal\s*:\s*(\d+)%", line)
        if signal and current:
            pct = int(signal.group(1))
            points.append({"macAddress": current, "signalStrength": int(pct / 2 - 100)})
            current = None
    return points[:25]


def _wifi_lookup() -> dict | None:
    points = _wifi_points()
    if not points:
        return None
    try:
        data = _http_json(BEACONDB_URL, {"considerIp": False, "wifiAccessPoints": points})
    except Exception:  # noqa: BLE001 - network/API failures fall through
        return None
    location = data.get("location") or {}
    lat, lon = location.get("lat"), location.get("lng")
    if lat is None or lon is None:
        return None
    return {
        "lat": float(lat),
        "lon": float(lon),
        "accuracy": data.get("accuracy"),
        "source": f"Wi-Fi scan ({len(points)} APs)",
    }


# --------------------------------------------------------------------------- #
# Windows Location API
# --------------------------------------------------------------------------- #

_WIN_LOCATOR_SCRIPT = r"""
try {
  [Windows.Devices.Geolocation.Geolocator,Windows.Devices.Geolocation,ContentType=WindowsRuntime] | Out-Null
  $loc = New-Object Windows.Devices.Geolocation.Geolocator
  $loc.DesiredAccuracyInMeters = 50
  $op = $loc.GetGeopositionAsync()
  $sw = [Diagnostics.Stopwatch]::StartNew()
  while ($op.Status -eq 0 -and $sw.Elapsed.TotalSeconds -lt 8) { Start-Sleep -Milliseconds 200 }
  if ($op.Status -ne 1) { 'UNAVAILABLE'; exit }
  $r = $op.GetResults()
  "$($r.Coordinate.Point.Position.Latitude)|$($r.Coordinate.Point.Position.Longitude)|$($r.Coordinate.Accuracy)"
} catch { "ERROR: $($_.Exception.Message)" }
"""


def _win_lookup() -> dict | None:
    code, out = bf._run_ps(_WIN_LOCATOR_SCRIPT, timeout=30)
    match = re.search(r"(-?\d+\.\d+)\|(-?\d+\.\d+)\|([\d.]+)", out)
    if not match:
        return None
    return {
        "lat": float(match.group(1)),
        "lon": float(match.group(2)),
        "accuracy": float(match.group(3)),
        "source": "Windows Location API",
    }


# --------------------------------------------------------------------------- #
# Public-IP fallback
# --------------------------------------------------------------------------- #


def _ip_lookup() -> dict | None:
    try:
        data = _http_json(IPINFO_URL)
    except Exception:  # noqa: BLE001
        return None
    loc = str(data.get("loc") or "")
    if "," not in loc:
        return None
    lat_s, lon_s = loc.split(",", 1)
    try:
        lat, lon = float(lat_s), float(lon_s)
    except ValueError:
        return None
    place = ", ".join(part for part in (data.get("city"), data.get("region"), data.get("country")) if part)
    return {
        "lat": lat,
        "lon": lon,
        "accuracy": None,
        "source": f"Public IP ({data.get('ip', '?')}, city-level)",
        "address": place or None,
    }


def _reverse(lat: float, lon: float) -> str | None:
    params = urllib.parse.urlencode({"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 18})
    try:
        data = _http_json(f"{NOMINATIM_URL}?{params}")
    except Exception:  # noqa: BLE001
        return None
    return data.get("display_name")


# --------------------------------------------------------------------------- #
# Command
# --------------------------------------------------------------------------- #


def _format(result: dict) -> str:
    lat, lon = result["lat"], result["lon"]
    accuracy = result.get("accuracy")
    accuracy_text = f" ±{accuracy:.0f} m" if isinstance(accuracy, (int, float)) else " (approximate)"
    lines = [f"📍 **{lat:.6f}, {lon:.6f}**{accuracy_text}", f"Source: {result['source']}"]
    address = result.get("address")
    if address:
        lines.append(f"Near: {address}")
    google = f"https://www.google.com/maps?q={lat:.6f},{lon:.6f}"
    osm = f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}#map=17/{lat:.6f}/{lon:.6f}"
    lines.append(f"Google Maps: {google}")
    lines.append(f"OpenStreetMap: {osm}")
    return "\n".join(lines)


@bf.command(
    "location",
    usage="[wifi|win|ip]",
    help="Estimate this device's location (Wi-Fi/Windows/IP).",
    aliases=("loc",),
)
async def cmd_location(message, args, raw):
    mode = (args[0].lower() if args else "auto")
    if mode not in ("auto", "wifi", "win", "ip"):
        await message.channel.send("usage: `!location [wifi|win|ip]`")
        return

    attempts: list[str] = []
    result: dict | None = None

    if mode in ("auto", "wifi"):
        result = await asyncio.to_thread(_wifi_lookup)
        attempts.append("wifi ok" if result else "wifi failed")

    if result is None and mode in ("auto", "win"):
        result = await asyncio.to_thread(_win_lookup)
        attempts.append("windows ok" if result else "windows failed")

    if result is None:
        result = await asyncio.to_thread(_ip_lookup)
        attempts.append("ip ok" if result else "ip failed")

    if result is None:
        await message.channel.send(
            "Location unavailable (" + ", ".join(attempts) + ").\n"
            "Enable Settings → Privacy → Location and allow desktop apps, "
            "or check that Wi-Fi is on."
        )
        return

    if not result.get("address"):
        address = await asyncio.to_thread(_reverse, result["lat"], result["lon"])
        if address:
            result["address"] = address

    await bf._send_output(message, _format(result), code=False)


bf.CATEGORIES["location"] = "Network"
