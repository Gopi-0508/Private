import asyncio, os, re
from datetime import datetime, timedelta
from playwright.async_api import async_playwright
from telegram.ext import Application, MessageHandler, filters

TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = int(os.environ["CHAT_ID"])
REG_NO, PASSWORD = os.environ["REG_NO"], os.environ["PASSWORD"]
EVENT = os.getenv("EVENT_LABEL", "")  # empty = keep Event Term on "All"
PURPOSE = "To attend the scheduled session"  # change this text if you like
URL = "https://learner.saveetha.in/academicevents/event-booking/"
EVERY = 30  # seconds between checks
CARDS = "div.card.shadow-sm.border-0.h-100"
tasks = {}

def parse(rest):
    """<keyword> [@ 10:00 AM] [$ venue] [# DD-MM-YYYY|today|tomorrow]"""
    kw = re.split(r"[@$#]", rest)[0].strip()
    mods = {s: v.strip() for s, v in re.findall(r"([@$#])\s*([^@$#]+)", rest)}
    t = d = None
    if "@" in mods:
        s = mods["@"].upper().replace(" ", "").replace(".", "")
        for f in ("%I:%M%p", "%I%p", "%H:%M"):
            try: t = datetime.strptime(s, f); break
            except ValueError: pass
        if not t: raise ValueError("Bad time")
    if "#" in mods:
        s = mods["#"].lower()
        if s in ("today", "tomorrow"): d = datetime.now() + timedelta(days=s == "tomorrow")
        else: d = datetime.strptime(s, "%d-%m-%Y")
    if not kw: raise ValueError("Keyword missing")
    return kw, t, mods.get("$"), d

def matches(text, kw, t, venue, d):
    text = " ".join(text.split()).lower()
    if not re.search(rf"(?<!\w){re.escape(kw.lower())}(?!\w)", text): return False
    if t:
        clock = f"{t.hour % 12 or 12}" + (f":{t.minute:02d}" if t.minute else "")
        ap = "a" if t.hour < 12 else "p"
        if not re.search(rf"(?<![\d:]){clock} {ap}\.m\.\s*[-–]", text): return False
    if venue and not re.search(rf"venue:\s*{re.escape(venue.lower())}(?!\w)", text): return False
    if d and f"{d:%b} {d.day}, {d.year}".lower() not in text: return False
    return True

async def open_session(p):
    browser = await p.chromium.launch()
    try:
        context = await browser.new_context()
        context.set_default_timeout(20000)
        page = await context.new_page()

        # 1. Sign in
        await page.goto(URL, wait_until="domcontentloaded")
        await page.fill("#id_username", REG_NO)
        await page.fill("#id_password", PASSWORD)
        await page.click("button[type=submit]")
        try:
            await page.wait_for_selector("#id_password", state="detached")
        except Exception:
            raise RuntimeError("Login failed. Check the REG_NO and PASSWORD secrets.")
        await page.wait_for_load_state("networkidle")

        # 2. On the welcome page, click Learner Portal
        link = page.get_by_text("Learner Portal").last
        if "accounts.saveetha.in" in page.url and await link.count():
            await link.click()
            await page.wait_for_timeout(4000)

        # 3. Open the booking page in a new tab and close the others
        new_page = await context.new_page()
        for old in context.pages:
            if old != new_page:
                await old.close()
        new_page.on("dialog", lambda x: asyncio.create_task(x.accept()))
        await new_page.goto(URL, wait_until="domcontentloaded")
        await new_page.wait_for_load_state("networkidle")

        if not await new_page.locator("select").count():
            where = new_page.url.split("?")[0]
            raise RuntimeError(f"Booking page did not open. Bot ended up at {where}")
        return browser, new_page
    except Exception:
        try: await context.pages[-1].screenshot(path="error.png")
        except Exception: pass
        await browser.close()
        raise

async def search(page, kw, d):
    await page.goto(URL, wait_until="domcontentloaded")
    if await page.locator("#id_password").count(): raise RuntimeError("Logged out")

    if EVENT:
        await page.locator("select").first.select_option(label=EVENT)

    if d:
        for label in ("From Date", "To Date"):
            await page.locator(f"label:has-text('{label}')").locator("..").locator("input").fill(f"{d:%Y-%m-%d}")

    await page.locator("label:has-text('Event Title')").locator("..").locator("input").fill(kw)

    # The filter needs Apply pressed two times
    for _ in range(2):
        await page.click("button:has-text('Apply')")
        await page.wait_for_load_state("networkidle")
        await page.wait_for_timeout(1500)

async def act(page, args, button):
    """Clicks `button` on the first matching card. Returns True if clicked."""
    kw, t, venue, d = args
    await search(page, kw, d)
    for card in await page.locator(CARDS).all():
        if not matches(await card.inner_text(), kw, t, venue, d): continue
        btn = card.locator(f"button:has-text('{button}')")
        if not await btn.count(): continue
        purpose = card.locator("input[placeholder='Purpose for attending']")
        if await purpose.count(): await purpose.fill(PURPOSE)
        await btn.first.click()
        await page.wait_for_load_state("networkidle")
        await page.wait_for_timeout(1000)
        return True
    return False

async def run(bot, args, button="Book Now", repeat=False):
    kw, fails = args[0], 0
    async with async_playwright() as p:
        browser = page = None
        while True:
            try:
                if not page: browser, page = await open_session(p)
                if await act(page, args, button):
                    await bot.send_photo(CHAT_ID, await page.screenshot(full_page=True),
                        caption=f"Clicked '{button}' for {kw}. Check the screenshot to confirm.")
                    break
                fails = 0
                if not repeat:
                    await bot.send_message(CHAT_ID, f"No matching '{button}' for {kw}."); break
            except Exception as e:
                fails += 1
                print("error:", e)
                if fails == 1:
                    try:
                        shot = await page.screenshot() if page else open("error.png", "rb").read()
                        await bot.send_photo(CHAT_ID, shot)
                    except Exception: pass
                if browser: await browser.close()
                browser = page = None
                if not repeat or fails >= 5:
                    await bot.send_message(CHAT_ID, f"Stopped {kw}: {str(e)[:300]}"); break
            await asyncio.sleep(EVERY)
        if browser: await browser.close()

async def on_message(update, context):
    msg = update.message
    if not msg or msg.chat_id != CHAT_ID: return
    cmd, _, rest = msg.text.strip().partition(" ")
    cmd, key = cmd.lower(), rest.strip().lower()
    for k in [k for k, v in tasks.items() if v.done()]: del tasks[k]
    if cmd in ("!book", "!scan", "!unbook"):
        try: args = parse(rest)
        except ValueError as e: return await msg.reply_text(str(e))
        name = args[0].lower()
        if name in tasks: return await msg.reply_text(f"Already running. Use !stop {name}")
        button = "Cancel" if cmd == "!unbook" else "Book Now"
        tasks[name] = asyncio.create_task(run(context.bot, args, button, cmd == "!scan"))
        await msg.reply_text(f"Started {cmd[1:]}: {args[0]}")
    elif cmd == "!stop":
        names = list(tasks) if key == "all" else [key] if key in tasks else []
        for n in names: tasks.pop(n).cancel()
        await msg.reply_text(f"Stopped {len(names)} task(s).")
    elif cmd in ("!status", "!progress"):
        await msg.reply_text("Alive. Tasks: " + (", ".join(tasks) or "none"))
    else:
        await msg.reply_text("!book !scan !unbook !stop !status\nFormat: !scan name @ 10:00 AM $ 5511 # 25-12-2026")

app = Application.builder().token(TOKEN).build()
app.add_handler(MessageHandler(filters.TEXT, on_message))
app.run_polling(drop_pending_updates=True)
