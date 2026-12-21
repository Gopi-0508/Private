import com.google.gson.*;
import com.microsoft.playwright.*;
import com.microsoft.playwright.options.*;
import java.io.ByteArrayOutputStream;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.*;
import java.time.Duration;
import java.util.*;
import java.util.regex.Pattern;

/** Java version: !book / !scan <slot name> [$ venue], !stop, !status. Single thread. */
public class Bot {
    static final String TOKEN = System.getenv("BOT_TOKEN"), CHAT = System.getenv("CHAT_ID");
    static final String API = "https://api.telegram.org/bot" + TOKEN + "/";
    static final String URL = "https://learner.saveetha.in/academicevents/event-booking/";
    static final String EVENT = Optional.ofNullable(System.getenv("EVENT_LABEL")).orElse("25-26-EVENTDAY-04");
    static final HttpClient http = HttpClient.newHttpClient();
    static final Map<String, String[]> scans = new LinkedHashMap<>(); // key -> {name, venue}
    static Page page;

    public static void main(String[] a) throws Exception {
        try (Playwright pw = Playwright.create(); Browser browser = pw.chromium().launch()) {
            long offset = 0;
            for (JsonElement u : updates(-1)) offset = u.getAsJsonObject().get("update_id").getAsLong() + 1;
            while (true) {
                try {
                    for (JsonElement u : updates(offset)) {
                        offset = u.getAsJsonObject().get("update_id").getAsLong() + 1;
                        handle(u.getAsJsonObject(), browser);
                    }
                    for (String key : new ArrayList<>(scans.keySet())) {
                        if (tryBook(browser, scans.get(key))) scans.remove(key);
                    }
                } catch (Exception e) {
                    System.out.println("Error: " + e.getClass().getSimpleName());
                    if (page != null) page.context().close();
                    page = null; // log in again next round
                }
                Thread.sleep(3000);
            }
        }
    }

    static void handle(JsonObject u, Browser browser) throws Exception {
        JsonObject m = u.getAsJsonObject("message");
        if (m == null || !m.has("text") || !m.getAsJsonObject("chat").get("id").getAsString().equals(CHAT)) return;
        String[] p = m.get("text").getAsString().trim().split("\\s+", 2);
        String cmd = p[0].toLowerCase(), rest = p.length > 1 ? p[1].trim() : "";
        if (cmd.equals("!book") || cmd.equals("!scan")) {
            if (rest.contains("@") || rest.contains("#")) { say("Java bot supports only $ venue. Use Python for @ and #."); return; }
            String[] q = rest.split("\\$", 2);
            String[] job = {q[0].trim(), q.length > 1 ? q[1].trim() : ""};
            if (job[0].isEmpty()) { say("Slot name missing"); return; }
            if (cmd.equals("!scan")) { scans.put(job[0].toLowerCase(), job); say("Scanning " + job[0]); }
            else if (!tryBook(browser, job)) say("No open slot for " + job[0]);
        } else if (cmd.equals("!stop")) {
            if (rest.equalsIgnoreCase("all")) scans.clear(); else scans.remove(rest.toLowerCase());
            say("Active scans: " + scans.keySet());
        } else say("Alive. Active scans: " + scans.keySet());
    }

    static void login(Browser browser) {
        page = browser.newContext().newPage();
        page.setDefaultTimeout(15000);
        page.onDialog(Dialog::accept);
        page.navigate(URL);
        page.fill("#id_username", System.getenv("REG_NO"));
        page.fill("#id_password", System.getenv("PASSWORD"));
        page.click("button[type=submit]");
        page.waitForLoadState(LoadState.NETWORKIDLE);
    }

    static boolean tryBook(Browser browser, String[] job) throws Exception {
        if (page == null) login(browser);
        page.navigate(URL);
        if (page.locator("#id_password").count() > 0) throw new IllegalStateException("Logged out");
        page.selectOption("select", new SelectOption().setLabel(EVENT));
        page.fill("input[placeholder='Search by slot name']", job[0]);
        page.click("button:has-text('Apply')");
        page.waitForLoadState(LoadState.NETWORKIDLE);
        page.waitForTimeout(700);
        for (Locator card : page.locator("div.card.shadow-sm.border-0.h-100").all()) {
            String text = card.innerText().replaceAll("\\s+", " ").toLowerCase();
            if (!Pattern.compile("(?<!\\w)" + Pattern.quote(job[0].toLowerCase()) + "(?!\\w)").matcher(text).find()) continue;
            if (!job[1].isEmpty() && !Pattern.compile("venue:\\s*" + Pattern.quote(job[1].toLowerCase()) + "(?!\\w)").matcher(text).find()) continue;
            Locator btn = card.locator("button:has-text('Book Now')");
            if (btn.count() == 0) continue;
            Locator purpose = card.locator("input[placeholder='Purpose for attending']");
            if (purpose.count() > 0) purpose.fill("Purpose for attending");
            btn.first().click();
            page.waitForLoadState(LoadState.NETWORKIDLE);
            page.waitForTimeout(1000);
            photo(page.screenshot(new Page.ScreenshotOptions().setFullPage(true)), "Clicked Book Now for " + job[0] + ". Check to confirm.");
            return true;
        }
        return false;
    }

    static JsonArray updates(long offset) throws Exception {
        HttpRequest r = HttpRequest.newBuilder(URI.create(API + "getUpdates?offset=" + offset)).timeout(Duration.ofSeconds(20)).build();
        return JsonParser.parseString(http.send(r, HttpResponse.BodyHandlers.ofString()).body()).getAsJsonObject().getAsJsonArray("result");
    }

    static void say(String text) throws Exception {
        String q = "sendMessage?chat_id=" + CHAT + "&text=" + URLEncoder.encode(text, "UTF-8");
        http.send(HttpRequest.newBuilder(URI.create(API + q)).build(), HttpResponse.BodyHandlers.discarding());
    }

    static void photo(byte[] png, String caption) throws Exception {
        String b = "----slotbot";
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        out.write(("--" + b + "\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n" + CHAT + "\r\n--" + b
            + "\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n" + caption + "\r\n--" + b
            + "\r\nContent-Disposition: form-data; name=\"document\"; filename=\"slot.png\"\r\nContent-Type: image/png\r\n\r\n").getBytes("UTF-8"));
        out.write(png);
        out.write(("\r\n--" + b + "--\r\n").getBytes("UTF-8"));
        HttpRequest r = HttpRequest.newBuilder(URI.create(API + "sendDocument"))
            .header("Content-Type", "multipart/form-data; boundary=" + b)
            .POST(HttpRequest.BodyPublishers.ofByteArray(out.toByteArray())).build();
        http.send(r, HttpResponse.BodyHandlers.discarding());
    }
}
