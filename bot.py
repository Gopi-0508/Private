import asyncio, os, re
from datetime import datetime, timedelta
from playwright.async_api import async_playwright
from telegram.ext import Application, MessageHandler, filters

TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = int(os.environ["CHAT_ID"])
REG_NO, PASSWORD = os.environ["REG_NO"], os.environ["PASSWORD"]
PURPOSE = "To attend the scheduled session"
URL = "https://learner.saveetha.in/academicevents/event-booking/"
EVERY = 1        # seconds between refreshes (slower if the page takes longer)
MAX_SLOTS = 10
MAX_TRIES = 3    # clicks per slot if the portal does not accept the booking
CARDS = "div.card.shadow-sm.border-0.h-100"
# Your short timings: @8, @10, @1 (24-hour start hour -> real start time)
SESSIONS = {8: (8, 0), 10: (9, 45), 13: (13, 15)}
task = None
pending = []

class Busy(Exception):
    pass

def parse_time(s, short=True):
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?\s*", s, re.I)
    if not m: raise ValueError(f"Bad time: {s}")
    hour, minute, ap = int(m[1]), m[2], (m[3] or "").lower()
    if ap: hour = hour % 12 + (12 if ap[0] == "p" else 0)
    elif hour < 7: hour += 12          # @1 means 1 PM
    if minute is None and short and hour in SESSIONS:
        hour, minute = SESSIONS[hour]
    return datetime(1900, 1, 1, hour, int(minute or 0))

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
        t = parse_time(m[1])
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
        clock = f"{t.hour % 12 or 12}" + (f":{t.minute:02d}" if t.minute else "")
        ap = "a" if t.hour < 12 else "p"
        if not re.search(rf"(?<![\d:]){clock} {ap}\.m\.\s*[-–]", text): return False
    if venue and not re.search(rf"venue:\s*{re.escape(venue.lower())}(?!\w)", text): return False
    if d and f"{d:%b} {d.day}, {d.year}".lower() not in text: return False
    return True

async def is_down(page):
    return bool(re.match(r"\s*(429|50\d)\b", await page.title()))

async def goto(page):
    r = await page.goto(URL, wait_until="domcontentloaded")
    if r and (r.status == 429 or r.status >= 500):
        raise Busy(f"Portal returned {r.status}")

async def open_session(p):
    browser = await p.chromium.launch()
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
        new_page.on("dialog", lambda x: asyncio.create_task(x.accept()))
        await goto(new_page)
        return browser, new_page
    except BaseException:
        await browser.close()
        raise

async def load(page, jobs):
    """Refreshes the booking page (same tab, same login)."""
    await goto(page)
    if await page.locator("#id_password").count(): raise RuntimeError("Logged out")
    dates = [j["date"] for j in jobs if j["date"]]
    if dates:
        last = max(dates + [datetime.now() + timedelta(days=7)])
        await page.locator("label:has-text('To Date')").locator("..").locator("input").fill(f"{last:%Y-%m-%d}")
    for _ in range(2):  # Apply must be pressed twice
        await page.click("button:has-text('Apply')")
        await page.wait_for_load_state("networkidle")
        await page.wait_for_timeout(500)
        if await is_down(page): raise Busy("Portal busy")

async def click_first(page, jobs, button):
    """Clicks the first card that matches any waiting slot."""
    cards = await page.locator(CARDS).all()
    texts = [await c.inner_text() for c in cards]
    for job in jobs:
        for i, (card, text) in enumerate(zip(cards, texts)):
            btn = card.locator(f"button:has-text('{button}')")
            if not matches(text, job) or not await btn.count(): continue
            if not await btn.first.is_enabled(): continue  # full or closed
            box = card.locator("input[placeholder='Purpose for attending']")
            if await box.count(): await box.fill(PURPOSE)
            jobs.remove(job)
            job["tries"] += 1
            try:
                await btn.first.click()
                await page.wait_for_load_state("networkidle")
                await page.wait_for_timeout(800)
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

async def run(bot, button, repeat, start):
    errors, failed = 0, []
    done_word = "Booked" if button == "Book Now" else "Unbooked"
    loop = asyncio.get_running_loop()
    if start:
        await asyncio.sleep(max(0, (start - datetime.now()).total_seconds() - 60))
    async with async_playwright() as p:
        browser = page = None
        while pending:
            try:
                if not page: browser, page = await open_session(p)
                if start:  # logged in early, now wait for the exact time
                    await asyncio.sleep(max(0, (start - datetime.now()).total_seconds()))
                    start = None
                tick = loop.time()
                await load(page, pending)
                clicked = await click_first(page, pending, button)
                errors = 0
                if clicked:
                    job, i = clicked
                    state, shot = await verify(page, job, i, button)
                    if state == "done":
                        await send(bot, f"✅ {done_word}: {job['text']}", shot)
                    elif state == "failed" and repeat and job["tries"] < MAX_TRIES:
                        pending.append(job)  # button still there, so try again
                        await asyncio.sleep(EVERY)
                    else:
                        failed.append(job)
                        await send(bot, f"⚠️ Not confirmed, check manually: {job['text']}", shot)
                    continue
                if not repeat: break
                await asyncio.sleep(max(0, EVERY - (loop.time() - tick)))
            except Exception as e:
                errors += 1
                print("error:", e)
                if errors == 1: await send(bot, f"Problem, retrying: {str(e)[:200]}")
                if browser: await browser.close()
                browser = page = None
                limit = 10 if not repeat else None if isinstance(e, Busy) else 5
                if limit and errors >= limit: break
                await asyncio.sleep(min(3 * 2 ** min(errors - 1, 4), 30))
        if browser: await browser.close()
    left = "\n".join(j["text"] for j in failed + pending)
    await send(bot, f"Finished. Not {done_word.lower()}:\n{left}" if left else f"Finished. All {done_word.lower()}.")

HELP = """book / scan / unbook slot1 ; slot2
Example: scan module @8 1851 ; viva @10 1611 ; CIA I @1 4731 #25-12-2026
@8 = 8:00, @10 = 9:45, @1 = 1:15
book = try once, scan = keep refreshing, unbook = cancel
at 7:00 PM slot1 ; slot2
status, stop"""

async def on_message(update, context):
    global task, pending
    msg = update.message
    if not msg or msg.chat_id != CHAT_ID: return
    # Works with "scan ...", "!scan ..." and "! scan ..."
    m = re.match(r"\s*[!/]?\s*(\w+)\s*(.*)", msg.text, re.S)
    cmd, rest = (m[1].lower(), m[2].strip()) if m else ("", "")
    running = task is not None and not task.done()

    if cmd in ("book", "scan", "at", "unbook"):
        if running: return await msg.reply_text("Already running. Send stop first.")
        start = None
        try:
            if cmd == "at":
                a = re.match(r"(\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?)\s+(.+)", rest, re.I | re.S)
                if not a: raise ValueError("Use: at 7:00 PM slot1 ; slot2")
                t = parse_time(a[1], short=False)
                start = datetime.now().replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
                rest = a[2]
            jobs = [parse(x.strip()) for x in re.split(r"[;\n]", rest) if x.strip()]
        except ValueError as e:
            return await msg.reply_text(str(e))
        if not 0 < len(jobs) <= MAX_SLOTS:
            return await msg.reply_text(f"Give 1 to {MAX_SLOTS} slots.")
        pending = jobs
        button = "Cancel" if cmd == "unbook" else "Book Now"
        task = asyncio.create_task(run(context.bot, button, cmd in ("scan", "at"), start))
        lines = [" | ".join(filter(None, [
            j["name"],
            j["time"] and f"{j['time']:%I:%M %p}",
            j["venue"] and f"venue {j['venue']}",
            j["date"] and f"{j['date']:%d-%m-%Y}",
        ])) for j in jobs]
        await msg.reply_text(f"Started {cmd}:\n" + "\n".join(lines))
    elif cmd == "stop":
        if running: task.cancel()
        await msg.reply_text("Stopped.")
    elif cmd == "status":
        left = "\n".join(j["text"] for j in pending) if running else "none"
        await msg.reply_text(f"Alive. Waiting for:\n{left}")
    else:
        await msg.reply_text(HELP)

if __name__ == "__main__":
    app = Application.builder().token(TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT, on_message))
    app.run_polling(drop_pending_updates=True)
