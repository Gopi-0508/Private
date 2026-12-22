import asyncio, os, re
from datetime import datetime, timedelta
from playwright.async_api import async_playwright
from telegram.ext import Application, MessageHandler, filters

TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = int(os.environ["CHAT_ID"])
REG_NO, PASSWORD = os.environ["REG_NO"], os.environ["PASSWORD"]
PURPOSE = "To attend the scheduled session"
URL = "https://learner.saveetha.in/academicevents/event-booking/"
EVERY = 0.5      # seconds between refreshes (slower if the page takes longer)
MAX_SLOTS = 10
MAX_TRIES = 3    # clicks per slot if the portal does not accept the booking
KEEPALIVE = 60   # idle refresh, keeps the login alive
RUN_MINUTES = int(os.environ.get("RUN_MINUTES", "0"))  # 0 = run forever
STATE = "state.txt"  # unfinished command, resumed after a restart
CARDS = "div.card.shadow-sm.border-0.h-100"
# An hour without minutes can mean either start time
SHORT = {10: [(10, 0), (9, 45)], 13: [(13, 0), (13, 15)]}
batch = None             # the command being worked on
wake = asyncio.Event()   # set when a new command arrives

class Busy(Exception):
    pass

def parse_time(s):
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?\s*", s, re.I)
    if not m: raise ValueError(f"Bad time: {s}")
    hour, minute, ap = int(m[1]), m[2], (m[3] or "").lower()
    if ap: hour = hour % 12 + (12 if ap[0] == "p" else 0)
    elif hour < 7: hour += 12          # @1 means 1 PM
    return datetime(1900, 1, 1, hour, int(minute or 0))

def slot_times(s):
    t = parse_time(s)
    if ":" not in s and t.hour in SHORT:
        return [t.replace(hour=h, minute=m) for h, m in SHORT[t.hour]]
    return [t]

def parse(item):
    rest, t, venue, d = item, None, None, None

    m = re.search(r"#\s*(today|tomorrow|\d{1,2}-\d{1,2}-\d{4})", rest, re.I)
    if m:
        s = m[1].lower()
        if s in ("today", "tomorrow"): d = datetime.now() + timedelta(days=s == "tomorrow")
        else: d = datetime.strptime(s, "%d-%m-%Y")
        rest = rest[:m.start()] + " " + rest[m.end():]

    m = re.search(r"\$\s*([^@$#]+?)\s*(?=[@#]|$)", rest)
    if m:
        venue = m[1].strip()
        rest = rest[:m.start()] + " " + rest[m.end():]

    m = re.search(r"@\s*(\d{1,2}(?::\d{2})?(?![\d:])(?:\s*[ap]\.?m\b\.?)?)", rest, re.I)
    if m:
        t = slot_times(m[1])
        rest = rest[:m.start()] + " " + rest[m.end():]

    if not venue:                      # "viva @10 1611": last number is the venue
        m = re.search(r"\s(\d{3,4})\s*$", rest)
        if m:
            venue = m[1]
            rest = rest[:m.start()]

    name = " ".join(rest.split())
    if not name or re.search(r"[@$#]", name):
        raise ValueError(f"Could not understand: {item}")
    return {"name": name, "time": t, "venue": venue, "date": d, "text": item, "tries": 0}

def matches(text, job):
    text = " ".join(text.split()).lower()
    name, t, venue, d = job["name"].lower(), job["time"], job["venue"], job["date"]
    if not re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text): return False
    if t:
        starts = [f"{x.hour % 12 or 12}" + (f":{x.minute:02d}" if x.minute else "")
                  + f" {'a' if x.hour < 12 else 'p'}.m." for x in t]
        if not any(re.search(rf"(?<![\d:]){re.escape(c)}\s*[-–]", text) for c in starts): return False
    if venue and not re.search(rf"venue:\s*{re.escape(venue.lower())}(?!\w)", text): return False
    if d and f"{d:%b} {d.day}, {d.year}".lower() not in text: return False
    return True

async def is_down(page):
    return bool(re.match(r"\s*(429|50\d)\b", await page.title()))

async def goto(page):
    r = await page.goto(URL, wait_until="domcontentloaded")
    if r and (r.status == 429 or r.status >= 500):
        raise Busy(f"Portal returned {r.status}")

def track(page):
    """Remembers which requests are still loading."""
    page.busy = set()
    kinds = ("document", "script", "xhr", "fetch")
    page.on("request", lambda r: page.busy.add(r) if r.resource_type in kinds else None)
    page.on("requestfinished", lambda r: page.busy.discard(r))
    page.on("requestfailed", lambda r: page.busy.discard(r))

async def settle(page):
    """Waits only as long as the page is really loading."""
    await page.wait_for_timeout(30)
    for _ in range(500):
        if not page.busy: break
        await page.wait_for_timeout(20)
    await page.wait_for_load_state("domcontentloaded")
    await page.wait_for_timeout(20)

async def open_session(p):
    browser = await p.chromium.launch(args=["--blink-settings=imagesEnabled=false"])
    try:
        context = await browser.new_context()
        context.set_default_timeout(20000)
        page = await context.new_page()
        await goto(page)
        await page.fill("#id_username", REG_NO)
        await page.fill("#id_password", PASSWORD)
        await page.click("button[type=submit]")
        await page.wait_for_load_state("networkidle")
        if await is_down(page): raise Busy("Portal busy at login")
        if await page.locator("#id_password").count():
            raise RuntimeError("Login failed. Check REG_NO and PASSWORD.")
        link = page.get_by_text("Learner Portal").last
        if "accounts.saveetha.in" in page.url and await link.count():
            await link.click()
            await page.wait_for_timeout(2000)
        new_page = await context.new_page()
        for old in context.pages:
            if old != new_page: await old.close()
        track(new_page)
        new_page.on("dialog", lambda x: asyncio.create_task(x.accept()))
        await goto(new_page)
        return browser, new_page
    except BaseException:
        await browser.close()
        raise

async def load(page, jobs):
    """Refreshes the booking page (same tab, same login)."""
    await goto(page)
    await settle(page)
    if await page.locator("#id_password").count(): raise RuntimeError("Logged out")
    dates = [j["date"] for j in jobs if j["date"]]
    if dates:
        last = max(dates + [datetime.now() + timedelta(days=7)])
        await page.locator("label:has-text('To Date')").locator("..").locator("input").fill(f"{last:%Y-%m-%d}")
    for _ in range(2):  # Apply must be pressed twice
        await page.click("button:has-text('Apply')")
        await settle(page)
        if await is_down(page): raise Busy("Portal busy")

async def click_first(page, jobs, button):
    """Clicks the first card that matches any waiting slot."""
    cards = await page.locator(CARDS).all()
    texts = await page.locator(CARDS).all_inner_texts()  # one call for all cards
    for job in jobs:
        for i, (card, text) in enumerate(zip(cards, texts)):
            btn = card.locator(f"button:has-text('{button}')")
            if not matches(text, job) or not await btn.count(): continue
            if not await btn.first.is_enabled(): continue  # full or closed
            box = card.locator("input[placeholder='Purpose for attending']")
            if await box.count(): await box.fill(PURPOSE)
            if job not in jobs: return None  # stopped meanwhile
            jobs.remove(job)
            job["tries"] += 1
            try:
                await btn.first.click()
                await settle(page)
                await page.wait_for_timeout(100)
            except Exception as e:
                print("click:", e)  # verify() finds out what happened
            return job, i
    return None

async def verify(page, job, i, button):
    """Reloads and checks the card. Returns (state, screenshot)."""
    other = "Cancel" if button == "Book Now" else "Book Now"
    try:
        await load(page, [job])
        card = page.locator(CARDS).nth(i)
        if await card.count() and matches(await card.inner_text(), job):
            if await card.locator(f"button:has-text('{other}')").count():
                return "done", await card.screenshot()
            if await card.locator(f"button:has-text('{button}')").count():
                return "failed", await card.screenshot()
        return "unknown", await page.screenshot()
    except Exception as e:
        print("verify:", e)
        return "unknown", None

async def send(bot, text, photo=None):
    try:
        if photo: return await bot.send_photo(CHAT_ID, photo, caption=text[:1000])
    except Exception as e:
        print("photo:", e)
    try: await bot.send_message(CHAT_ID, text)
    except Exception as e: print("message:", e)

def save(b):
    """Writes the unfinished command (empty file = nothing to do)."""
    with open(STATE, "w") as f:
        if b and b["jobs"]:
            f.write(b["prefix"] + " " + " ; ".join(j["text"] for j in b["jobs"]))

def make_batch(text):
    """Turns a command into a batch. Returns None if it is not a booking command."""
    m = re.match(r"\s*[!/]?\s*(\w+)\s*(.*)", text, re.S)
    cmd, rest = (m[1].lower(), m[2].strip()) if m else ("", "")
    if cmd not in ("book", "scan", "at", "unbook"): return None
    start, prefix = None, cmd
    if cmd == "at":
        a = re.match(r"(\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?)\s+(.+)", rest, re.I | re.S)
        if not a: raise ValueError("Use: at 7:00 PM slot1 ; slot2")
        t = parse_time(a[1])
        start = datetime.now().replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        prefix, rest = f"at {t:%H:%M}", a[2]
    jobs = [parse(x.strip()) for x in re.split(r"[;\n]", rest) if x.strip()]
    if not 0 < len(jobs) <= MAX_SLOTS: raise ValueError(f"Give 1 to {MAX_SLOTS} slots.")
    return {"jobs": jobs, "failed": [], "start": start, "prefix": prefix,
            "button": "Cancel" if cmd == "unbook" else "Book Now",
            "repeat": cmd in ("scan", "at")}

sending = set()

def notify(bot, text, photo=None):
    """Sends in the background so booking carries on."""
    t = asyncio.create_task(send(bot, text, photo))
    sending.add(t)
    t.add_done_callback(sending.discard)

async def finish(bot, b):
    global batch
    done = "booked" if b["button"] == "Book Now" else "unbooked"
    left = "\n".join(j["text"] for j in b["failed"] + b["jobs"])
    batch = None
    save(None)
    await asyncio.gather(*sending)  # screenshots first
    await send(bot, f"Finished. Not {done}:\n{left}" if left else f"Finished. All {done}.")

async def book_once(bot, page, b):
    """One refresh and at most one click."""
    await load(page, b["jobs"])
    clicked = await click_first(page, b["jobs"], b["button"])
    if not clicked: return False
    job, i = clicked
    state, shot = await verify(page, job, i, b["button"])
    if state == "done":
        word = "Booked" if b["button"] == "Book Now" else "Unbooked"
        notify(bot, f"✅ {word}: {job['text']}", shot)
    elif state == "failed" and b["repeat"] and job["tries"] < MAX_TRIES:
        b["jobs"].append(job)  # button still there, so try again
        await asyncio.sleep(EVERY)
    else:
        b["failed"].append(job)
        notify(bot, f"⚠️ Not confirmed, check manually: {job['text']}", shot)
    if batch is b: save(b)
    return True

async def pause(seconds):
    """Sleeps, but wakes at once when a command arrives."""
    try: await asyncio.wait_for(wake.wait(), max(0, seconds))
    except asyncio.TimeoutError: pass
    wake.clear()

async def worker(app):
    """Owns one logged-in browser for the whole run."""
    bot, loop = app.bot, asyncio.get_running_loop()
    end = loop.time() + RUN_MINUTES * 60 if RUN_MINUTES else float("inf")
    errors, last, greeted = 0, 0, False
    async with async_playwright() as p:
        browser = page = None
        while loop.time() < end:
            b = batch
            try:
                if not page:
                    browser, page = await open_session(p)
                    last = 0
                    if not greeted: await send(bot, "Logged in. Ready for commands.")
                    greeted = True
                wait = (b["start"] - datetime.now()).total_seconds() if b and b["start"] else 0
                if not b or wait > 0:   # idle: stay logged in
                    if loop.time() - last >= KEEPALIVE:
                        await load(page, [])
                        last = loop.time()
                    errors = 0
                    await pause(min(KEEPALIVE, wait) if b else KEEPALIVE)
                    continue
                tick = loop.time()
                clicked = await book_once(bot, page, b)
                errors, last = 0, loop.time()
                if batch is not b: continue  # stopped
                if not b["jobs"] or (not b["repeat"] and not clicked):
                    await finish(bot, b)
                elif not clicked:
                    await pause(EVERY - (loop.time() - tick))
            except Exception as e:
                errors += 1
                print("error:", e)
                if errors == 2: notify(bot, f"Problem, retrying: {str(e)[:200]}")
                if isinstance(e, Busy) and page:  # stay logged in, back off a little
                    await asyncio.sleep(min(errors, 10))
                    continue
                if browser:
                    try: await browser.close()
                    except Exception: pass
                browser = page = None
                if b and batch is b and not b["repeat"] and errors >= 10:
                    await finish(bot, b)
                slowest = 30 if isinstance(e, Busy) or errors < 5 else 300
                await asyncio.sleep(min(3 * 2 ** min(errors - 1, 7), slowest) if errors > 1 else 1)
        if browser: await browser.close()
    await asyncio.gather(*sending)
    if batch: await send(bot, "Restarting. Your command will resume.")
    app.stop_running()

HELP = """book / scan / unbook slot1 ; slot2
Example: scan module @8 1851 ; viva @10 1611 ; CIA I @1 4731 #25-12-2026
@8 = 8:00, @10 = 10:00 or 9:45, @1 = 1:00 or 1:15
book = try once, scan = keep refreshing, unbook = cancel
at 7:00 PM slot1 ; slot2
status, stop"""

async def on_message(update, context):
    global batch
    msg = update.message
    if not msg or msg.chat_id != CHAT_ID: return
    word = msg.text.strip().lstrip("!/ ").lower()
    if word == "stop":
        if batch: batch["jobs"].clear()
        batch = None
        save(None)
        wake.set()
        return await msg.reply_text("Stopped. Still logged in.")
    if word == "status":
        left = "\n".join(j["text"] for j in batch["jobs"]) if batch else "none"
        return await msg.reply_text(f"Alive. Waiting for:\n{left}")
    try: new = make_batch(msg.text)
    except ValueError as e: return await msg.reply_text(str(e))
    if not new: return await msg.reply_text(HELP)
    if batch: return await msg.reply_text("Already running. Send stop first.")
    batch = new
    save(batch)
    wake.set()
    await msg.reply_text("Started:\n" + "\n".join(j["text"] for j in new["jobs"]))

async def start_worker(app):
    global batch
    try:
        with open(STATE) as f: batch = make_batch(f.read())
    except (FileNotFoundError, ValueError): pass
    app.bot_data["worker"] = asyncio.create_task(worker(app))

async def stop_worker(app):
    app.bot_data["worker"].cancel()

if __name__ == "__main__":
    app = Application.builder().token(TOKEN).post_init(start_worker).post_stop(stop_worker).build()
    app.add_handler(MessageHandler(filters.TEXT, on_message))
    app.run_polling()
