import asyncio, os, re
from datetime import datetime, timedelta
from playwright.async_api import async_playwright
from telegram.ext import Application, MessageHandler, filters

TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = int(os.environ["CHAT_ID"])
REG_NO, PASSWORD = os.environ["REG_NO"], os.environ["PASSWORD"]
PURPOSE = "To attend the scheduled session"
URL = "https://learner.saveetha.in/academicevents/event-booking/"
EVERY = 5        # seconds between checks when the portal is working
MAX_SLOTS = 10
CARDS = "div.card.shadow-sm.border-0.h-100"
task = None
pending = []

class Busy(Exception):
    pass

def parse_time(s):
    s = s.upper().replace(" ", "").replace(".", "")
    for f in ("%I:%M%p", "%I%p", "%H:%M"):
        try: return datetime.strptime(s, f)
        except ValueError: pass
    raise ValueError(f"Bad time: {s}")

def parse(item):
    name = re.split(r"[@$#]", item)[0].strip()
    mods = {s: v.strip() for s, v in re.findall(r"([@$#])\s*([^@$#]+)", item)}
    t = parse_time(mods["@"]) if "@" in mods else None
    d = None
    if "#" in mods:
        s = mods["#"].lower()
        if s in ("today", "tomorrow"): d = datetime.now() + timedelta(days=s == "tomorrow")
        else: d = datetime.strptime(s, "%d-%m-%Y")
    if not name: raise ValueError("Slot name missing")
    return {"name": name, "time": t, "venue": mods.get("$"), "date": d, "text": item}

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
        for card, text in zip(cards, texts):
            btn = card.locator(f"button:has-text('{button}')")
            if not matches(text, job) or not await btn.count(): continue
            box = card.locator("input[placeholder='Purpose for attending']")
            if await box.count(): await box.fill(PURPOSE)
            jobs.remove(job)  # never click twice for the same request
            try:
                await btn.first.click()
                await page.wait_for_load_state("networkidle")
                await page.wait_for_timeout(800)
                unsure = await is_down(page)
            except Exception:
                unsure = True
            note = "Portal error after click, check manually" if unsure else f"Clicked {button}, check to confirm"
            return f"{job['text']}: {note}"
    return None

async def run(bot, button, repeat, start):
    errors = 0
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
                await load(page, pending)
                result = await click_first(page, pending, button)
                errors = 0
                if result:
                    try: await bot.send_photo(CHAT_ID, await page.screenshot(), caption=result[:1000])
                    except Exception: await bot.send_message(CHAT_ID, result)
                    continue
                if not repeat: break
                await asyncio.sleep(EVERY)
            except Exception as e:
                errors += 1
                print("error:", e)
                if errors == 1:
                    try: await bot.send_message(CHAT_ID, f"Problem, retrying: {str(e)[:200]}")
                    except Exception: pass
                if browser: await browser.close()
                browser = page = None
                limit = 10 if not repeat else None if isinstance(e, Busy) else 5
                if limit and errors >= limit: break
                await asyncio.sleep(min(3 * 2 ** min(errors - 1, 4), 30))
        if browser: await browser.close()
    left = "\n".join(j["text"] for j in pending)
    await bot.send_message(CHAT_ID, f"Finished. Not booked:\n{left}" if left else "Finished. All slots clicked.")

async def on_message(update, context):
    global task, pending
    msg = update.message
    if not msg or msg.chat_id != CHAT_ID: return
    parts = msg.text.strip().split(None, 1)
    cmd, rest = parts[0].lower(), parts[1] if len(parts) > 1 else ""
    running = task is not None and not task.done()

    if cmd in ("!book", "!scan", "!at", "!unbook"):
        if running: return await msg.reply_text("Already running. Send !stop first.")
        start = None
        try:
            if cmd == "!at":
                m = re.match(r"\s*(\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?)\s+(.+)", rest, re.I | re.S)
                if not m: raise ValueError("Use: !at 7:00 PM slot1 ; slot2")
                t = parse_time(m[1])
                start = datetime.now().replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
                rest = m[2]
            jobs = [parse(x.strip()) for x in re.split(r"[;\n]", rest) if x.strip()]
        except ValueError as e:
            return await msg.reply_text(str(e))
        if not 0 < len(jobs) <= MAX_SLOTS:
            return await msg.reply_text(f"Give 1 to {MAX_SLOTS} slots.")
        pending = jobs
        button = "Cancel" if cmd == "!unbook" else "Book Now"
        task = asyncio.create_task(run(context.bot, button, cmd in ("!scan", "!at"), start))
        await msg.reply_text(f"Started {cmd[1:]} for {len(jobs)} slot(s).")
    elif cmd == "!stop":
        if running: task.cancel()
        await msg.reply_text("Stopped.")
    elif cmd == "!status":
        left = "\n".join(j["text"] for j in pending) if running else "none"
        await msg.reply_text(f"Alive. Waiting for:\n{left}")
    else:
        await msg.reply_text("!book, !scan, !unbook: slot1 ; slot2\n!at 7:00 PM slot1 ; slot2\n!status, !stop")

app = Application.builder().token(TOKEN).build()
app.add_handler(MessageHandler(filters.TEXT, on_message))
app.run_polling(drop_pending_updates=True)
