# cf-download-bot

Telegram bot that opens a page in Chrome (Botasaurus), logs in to the site (session saved in profiles/), clicks Download, passes the
Cloudflare Turnstile, downloads the file and uploads it to Telegram (wzgram + tgcrypto). On top of that, an admin pipeline automates whole
series (tasks stored in MongoDB), generates share links with a userbot, and posts a few series per day in a main channel.

## Setup
```bash
wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt update
sudo apt install -y ./google-chrome-stable_current_amd64.deb
sudo apt-get install -y xvfb ffmpeg
pip install -r requirements.txt
cp ENV_FILL_ME.txt .env && nano .env      # API_ID, API_HASH, BOT_TOKEN, ADMIN_IDS, MONGO_URI ...
```

## Run
```bash
./run.sh               # = xvfb-run -a python3 bot.py   (the whole bot)
python3 main.py        # only when MAIN_SEPARATE=true (the main channel as its own bot)
```
- `MAIN_SEPARATE=false` (default): `python3 bot.py` runs everything, the main channel included.
- `MAIN_SEPARATE=true`: set `MAIN_BOT_TOKEN` (a second bot) and run `bot.py` and `main.py` separately, same folder, same `.env`.

## Userbot (link generation)
Log the userbot account in once: send `/userbot` to the bot (phone, code, 2FA password), or run `python3 login_userbot.py` in the
terminal (use this for accounts with two-step verification). The session is stored in MongoDB.
`/add_task` -> Link generation: link bot 1 (`/universal_link` file share bot), link bot 2 (short link bot), post channel.
Per file: link 1 -> link 2 -> file caption (template variables `{link1}` `{link2}` `{link}`) -> post channel (thumbnail blurred) -> episode / sub channel.
Old files: task view -> **Bulk links (old files)** -> forward first and last file message -> replace all links or only missing ones.

## Main channel (daily posts)
Admin commands (send them to the bot that runs the main channel): `/set_main` `/set_main_caption` `/set_bottom` `/set_daily` `/set_main_time`
`/main_status` `/main_queue` `/main_front` `/main_skip` `/main_pause` `/main_resume` `/main_post_now`.
Every day each active series posts its next episode (collapsed-quote caption, bottom post after it); the thumbnail is checked and blurred again.
Add the main-channel bot as admin in the main channel and in the post channel.
Blur: the post channel image gets pass 1 (NudeNet); just before a main channel post pass 2 runs (NudeNet + anime detector `dghs-imgutils`, tiles,
explicit-image safety net `BLUR2_FALLBACK`). Tune it with `/blur_test` (send a thumbnail, see what is blurred).

## Files
- bot.py          Telegram side: admin wizard, tasks, queue, userbot login, bulk links
- pipeline.py     Task runner: scrape, download, upload, links, posts
- main_channel.py Main channel rotation (used by bot.py or main.py)
- main.py         Main channel as a separate bot
- userbot_links.py  Userbot flow with the two link bots
- login_userbot.py  Terminal login for the userbot
- blur.py         Blur sensitive areas (NudeNet)
- store.py        MongoDB store
- templating.py   Post templates
- scraper.py / downloader.py / catalog.py / config.py

## Notes
- Keep HEADLESS=false (headless gets flagged by Cloudflare).
- Datacenter IPs (Codespaces/EC2) may fail Turnstile -> set PROXY (residential) or run on your own PC.
- Debug screenshots are saved in output/screenshots/.
-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------DEVELOP BY RAJAT NAYEK------------------------------------
