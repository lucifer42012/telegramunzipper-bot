"""Telegram bot: send it a .zip, get a streaming playlist link."""
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pyzipper  # reads normal and AES-encrypted zips
from aiohttp import web
from dotenv import load_dotenv
from telethon import TelegramClient, events

load_dotenv(Path(__file__).with_name(".env"))  # read settings from .env

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
# Optional: comma-separated user IDs allowed to use the bot (empty = everyone)
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_USERS", "").split(",") if x.strip()}

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".flv", ".wmv", ".3gp", ".ts"}
PORT = int(os.environ.get("PORT", "8080"))
BASE_URL = os.environ.get("BASE_URL", f"http://localhost:{PORT}").rstrip("/")
TTL_HOURS = int(os.environ.get("TTL_HOURS", "24"))
STORAGE = Path(os.environ.get("STORAGE_DIR") or ".")  # can be another drive
STREAMS = STORAGE / "streams"
STREAMS.mkdir(parents=True, exist_ok=True)
MAX_TOTAL = 4 * 1024 ** 3          # max unpacked size per job
job_lock = asyncio.Lock()          # one job at a time, to protect disk and RAM


def list_videos(archive: Path):
    with pyzipper.AESZipFile(archive) as zf:
        return [
            i for i in zf.infolist()
            if not i.is_dir()
            and not i.filename.startswith("__MACOSX/")
            and Path(i.filename).suffix.lower() in VIDEO_EXT
        ]


class PasswordError(Exception):
    pass


def extract_one(archive: Path, info, dest: Path, password: str):
    encrypted = bool(info.flag_bits & 0x1)
    if encrypted and not password:
        raise PasswordError
    try:
        with pyzipper.AESZipFile(archive) as zf:
            if encrypted:
                zf.setpassword(password.encode())
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
    except NotImplementedError:
        # Deflate64 etc. (common in large Windows zips): let 7-Zip handle it
        with open(dest, "wb") as out:
            subprocess.run(["7z", "e", "-so", "-spd", f"-p{password}", str(archive), "--", info.filename],
                           stdout=out, stdin=subprocess.DEVNULL, check=True)
    except RuntimeError:
        if encrypted:
            raise PasswordError
        raise


def make_streamable(src: Path, out: Path):
    """Convert to H.264/AAC MP4 with the index at the start."""
    info = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(src)]))
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    if video["codec_name"] == "h264" and video.get("pix_fmt") == "yuv420p":
        vargs = ["-c:v", "copy"]
    else:
        vargs = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                 "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    aargs = ["-c:a", "copy" if audio and audio["codec_name"] == "aac" else "aac"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                    *vargs, *aargs, "-movflags", "+faststart", str(out)], check=True)


PAGE = """<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Playlist</title>
<style>body{background:#111;color:#eee;font-family:sans-serif;max-width:800px;margin:auto;padding:8px}
video{width:100%}li{padding:8px;cursor:pointer}.on{color:#4af}a{color:#4af}</style>
<video id="v" controls autoplay playsinline controlslist="nodownload noremoteplayback" disablepictureinpicture disableremoteplayback></video><ol id="l"></ol>
<script>
const items=__ITEMS__;let i=0;
document.addEventListener("contextmenu",e=>e.preventDefault());
function play(n){i=n;v.src=items[n].file;v.play().catch(()=>{});
[...l.children].forEach((e,k)=>e.className=k==n?"on":"")}
items.forEach((x,k)=>{const e=document.createElement("li");e.textContent=x.name;e.onclick=()=>play(k);l.append(e)});
v.onended=()=>{if(i+1<items.length)play(i+1)};play(0);
</script>"""


def write_playlist(folder: Path, token: str, items):
    data = json.dumps(items).replace("<", "\\u003c")
    (folder / "index.html").write_text(PAGE.replace("__ITEMS__", data), encoding="utf-8")


async def handle(event):
    if ALLOWED and event.sender_id not in ALLOWED:
        return
    if not event.file or not (event.file.name or "").lower().endswith(".zip"):
        await event.reply("Send me a .zip of videos (password in the caption, if any).")
        return

    status = await event.reply("Queued...")
    async with job_lock:
        token = secrets.token_urlsafe(16)  # hard-to-guess link
        folder = STREAMS / token
        folder.mkdir()
        items = []
        try:
            with tempfile.TemporaryDirectory(dir=STORAGE) as tmp:
                archive = Path(tmp) / "input.zip"
                if shutil.disk_usage(tmp).free < event.file.size * 3:
                    await status.edit("Not enough disk space on the server.")
                    return
                await status.edit("Downloading...")
                await event.download_media(file=str(archive))
                videos = await asyncio.to_thread(list_videos, archive)
                if not videos:
                    await status.edit("No video files found in this zip.")
                    return
                if sum(v.file_size for v in videos) > MAX_TOTAL:
                    await status.edit("Unpacked size is over the limit.")
                    return
                videos.sort(key=lambda v: v.filename.lower())

                for n, info in enumerate(videos, 1):
                    name = Path(info.filename).name
                    await status.edit(f"Preparing {n}/{len(videos)}: {name}")
                    src = Path(tmp) / f"{n}{Path(name).suffix.lower()}"
                    await asyncio.to_thread(extract_one, archive, info, src, event.raw_text.strip())
                    try:
                        await asyncio.to_thread(make_streamable, src, folder / f"{n}.mp4")
                        items.append({"name": name, "file": f"{n}.mp4"})
                    except (subprocess.CalledProcessError, StopIteration, KeyError):
                        await event.reply(f"Could not convert, skipped: {name}")
                    src.unlink()

            if not items:
                await status.edit("None of the videos could be converted.")
                return
            write_playlist(folder, token, items)
            await status.edit(
                f"Playlist ready ({len(items)} videos)\n"
                f"Watch: {BASE_URL}/p/{token}/index.html\n"
                f"Expires in {TTL_HOURS} hours.", link_preview=False)
        except PasswordError:
            await status.edit("Wrong or missing password. Resend with the password as the caption.")
        except pyzipper.BadZipFile:
            await status.edit("This zip is damaged or is one part of a split archive.")
        except Exception as e:
            print(repr(e))
            await status.edit("Something went wrong. Check the server log.")
        finally:
            if not (folder / "index.html").exists():
                shutil.rmtree(folder, ignore_errors=True)


async def cleanup():
    while True:
        async with job_lock:  # never delete while a job is writing
            for d in STREAMS.iterdir():
                if time.time() - d.stat().st_mtime > TTL_HOURS * 3600:
                    shutil.rmtree(d, ignore_errors=True)
        await asyncio.sleep(3600)


async def start_web():
    app = web.Application()
    app.router.add_static("/p/", STREAMS)  # supports seeking; no folder listing
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def main():
    client = TelegramClient("unzipper", API_ID, API_HASH, flood_sleep_threshold=3600)
    client.add_event_handler(handle, events.NewMessage(incoming=True, func=lambda e: e.is_private))
    await client.start(bot_token=BOT_TOKEN)
    await start_web()
    cleaner = asyncio.create_task(cleanup())
    print("Bot is running")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
