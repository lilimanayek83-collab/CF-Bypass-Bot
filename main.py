"""Main channel bot as its own bot (MAIN_SEPARATE=true in .env).

    python3 main.py        # this one
    python3 bot.py         # everything else, in another terminal

Uses the same .env and MongoDB as bot.py, but its own token (MAIN_BOT_TOKEN). Add that bot as admin in the MAIN channel and in
the POST channel (it reads the post channel's thumbnails).
"""
import asyncio
import logging
import os

from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, idle

import config
from main_channel import MainPoster
from store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
for noisy in ("pyrogram", "websocket"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


async def main():
    if not config.MAIN_SEPARATE:
        raise SystemExit("MAIN_SEPARATE=false in .env: the main channel runs inside bot.py. Set MAIN_SEPARATE=true to use main.py.")
    if not config.MAIN_BOT_TOKEN:
        raise SystemExit("MAIN_BOT_TOKEN is empty in .env (the token of the second bot).")
    if not config.MONGO_URI:
        raise SystemExit("MONGO_URI is empty in .env")
    os.makedirs(config.SESSION_DIR, exist_ok=True)
    os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
    app = Client("main_bot", workdir=config.SESSION_DIR, api_id=config.API_ID, api_hash=config.API_HASH, bot_token=config.MAIN_BOT_TOKEN)
    db = Store(AsyncIOMotorClient(config.MONGO_URI)[config.MONGO_DB])
    await db.init(light=True)   # light: do NOT touch episodes the main bot may be working on right now
    poster = MainPoster(app, db)
    poster.register()
    await app.start()
    await poster.start()
    logging.info("main channel bot is running")
    await idle()
    await app.stop()


if __name__ == "__main__":
    asyncio.run(main())
