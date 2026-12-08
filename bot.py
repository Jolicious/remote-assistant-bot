import bootstrap

bootstrap.ensure_requirements()

import discord
import pyautogui
import datetime
import os
import cv2
import asyncio
import pygetwindow as gw
import subprocess
import platform

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
if not TOKEN:
    _token_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token.txt")
    if os.path.isfile(_token_path):
        with open(_token_path, encoding="utf-8") as _fh:
            TOKEN = _fh.read().strip()
if not TOKEN:
    raise SystemExit("No Discord token: set DISCORD_TOKEN or create token.txt next to bot.py")

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

@client.event
async def on_ready():
    print(f'Logged in as {client.user.name}')

@client.event
async def on_message(message):
    if message.author == client.user:
        return

    now = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')

    if message.content.lower() == '!screenshot':
        filename = f"screenshot_{now}.png"

        screenshot = pyautogui.screenshot()
        screenshot.save(filename)

        await message.channel.send(file=discord.File(filename))
        os.system(fr'del /f /q "{filename}"')

    elif message.content.lower() == '!osinfo':
        try :
            os_info = platform.uname()
            info_message = (
                f"**Operating System Information:**\n"
                f"System: {os_info.system}\n"
                f"Node Name: {os_info.node}\n"
                f"Release: {os_info.release}\n"
                f"Version: {os_info.version}\n"
                f"Machine: {os_info.machine}\n"
                f"Processor: {os_info.processor}"
            )
            await message.channel.send(info_message)
        except Exception as e:
            await message.channel.send(f"Error retrieving OS information: {e}")

    elif message.content.lower() == '!photo':
        photo = f"photo_{now}.png"

        cam = cv2.VideoCapture(0)
        ret, frame = cam.read()
        if ret:
            cv2.imwrite(photo, frame)
            await message.channel.send(file=discord.File(photo))
            os.system(fr'del /f /q "{photo}"')
        else:
            await message.channel.send("Failed to take photo.")
        cam.release()

    elif message.content.lower() == '!activewindow':
        try:
            active_window = gw.getActiveWindow()
            if active_window:
                await message.channel.send(f"🪟 Active window: **{active_window.title}**")
            else:
                await message.channel.send("No active window detected.")
        except Exception as e:
            await message.channel.send(f"Error: {e}")

    elif message.content.lower() == '!lock':
        try:
            subprocess.run("rundll32.exe user32.dll,LockWorkStation", shell=True)
            await message.channel.send("🔒 Screen locked.")
        except Exception as e:
            await message.channel.send(f"Failed to lock screen: {e}")

    elif message.content.lower() == "!help":
        help_message = """
**🛡️ Remote Assistant Bot Commands:**

📸 `!screenshot` – Take a screenshot of your desktop.

🤳 `!photo` – Capture a photo from your webcam.

🪟 `!activewindow` – Show the title of the currently active window.

🔒 `!lock` – Lock your Windows screen remotely.

🖥️ `!osinfo` – Get information about your operating system.

❓ `!help` – Show this help message.
"""
        await message.channel.send(help_message)

import bot_features
import bot_advanced
import bot_location

bot_features.attach(client)
bot_advanced.init(client)

client.run(TOKEN)