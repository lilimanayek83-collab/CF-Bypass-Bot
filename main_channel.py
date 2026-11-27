"""Main channel: a few series per day, one episode each, posted from the post channel.

Shared by bot.py (MAIN_SEPARATE=false) and the stand-alone main.py (MAIN_SEPARATE=true). Everything (settings, queue, what was posted) lives in
MongoDB, and a lease in the database makes sure only ONE bot is posting even if both are switched on.
"""
import asyncio
import logging
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timedelta, timezone

from pyrogram import enums, filters
from pyrogram.errors import FloodWait
from pyrogram.handlers import MessageHandler
from pyrogram.types import InlineKeyboardMarkup

import config
import templating as T
from blur import blur_image, blur_image2
from pipeline import Pipeline, chan_name, human_size, series_values

log = logging.getLogger("main_channel")
HTML = enums.ParseMode.HTML
esc = T.html.escape

MAIN_COMMANDS = [
    ("set_main", "Set the main channel"),
    ("set_main_caption", "Set the main post caption format"),
    ("set_bottom", "Set the bottom post (text / sticker / photo)"),
    ("set_daily", "How many series post per day"),
    ("set_main_time", "Daily posting time (HH:MM)"),
    ("main_status", "Main channel status"),
    ("main_queue", "Series waiting for the main channel"),
    ("main_front", "Move a queued series to the front"),
    ("main_skip", "Never post a series in the main channel"),
    ("main_pause", "Pause the daily posting"),
    ("main_resume", "Resume the daily posting"),
    ("main_post_now", "Post today's round now"),
    ("blur_test", "Test the blur on a thumbnail"),
]


def _now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(config.MAIN_TZ))
    except Exception:
        return datetime.now(timezone(timedelta(hours=5, minutes=30)))


class MainPoster:
    def __init__(self, app, db):
        self.app, self.db = app, db
        self.col = db.db["main_series"]
        self.me_id = None
        self.inst = uuid.uuid4().hex[:8]
        self.state = {}        # admin id -> pending step ("channel", "caption", "bottom")
        self.running = False
        self.leader = False
        self.notes = []        # things to tell the admins after a round
        self._warned = set()

    # ------------------------------------------------------------------ start / lease / loop
    async def start(self):
        self.me_id = (await self.app.get_me()).id
        await self.col.create_index([("task", 1), ("url", 1)], unique=True)
        asyncio.create_task(self._loop())
        log.info("main channel poster started (bot %s, instance %s)", self.me_id, self.inst)

    async def lease(self):
        """Only the holder of this lease posts / syncs buttons. Both bots may run; one of them wins."""
        now = time.time()
        owner = f"{self.me_id}:{self.inst}"
        try:
            await self.db.settings.update_one({"_id": "main_lock", "$or": [{"until": {"$lt": now}}, {"owner": owner}]},
                                              {"$set": {"owner": owner, "until": now + 90}}, upsert=True)
            self.leader = True
        except Exception:      # duplicate key: somebody else holds it
            self.leader = False
        return self.leader

    async def _loop(self):
        while True:
            try:
                await asyncio.sleep(config.MAIN_TICK)
                if not await self.lease():
                    continue
                await self.sync_buttons()
                cfg = await self.db.main_cfg()
                if cfg.get("paused") or not cfg.get("channel") or self.running:
                    continue
                now = _now()
                if now.strftime("%H:%M") >= (cfg.get("time") or "18:00") and cfg.get("last_day") != now.strftime("%Y-%m-%d"):
                    await self.run_day()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("main loop error")

    async def _tg(self, fn, *a, **kw):
        for _ in range(6):
            try:
                return await fn(*a, **kw)
            except FloodWait as e:
                await asyncio.sleep(int(getattr(e, "value", 10)) + 1)
        raise Exception("Telegram flood limit, giving up on this request")

    async def notify(self, text):
        for aid in sorted(config.ADMIN_IDS):
            try:
                await self.app.send_message(aid, text, parse_mode=HTML)
            except Exception:
                pass

    # ------------------------------------------------------------------ queue + rotation
    async def sync_queue(self):
        """Series that have at least one episode posted in the post channel join the end of the queue."""
        known = {(d["task"], d["url"]) async for d in self.col.find({}, {"task": 1, "url": 1})}
        async for s in self.db.series_c.find({}).sort("order", 1):
            if (s["task"], s["url"]) in known:
                continue
            if not await self.db.eps.count_documents({"task": s["task"], "series": s["url"], "post_msg": {"$nin": [None, False]}}):
                continue
            await self.col.insert_one({"no": await self.db._seq("main_no"), "task": s["task"], "url": s["url"],
                                       "title": s.get("title") or s["url"], "state": "queued", "order": s.get("order") or 0,
                                       "posted": 0, "last_day": None})

    async def next_episode(self, ms):
        eps = await self.db.episodes_of(ms["task"], ms["url"])
        pending = [e for e in eps if not e.get("main_msg")]
        if not pending:
            return "done", None, len(eps)
        e = pending[0]
        ready = e.get("status") == "done" and e.get("post_msg") and e.get("files")
        return ("ready" if ready else "wait"), e, len(eps)

    async def run_day(self):
        if self.running:
            return
        self.running = True
        lines = []
        try:
            cfg = await self.db.main_cfg()
            ch, today = cfg.get("channel"), _now().strftime("%Y-%m-%d")
            if not ch:
                return
            await self.sync_queue()
            per_day = max(1, int(cfg.get("per_day") or 1))
            active = await self.col.find({"state": "active"}).sort("order", 1).to_list(None)
            if len(active) < per_day:  # free slots are filled from the queue
                new = await self.col.find({"state": "queued"}).sort("order", 1).limit(per_day - len(active)).to_list(None)
                for ms in new:
                    await self.col.update_one({"_id": ms["_id"]}, {"$set": {"state": "active"}})
                active = await self.col.find({"state": "active"}).sort("order", 1).to_list(None)
            posted = 0
            for ms in active:
                if ms.get("last_day") == today:
                    continue
                kind, ep, total = await self.next_episode(ms)
                if kind == "done":
                    await self.col.update_one({"_id": ms["_id"]}, {"$set": {"state": "done"}})
                    continue
                num = ep.get("n") if ep.get("n") is not None else ep.get("label")
                if kind == "wait":
                    lines.append(f"⏳ {esc(ms['title'])}: EP {num} is not ready yet")
                    continue
                try:
                    await self.post_episode(cfg, ms, ep, today)
                    posted += 1
                    lines.append(f"✅ {esc(ms['title'])} · EP {num}")
                except Exception as e:
                    log.exception("main post failed: %s EP %s", ms["title"], num)
                    lines.append(f"❌ {esc(ms['title'])} · EP {num}: {esc(str(e)[:150])}")
                _, rest, _ = await self.next_episode(ms)
                if not rest:
                    await self.col.update_one({"_id": ms["_id"]}, {"$set": {"state": "done"}})
                    lines.append(f"🏁 {esc(ms['title'])} finished")
                await asyncio.sleep(config.MAIN_POST_GAP)
            await self.db.set_main(last_day=today)
            lines += self.notes
            self.notes = []
            await self.notify(f"📺 <b>Main channel round</b> · posted {posted}\n" + ("\n".join(lines) if lines else "Nothing to post."))
        finally:
            self.running = False

    # ------------------------------------------------------------------ one post
    async def post_episode(self, cfg, ms, ep, today):
        ch = cfg["channel"]
        task = await self.db.task(ms["task"])
        pch = (task or {}).get("post_channel")
        srow = await self.db.series(ms["task"], ms["url"]) or {"title": ms["title"], "meta": {}}
        eps_all = await self.db.episodes_of(ms["task"], ms["url"])
        files = ep["files"]
        num = str(ep["n"]) if ep.get("n") is not None else (ep.get("label") or "?")
        vals = {**series_values(srow, len(eps_all)), "episode": num, "ep_title": "",
                "quality": " · ".join(f["label"] for f in files), "size": " · ".join(human_size(f["size"]) for f in files)}
        text = T.render(await self.db.template("main"), vals, 1000, expandable=True)
        kb = Pipeline._link_kb(files)
        d = os.path.join(config.DOWNLOAD_DIR, "main_" + uuid.uuid4().hex[:8])
        try:
            img = None
            if pch and ep.get("post_msg"):
                try:
                    pm = await self._tg(self.app.get_messages, pch["id"], ep["post_msg"])
                except Exception as e:
                    raise Exception(f"can't read the post channel (add this bot there as admin): {str(e)[:100]}")
                if pm and not pm.empty and pm.photo:
                    os.makedirs(d, exist_ok=True)
                    src = await self._tg(self.app.download_media, pm, file_name=os.path.join(d, "src.jpg"))
                    img = await self._blur(src, d, ep.get("post_blur"), f"{ms['title']} EP {num}") if src else None   # second pass
            msg = None
            if img:
                try:
                    msg = await self._tg(self.app.send_photo, ch["id"], img, caption=text, parse_mode=HTML, reply_markup=kb)
                except Exception as e:
                    log.warning("main photo post failed, sending text: %s", e)
            if msg is None:
                msg = await self._tg(self.app.send_message, ch["id"], text, parse_mode=HTML, reply_markup=kb)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        await self.db.set_episode(ms["task"], ep["url"], main_msg=msg.id, main_chat=ch["id"], main_day=today, main_dirty=False)
        await self.col.update_one({"_id": ms["_id"]}, {"$inc": {"posted": 1}, "$set": {"last_day": today}})
        try:
            await self.send_bottom(ch["id"], cfg)
        except Exception as e:
            log.warning("bottom post failed: %s", e)

    async def _blur(self, src, d, prior=None, what=""):
        """Second blur pass on the thumbnail. Returns the image path to post, or None = post without the image."""
        if not config.BLUR_ENABLED:
            return src
        out = os.path.join(d, "blur2.jpg")
        try:
            if not config.BLUR2_ENABLED:
                n = await asyncio.to_thread(blur_image, src, out)
                log.info("main thumbnail: %d area(s) blurred", n)
                return out
            res = await asyncio.to_thread(blur_image2, src, out, prior)
            log.info("main thumbnail (%s): %d area(s) blurred, explicit=%s, verdict=%s", what, res["n"], res["explicit"], res["verdict"])
            for w in res["warn"]:
                if w not in self._warned:   # tell the admins once
                    self._warned.add(w)
                    self.notes.append(f"⚠️ blur: {esc(w)}")
            if res["verdict"] == "skip":
                self.notes.append(f"🖼 {esc(what)}: posted without the image (looks explicit, nothing detected — score {res['explicit']})")
                return None
            if res["verdict"] in ("full", "unsure"):
                self.notes.append(f"🖼 {esc(what)}: looks explicit but nothing detected — "
                                  + ("whole image blurred" if res["verdict"] == "full" else "posted as it is (BLUR2_FALLBACK=none)"))
            return out
        except Exception as e:
            log.warning("blur failed, posting without the image: %s", e)
            self.notes.append(f"⚠️ {esc(what)}: posted without the image (blur failed: {esc(str(e)[:120])})")
            return None

    async def send_bottom(self, chat_id, cfg=None):
        cfg = cfg or await self.db.main_cfg()
        b = (cfg.get("bottom") or {}).get(str(self.me_id))
        if not b:
            return
        k = b["kind"]
        if k == "text":
            await self._tg(self.app.send_message, chat_id, b["text"], parse_mode=HTML)
        elif k == "sticker":
            await self._tg(self.app.send_sticker, chat_id, b["file_id"])
        else:
            send = {"photo": self.app.send_photo, "video": self.app.send_video, "animation": self.app.send_animation,
                    "document": self.app.send_document}[k]
            await self._tg(send, chat_id, b["file_id"], caption=b.get("caption") or "", parse_mode=HTML)

    # ------------------------------------------------------------------ keep main posts in step with regenerated links
    async def sync_buttons(self):
        async for e in self.db.eps.find({"main_msg": {"$exists": True}, "main_dirty": True}).limit(20):
            try:
                await self._tg(self.app.edit_message_reply_markup, e["main_chat"], e["main_msg"], Pipeline._link_kb(e["files"]))
            except Exception as ex:
                if "NOT_MODIFIED" not in str(ex).upper():
                    log.warning("main button sync failed (%s): %s", e["url"], ex)
                    continue
            await self.db.set_episode(e["task"], e["url"], main_dirty=False)

    # ------------------------------------------------------------------ admin commands
    def register(self):
        adm = filters.user(sorted(config.ADMIN_IDS)) if config.ADMIN_IDS else filters.user([0])
        priv = filters.private & adm
        cmds = {"set_main": self.c_set_main, "set_main_caption": self.c_caption, "set_bottom": self.c_bottom,
                "set_daily": self.c_daily, "set_main_time": self.c_time, "main_status": self.c_status,
                "main_queue": self.c_queue, "main_front": self.c_front, "main_skip": self.c_skip,
                "main_pause": self.c_pause, "main_resume": self.c_resume, "main_post_now": self.c_post_now,
                "blur_test": self.c_blur_test}
        for name, fn in cmds.items():
            self.app.add_handler(MessageHandler(fn, filters.command(name) & priv))
        pending = filters.create(lambda _, __, m: bool(m.from_user) and m.from_user.id in self.state)
        self.app.add_handler(MessageHandler(self.on_state, priv & pending), group=-2)

    @staticmethod
    def _arg(m):
        return m.text.split(None, 1)[1].strip() if m.text and len(m.text.split(None, 1)) > 1 else ""

    async def c_set_main(self, _, m):
        arg = self._arg(m)
        if arg:
            return await self._set_channel(m, arg)
        self.state[m.from_user.id] = "channel"
        await m.reply_text("📺 Send the <b>main channel</b> (<code>-100…</code> id, @username or link). Make this bot an admin there first.\n/cancel to stop.", parse_mode=HTML)

    async def _set_channel(self, m, text):
        t = text.strip()
        mm = re.match(r"^(?:https?://)?t\.me/c/(\d+)", t)
        if mm:
            ident = int("-100" + mm.group(1))
        elif re.fullmatch(r"-?\d{5,}", t):
            ident = int(t)
        else:
            ident = re.sub(r"^(?:https?://)?t\.me/", "", t).lstrip("@").split("/")[0]
        try:
            chat = await self.app.get_chat(ident)
            me = await self.app.get_chat_member(chat.id, "me")
        except Exception as e:
            return await m.reply_text(f"❌ I can't see that channel ({esc(str(e)[:120])}). Add me as an admin there and send it again.", parse_mode=HTML)
        can_post = getattr(getattr(me, "privileges", None), "can_post_messages", True)
        if me.status not in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER) or can_post is False:
            return await m.reply_text("❌ I'm not an admin with permission to post there.")
        ch = {"id": chat.id, "title": getattr(chat, "title", None), "username": getattr(chat, "username", None)}
        await self.db.set_main(channel=ch)
        self.state.pop(m.from_user.id, None)
        await m.reply_text(f"✅ Main channel: {esc(chan_name(ch))}", parse_mode=HTML)

    async def c_caption(self, _, m):
        cur = await self.db.template("main")
        vars_ = "\n".join(f"<code>{{{k}}}</code> {esc(v)}" for k, v in T.VARIABLES.items() if not k.startswith("link"))
        self.state[m.from_user.id] = "caption"
        await m.reply_text("📝 <b>Main post caption</b> — current:\n\n<code>" + esc(cur) + "</code>\n\nSend the new format "
                           "(<code>&lt;q&gt;…&lt;/q&gt;</code> = collapsed quote, <code>&lt;text&gt;</code> = bold). "
                           "<code>default</code> resets it. /cancel to stop.\n\nVariables:\n" + vars_, parse_mode=HTML)

    async def c_bottom(self, _, m):
        if self._arg(m).lower() == "off":
            await self.db.settings.update_one({"_id": "main"}, {"$unset": {f"bottom.{self.me_id}": ""}})
            return await m.reply_text("Bottom post removed.")
        self.state[m.from_user.id] = "bottom"
        await m.reply_text("📌 Send the <b>bottom post</b> now (text, sticker, photo, GIF, video…). It is sent after every main post. "
                           "<code>/set_bottom off</code> removes it. /cancel to stop.", parse_mode=HTML)

    async def c_blur_test(self, _, m):
        if m.photo or (m.document and (m.document.mime_type or "").startswith("image/")):
            return await self._blur_test(m)   # /blur_test as the caption of a photo
        self.state[m.from_user.id] = "blurtest"
        await m.reply_text("🧪 Send me a thumbnail (photo or image file). I'll show what the second pass blurs and what it would do. /cancel to stop.")

    async def _blur_test(self, m):
        if not (m.photo or (m.document and (m.document.mime_type or "").startswith("image/"))):
            return await m.reply_text("Send a photo or an image file, or /cancel.")
        self.state.pop(m.from_user.id, None)
        d = os.path.join(config.DOWNLOAD_DIR, "bt_" + uuid.uuid4().hex[:8])
        try:
            os.makedirs(d, exist_ok=True)
            src = await self.app.download_media(m, file_name=os.path.join(d, "in.jpg"))
            out = os.path.join(d, "out.jpg")
            res = await asyncio.to_thread(blur_image2, src, out, 0)   # 0 = pass 1 found nothing: the explicit-image check applies
            found = "\n".join(f"• {s}: {esc(str(l))} {sc}" for s, l, sc in res["found"][:12]) or "nothing detected"
            verdict = {"ok": "✅ would be posted with this image",
                       "skip": "⏭ would be posted WITHOUT the image",
                       "full": "🌫 would be posted with the whole image blurred",
                       "unsure": "⚠️ explicit but nothing found, would be posted as it is (BLUR2_FALLBACK=none)"}[res["verdict"]]
            cap = (f"🧪 <b>Blur test</b> — {res['n']} area(s) blurred\n{found}\n"
                   f"Explicit score: {res['explicit'] if res['explicit'] is not None else 'not checked'} (limit {config.BLUR2_EXPLICIT})\n"
                   f"{verdict}" + ("".join("\n⚠️ " + esc(w) for w in res["warn"])))
            await m.reply_photo(out, caption=cap[:1000], parse_mode=HTML)
        except Exception as e:
            await m.reply_text(f"❌ {esc(str(e)[:300])}", parse_mode=HTML)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    async def on_state(self, _, m):
        uid = m.from_user.id
        step = self.state[uid]
        t = m.text or ""
        if t.startswith("/"):
            self.state.pop(uid, None)
            if t.split()[0].lower().split("@")[0] == "/cancel":
                await m.reply_text("Cancelled. 👍")
                m.stop_propagation()
            return  # any other command: forget the pending step and let the command run
        try:
            if step == "channel":
                await self._set_channel(m, t)
            elif step == "caption":
                await self._save_caption(m, t)
            elif step == "bottom":
                await self._save_bottom(m)
            elif step == "blurtest":
                await self._blur_test(m)
        except Exception as e:
            log.exception("main setting failed")
            self.state.pop(uid, None)
            await m.reply_text(f"❌ {esc(str(e)[:200])}", parse_mode=HTML)
        m.stop_propagation()

    async def _save_caption(self, m, text):
        if text.strip().lower() in ("default", "reset"):
            await self.db.set_template("main", T.DEFAULT_TEMPLATES["main"])
            self.state.pop(m.from_user.id, None)
            return await m.reply_text("✅ Main caption reset to the default.")
        problems = T.check_template(text)
        if problems:
            return await m.reply_text("❌ " + esc("; ".join(problems)) + "\nSend it again.", parse_mode=HTML)
        await self.db.set_template("main", text)
        self.state.pop(m.from_user.id, None)
        await m.reply_text("✅ Saved. Preview:")
        await m.reply_text(T.render(text, T.SAMPLE, 1000, expandable=True), parse_mode=HTML)

    async def _save_bottom(self, m):
        if m.sticker:
            d = {"kind": "sticker", "file_id": m.sticker.file_id}
        elif m.photo:
            d = {"kind": "photo", "file_id": m.photo.file_id, "caption": m.caption.html if m.caption else ""}
        elif m.animation:
            d = {"kind": "animation", "file_id": m.animation.file_id, "caption": m.caption.html if m.caption else ""}
        elif m.video:
            d = {"kind": "video", "file_id": m.video.file_id, "caption": m.caption.html if m.caption else ""}
        elif m.document:
            d = {"kind": "document", "file_id": m.document.file_id, "caption": m.caption.html if m.caption else ""}
        elif m.text:
            d = {"kind": "text", "text": m.text.html}
        else:
            return await m.reply_text("❌ I can't use that kind of message. Send text, a sticker, a photo, a GIF or a video.")
        await self.db.set_main(**{f"bottom.{self.me_id}": d})   # file ids only work for the bot that saw them
        self.state.pop(m.from_user.id, None)
        await m.reply_text("✅ Bottom post saved. Preview:")
        await self.send_bottom(m.chat.id)

    async def c_daily(self, _, m):
        a = self._arg(m)
        if not a.isdigit() or not 1 <= int(a) <= 50:
            return await m.reply_text("Usage: <code>/set_daily 5</code> — how many series post per day (1 episode each).", parse_mode=HTML)
        await self.db.set_main(per_day=int(a))
        await m.reply_text(f"✅ {a} series per day.")

    async def c_time(self, _, m):
        a = self._arg(m)
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", a):
            return await m.reply_text(f"Usage: <code>/set_main_time 18:30</code> (24 h, {esc(config.MAIN_TZ)}).", parse_mode=HTML)
        await self.db.set_main(time=a)
        await m.reply_text(f"✅ Daily posting at {a} ({config.MAIN_TZ}).")

    async def c_pause(self, _, m):
        await self.db.set_main(paused=True)
        await m.reply_text("⏸ Main posting paused.")

    async def c_resume(self, _, m):
        await self.db.set_main(paused=False)
        await m.reply_text("▶️ Main posting resumed.")

    async def c_post_now(self, _, m):
        cfg = await self.db.main_cfg()
        if not cfg.get("channel"):
            return await m.reply_text("Set the main channel first: /set_main")
        if not await self.lease():
            return await m.reply_text("Another bot instance is the main poster right now. Use its /main_post_now.")
        if self.running:
            return await m.reply_text("A round is already running.")
        asyncio.create_task(self.run_day())
        await m.reply_text("▶️ Posting today's round now. I'll send the result when it's done.")

    async def c_status(self, _, m):
        cfg = await self.db.main_cfg()
        await self.sync_queue()
        act = await self.col.find({"state": "active"}).sort("order", 1).to_list(None)
        lines = []
        for ms in act:
            kind, ep, total = await self.next_episode(ms)
            lines.append(f"• {esc(ms['title'])} — {ms['posted']}/{total} · next: {kind}")
        n = {s: await self.col.count_documents({"state": s}) for s in ("queued", "done", "skipped")}
        has_bottom = bool((cfg.get("bottom") or {}).get(str(self.me_id)))
        await m.reply_text(
            f"📺 <b>Main channel:</b> {esc(chan_name(cfg.get('channel')))}\n"
            f"Per day: {cfg.get('per_day') or 1} series · time {cfg.get('time') or '18:00'} ({config.MAIN_TZ})"
            f"{' · ⏸ paused' if cfg.get('paused') else ''}\nBottom post: {'set' if has_bottom else 'not set'}\n"
            f"Last round: {cfg.get('last_day') or '-'} · this bot posts: {'yes' if self.leader else 'no (another instance holds the lease)'}\n\n"
            f"<b>Active ({len(act)})</b>\n" + ("\n".join(lines) or "none yet") +
            f"\n\nQueued: {n['queued']} · finished: {n['done']} · skipped: {n['skipped']}", parse_mode=HTML)

    async def c_queue(self, _, m):
        await self.sync_queue()
        q = await self.col.find({"state": "queued"}).sort("order", 1).limit(30).to_list(None)
        total = await self.col.count_documents({"state": "queued"})
        txt = "\n".join(f"<code>{x['no']}</code> {esc(x['title'])}" for x in q) or "The queue is empty."
        await m.reply_text(f"📋 <b>Queue</b> ({total}) — first 30\n{txt}\n\n/main_front &lt;no&gt; · /main_skip &lt;no&gt;", parse_mode=HTML)

    async def _by_no(self, m):
        a = self._arg(m)
        ms = await self.col.find_one({"no": int(a)}) if a.isdigit() else None
        if not ms:
            await m.reply_text("Send the number shown in /main_queue, e.g. <code>/main_front 12</code>", parse_mode=HTML)
        return ms

    async def c_front(self, _, m):
        ms = await self._by_no(m)
        if ms:
            first = await self.col.find_one({"state": "queued"}, sort=[("order", 1)])
            await self.col.update_one({"_id": ms["_id"]}, {"$set": {"order": (first["order"] if first else 0) - 1, "state": "queued"}})
            await m.reply_text(f"⏫ {esc(ms['title'])} is first in the queue.", parse_mode=HTML)

    async def c_skip(self, _, m):
        ms = await self._by_no(m)
        if ms:
            await self.col.update_one({"_id": ms["_id"]}, {"$set": {"state": "skipped"}})
            await m.reply_text(f"⏭ {esc(ms['title'])} will not be posted.", parse_mode=HTML)
