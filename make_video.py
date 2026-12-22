"""Scam Alert USA - automatic scam-awareness YouTube Shorts.

  1. Gemini writes the script in one of 3 rotating formats (phone text + red flags, story with
     real photos from Wikimedia Commons, "3 scams to watch")
  2. A second Gemini pass fact-checks every claim; anything but a style note blocks the video
  3. Edge TTS records the voice with word timings
  4. Every scene is drawn here (phone mock-up, red flags, what to do, Scam Checker Pro)
  5. ffmpeg joins the scenes, adds captions and generated music; upload via the YouTube API

  python make_video.py short     -> output/video.mp4 + output/meta.json
  python make_video.py upload    -> uploads output/video.mp4 to the channel
  TEST_MODE=1 python make_video.py short   -> offline test (no APIs)
"""
import asyncio
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
WORK = ROOT / "work"
HISTORY_FILE = ROOT / "history.json"

CHANNEL_NAME = os.getenv("CHANNEL_NAME", "Scam Alert USA")
CHECKER_URL = "https://rokadmilan1996.github.io/scam-checker/"
VOICE = os.getenv("TTS_VOICE", "en-US-AndrewNeural")
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = [m for m in [
    os.getenv("GEMINI_MODEL", "").strip(),
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.8-flash",
    "gemini-flash-latest",
] if m]
TEST_MODE = os.getenv("TEST_MODE") == "1"
W, H, FPS = 1080, 1920, 30

NAVY, NAVY2 = (8, 18, 40), (16, 38, 82)
RED, AMBER, GREEN, WHITE = (229, 57, 53), (255, 179, 0), (46, 186, 110), (255, 255, 255)
GREY = (170, 182, 205)
FONT_DIRS = ["/usr/share/fonts/opentype/inter/", str(ROOT / "fonts") + "/"]


def log(*a):
    print(*a, flush=True)


def run(cmd):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(map(str, cmd))[:300]}\n{r.stderr[-1500:]}")
    return r.stdout


# ----------------------------------------------------------------- fonts
WEIGHT_FALLBACK = {"Black": "DejaVuSans-Bold.ttf", "ExtraBold": "DejaVuSans-Bold.ttf",
                   "Bold": "DejaVuSans-Bold.ttf", "SemiBold": "DejaVuSans-Bold.ttf",
                   "Medium": "DejaVuSans.ttf", "Regular": "DejaVuSans.ttf"}
_FONT_CACHE = {}


def font(weight, size):
    key = (weight, size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    for d in FONT_DIRS:
        for name in (f"Inter-{weight}.otf", f"Inter-{weight}.ttf"):
            p = Path(d) / name
            if p.exists():
                _FONT_CACHE[key] = ImageFont.truetype(str(p), size)
                return _FONT_CACHE[key]
    p = Path("/usr/share/fonts/truetype/dejavu") / WEIGHT_FALLBACK[weight]
    _FONT_CACHE[key] = ImageFont.truetype(str(p), int(size * 0.92))
    return _FONT_CACHE[key]


def get_inter():
    """Inter font (OFL) for the runner; falls back to DejaVu if the download fails."""
    if Path(FONT_DIRS[0] + "Inter-Black.otf").exists() or TEST_MODE:
        return
    fdir = ROOT / "fonts"
    fdir.mkdir(exist_ok=True)
    base = "https://github.com/rsms/inter/raw/v3.19/docs/font-files/"
    for w in ["Black", "ExtraBold", "Bold", "SemiBold", "Medium", "Regular"]:
        dst = fdir / f"Inter-{w}.otf"
        if dst.exists():
            continue
        try:
            r = requests.get(base + f"Inter-{w}.otf", timeout=60)
            if r.ok and len(r.content) > 50000:
                dst.write_bytes(r.content)
        except requests.RequestException as e:
            log("  font download failed, using DejaVu:", e)
            return


# ----------------------------------------------------------------- history
def load_history():
    try:
        return json.loads(HISTORY_FILE.read_text())
    except Exception:
        return []


def save_history(items):
    HISTORY_FILE.write_text(json.dumps(items[-1000:], indent=1))


# ----------------------------------------------------------------- 1. script
def gemini(prompt, temperature=0.9, rounds=3):
    for rnd in range(1, rounds + 1):
        try:
            return _gemini_once(prompt, temperature)
        except RuntimeError as e:
            if rnd == rounds:
                raise
            log(f"  {e} - waiting {60 * rnd} s ({rnd}/{rounds - 1})")
            time.sleep(60 * rnd)


def _gemini_once(prompt, temperature):
    last_err = None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {"contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"}}
        for _ in range(2):
            try:
                r = requests.post(url, json=body, timeout=75, headers={"x-goog-api-key": GEMINI_KEY})
                if r.status_code in (400, 403, 404, 429):
                    last_err = f"{model}: {r.status_code} {r.text[:150]}"
                    log("  Gemini", last_err)
                    break
                if r.status_code in (500, 503):
                    last_err = f"{model}: {r.status_code}"
                    time.sleep(15)
                    continue
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(json)?|```$", "", text.strip()).strip()
                log("Gemini model used:", model)
                return json.loads(text)
            except (ValueError, KeyError) as e:
                last_err = f"{model}: bad answer {e}"
            except requests.RequestException as e:
                last_err = f"{model}: {type(e).__name__}"
                break
    raise RuntimeError("Gemini failed. Last error: " + str(last_err))


SCAM_TYPES = [
    "fake USPS / UPS / FedEx package redelivery fee text",
    "fake bank fraud alert text asking to verify a login (Chase, Wells Fargo, Bank of America...)",
    "fake unpaid toll text (E-ZPass, SunPass, state toll agency)",
    "fake Amazon order or account-locked text",
    "IRS or tax refund scam text or email",
    "grandparent / family emergency 'new number' text asking for money",
    "fake job offer by text (task job, $300 a day, move to WhatsApp or Telegram)",
    "fake prize or gift card winner text (Walmart, Costco, Target)",
    "Social Security or Medicare benefit scam text",
    "fake Apple ID / iCloud locked text",
    "fake PayPal or Venmo payment received / refund text",
    "fake Netflix or streaming subscription payment failed text",
    "wrong-number 'Hi, is this Sarah?' romance / crypto investment opener",
    "fake utility shut-off text (electric or water bill)",
    "fake Zelle 'reverse a payment' bank text",
    "fake DMV / driver license or traffic ticket fine text",
    "fake student loan forgiveness text",
    "fake car warranty expiring text",
    "fake package from customs needing a fee",
    "fake 'your Microsoft / Norton subscription renewed' refund email",
]

ALLOWED_STEPS_NOTE = ("The video ALWAYS ends with these fixed, true steps (do not repeat them in your text): "
                      "don't tap or reply; forward the scam text to 7726 (SPAM); report it at "
                      "reportfraud.ftc.gov; delete it.")


def write_script(history):
    recent = [h.get("type", "") for h in history[-12:]]
    choices = [t for t in SCAM_TYPES if t not in recent] or SCAM_TYPES
    stype = random.choice(choices)
    used = "; ".join(h.get("title", "") for h in history[-40:]) or "none yet"
    fix = ""
    for attempt in range(1, 4):
        data = _write_script(stype, used, fix)
        problems = validate(data)
        if problems:
            log(f"  draft {attempt} not usable: {problems}")
            continue
        notes = fact_check(data)
        if notes is None:
            data["type"] = stype
            return data
        log(f"  draft {attempt} failed the fact-check: {notes}")
        fix = ("\nA fact-checker rejected your last draft for these reasons - avoid them completely this time:\n- "
               + "\n- ".join(str(n)[:300] for n in notes[:5]) + "\n")
    raise RuntimeError("Three drafts failed the checks - no video this time")


def _write_script(stype, used, fix=""):
    prompt = f"""You write ONE YouTube Short for "{CHANNEL_NAME}", a channel that teaches American adults, parents and grandparents to spot scams.

THIS VIDEO: {stype}.
Already made (do not repeat the same message): {used}

Make up ONE realistic but FICTIONAL scam message of this kind, like the ones people in the USA really get.
Rules for the fake message:
- 120 to 190 characters, plain SMS style, can name the real brand it pretends to be (USPS, Chase, IRS...).
- If it has a link, invent a look-alike address and write it "defanged" with [.] before the ending, e.g. "usps-redeliver-help[.]com" - never a real working address, never the brand's real domain.
- No real phone numbers: if a number is needed use 555-01xx style.
Then give exactly 3 red flags that a viewer can SEE in that message.

Accuracy: every statement must be true according to official US sources (FTC, FBI IC3, USPS, IRS, SSA, the named company's own security pages). Do not invent statistics, dollar amounts lost, dates or quotes. Never use absolute words like "always", "never", "every", "all" in your own claims - say "usually", "often", "real companies don't ask by text" style wording, or quote the official source ("USPS says it will not text you a link unless you asked for tracking").
{ALLOWED_STEPS_NOTE}
{fix}

VIEWS & RETENTION (very important - viewers swipe away within 2 seconds):
- The hook must hit in the first second: name the brand and the fear ("Got a USPS text about your package?").
- hook_voice: one short, urgent spoken sentence; no greeting, no "hey guys", no channel name.
- Flags: each one a quick, concrete "aha" the viewer can check on their own phone; the strongest flag goes first.
- Keep every spoken line short and punchy (the whole Short should be about 30-40 seconds).
- TITLE (max 55 characters before #shorts): put the brand or scam name people would search for, plus an honest curiosity gap or warning, e.g. "This USPS Text Steals Your Card Number", "The Toll Text Scam Hitting Every State?", "Got This Apple ID Text? Don't Tap It". No lies, no ALL CAPS sentences, at most one emoji.
- It is December: holiday package, gift card and shopping scams are what people are getting most right now - lean into the season when it fits this scam type.

Return JSON only:
{{
 "title": "the title, ends with #shorts",
 "hook": "on-screen hook, max 34 chars, e.g. Got this USPS text?",
 "hook_voice": "one spoken sentence, max 12 words, the first 3 words already name the brand or the fear, ending with: don't tap that link.",
 "sender": "max 30 chars, what the phone shows as sender: a 555-01xx phone number like +1 (555) 013-2291, or a short code like 72301",
 "message": "the fake scam message",
 "message_voice": "one short spoken sentence introducing the message, max 14 words",
 "flags": [
   {{"head": "max 30 chars", "highlight": "EXACT short piece (1-5 words) copied from message", "sub": "max 85 chars, plain English", "voice": "1-2 spoken sentences, max 30 words"}},
   {{"head": "...", "highlight": "...", "sub": "...", "voice": "..."}},
   {{"head": "...", "highlight": "...", "sub": "...", "voice": "..."}}
 ],
 "description": "2-3 helpful sentences about this scam, then 'Sources: <1-3 official sources such as ftc.gov or usps.com pages>'",
 "tags": ["8-12 short tags"]
}}"""
    if TEST_MODE:
        return fake_script()
    return gemini(prompt, temperature=0.95)


def validate(d):
    try:
        msg = d["message"]
        if not (80 <= len(msg) <= 230):
            return "message length"
        if len(d["hook"]) > 40 or len(d["flags"]) != 3:
            return "hook/flags size"
        for f in d["flags"]:
            if f["highlight"] not in msg:
                return f"highlight '{f['highlight']}' not in message"
            if len(f["head"]) > 34 or len(f["sub"]) > 100:
                return "flag text too long"
        if len(d.get("sender", "")) > 30:
            return "sender too long"
        links = re.findall(r"[a-z0-9-]+(?:\.|\[\.\])[a-z]{2,}", msg + " " + d.get("sender", ""), re.I)
        for l in links:
            if "[.]" not in l:
                return f"link not defanged: {l}"
        if re.search(r"\b(?!555)\d{3}[-. )]+\d{3}[-. ]\d{4}\b", msg + d.get("sender", "")):
            if not re.search(r"555[-. ]?01\d\d", msg + d.get("sender", "")):
                return "real-looking phone number"
        return None
    except (KeyError, TypeError) as e:
        return f"missing field {e}"


def fact_check(data):
    """None = OK. Otherwise a list of problems; any note except pure style blocks the video."""
    if TEST_MODE:
        return None
    claims = {k: data.get(k) for k in ("title", "hook", "hook_voice", "message_voice", "flags", "description")}
    prompt = f"""You are a strict fact-checker for a US consumer-protection channel.
Check every factual claim in this Short script about a scam (the scam message itself is fictional on purpose and is NOT a claim).
Compare with official guidance from the FTC, FBI IC3, USPS, IRS, SSA, FCC and the named companies' own security pages.
Flag: wrong facts, invented statistics or numbers, absolute words ("never", "always") that official sources do not support, advice that could hurt someone, or anything misleading.
Do NOT flag style or wording preferences.

SCRIPT:
{json.dumps(claims, ensure_ascii=False, indent=1)}

Return JSON only: {{"ok": true or false, "problems": ["..."], "style_only": true if every problem is only about style}}"""
    try:
        r = gemini(prompt, temperature=0.1)
    except RuntimeError as e:
        return [f"fact-check unavailable: {e}"]
    if isinstance(r, list):
        r = r[0] if r and isinstance(r[0], dict) else {}
    if not isinstance(r, dict) or "ok" not in r:
        return ["fact-check answer unreadable"]
    if r.get("ok") or r.get("style_only"):
        return None
    return r.get("problems") or ["not ok"]


def fake_script():
    return {
        "title": "This USPS text is a SCAM #shorts",
        "hook": "Got this USPS text?",
        "hook_voice": "Got a text saying your USPS package is on hold? Don't tap that link.",
        "sender": "+1 (555) 013-2291",
        "message": "USPS: Your package is on hold due to an incomplete address. Pay a $1.99 redelivery fee within 24 hours: usps-redeliver-help[.]com",
        "message_voice": "Here is the text. It looks real. It is not.",
        "flags": [
            {"head": "The link is NOT usps.com", "highlight": "usps-redeliver-help[.]com",
             "sub": "Real USPS links end in usps.com. This one is a look-alike site.",
             "voice": "First, look at the link. It is not usps dot com. It's a copycat site."},
            {"head": "A tiny $1.99 fee", "highlight": "$1.99",
             "sub": "The fee is bait. The page wants your full card number.",
             "voice": "Second, the tiny fee. It's bait to get your full card details."},
            {"head": "Rush: within 24 hours", "highlight": "within 24 hours",
             "sub": "Pressure stops you from thinking. Slow down and check.",
             "voice": "Third, the rush. A short deadline is there to stop you from thinking."}],
        "description": "Fake USPS redelivery texts ask for a small fee to steal card details.\nSources: usps.com, ftc.gov",
        "tags": ["scam alert", "usps scam", "text scam"],
    }


# ----------------------------------------------------------------- 2. drawing
def wrap(d, text, f, maxw):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=f) <= maxw:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


THEMES = [  # (words in the scam type, emoji, top colour, bottom colour, accent)
    (("usps", "package", "customs"), "\U0001F4E6", (40, 22, 8), (120, 62, 18), (255, 170, 60)),
    (("bank", "zelle"), "\U0001F3E6", (4, 34, 26), (10, 92, 64), (90, 230, 150)),
    (("toll",), "\U0001F697", (6, 30, 44), (12, 96, 120), (80, 220, 240)),
    (("amazon",), "\U0001F6D2", (30, 20, 6), (110, 70, 10), (255, 196, 60)),
    (("irs", "tax"), "\U0001F3DB", (40, 6, 10), (120, 18, 30), (255, 120, 120)),
    (("grandparent", "family"), "\U0001F475", (30, 10, 44), (88, 30, 120), (220, 150, 255)),
    (("job",), "\U0001F4BC", (14, 14, 46), (40, 40, 130), (140, 160, 255)),
    (("prize", "gift card"), "\U0001F381", (44, 6, 34), (130, 18, 92), (255, 120, 200)),
    (("social security", "medicare"), "\U0001FA7A", (6, 24, 50), (20, 70, 140), (120, 190, 255)),
    (("apple", "icloud"), "\U0001F512", (16, 16, 20), (60, 64, 76), (200, 210, 230)),
    (("paypal", "venmo"), "\U0001F4B8", (4, 26, 50), (10, 70, 130), (110, 200, 255)),
    (("netflix", "streaming"), "\U0001F4FA", (24, 4, 6), (90, 10, 16), (255, 90, 90)),
    (("wrong-number", "romance", "crypto"), "\U0001F4AC", (36, 8, 30), (100, 24, 80), (255, 140, 200)),
    (("utility", "electric"), "\U0001F4A1", (34, 30, 4), (100, 86, 8), (255, 230, 80)),
    (("dmv", "traffic", "license"), "\U0001F6A6", (8, 30, 14), (24, 90, 40), (255, 210, 60)),
    (("student loan",), "\U0001F393", (10, 20, 46), (30, 56, 120), (255, 200, 90)),
    (("warranty",), "\U0001F527", (24, 24, 28), (70, 70, 84), (255, 170, 60)),
    (("microsoft", "norton", "subscription renewed"), "\U0001F4BB", (4, 20, 40), (12, 60, 110), (90, 200, 255)),
]
THEME = {"emoji": "\u26A0", "top": NAVY, "bot": NAVY2, "acc": AMBER, "style": 0, "phone": "light", "layout": 0}


def pick_theme(data):
    t = (data.get("type", "") + " " + data.get("title", "")).lower()
    seed = random.Random(data.get("title", "") + data.get("message", ""))
    THEME.update(emoji="\u26A0", top=NAVY, bot=NAVY2, acc=AMBER)
    for words, emo, top, bot, acc in THEMES:
        if any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in words):
            THEME.update(emoji=emo, top=top, bot=bot, acc=acc)
            break
    THEME.update(style=seed.randrange(3), phone=seed.choice(["light", "dark", "blue"]), layout=seed.randrange(3))


EMOJI_FONT = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"


def emoji_img(ch, size):
    try:
        f = ImageFont.truetype(EMOJI_FONT, 109)
    except Exception:
        return None
    im = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((80, 80), ch, font=f, embedded_color=True, anchor="mm")
    box = im.getbbox()
    if not box:
        return None
    im = im.crop(box)
    k = size / max(im.size)
    return im.resize((max(1, int(im.width * k)), max(1, int(im.height * k))), Image.LANCZOS)


def paste_emoji(im, ch, cx, cy, size):
    e = emoji_img(ch, size)
    if e:
        im.paste(e, (int(cx - e.width / 2), int(cy - e.height / 2)), e)
    return e is not None


def bg():
    top, bot, acc = THEME["top"], THEME["bot"], THEME["acc"]
    im = Image.new("RGB", (W, H), top)
    d = ImageDraw.Draw(im)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(top[i] * (1 - t) + bot[i] * t) for i in range(3)))
    faint = tuple(min(255, int(c * 1.15) + 5) for c in bot)
    if THEME["style"] == 0:      # diagonal stripes
        for x in range(-H, W, 90):
            d.line([(x, H), (x + H, 0)], fill=faint, width=18)
    elif THEME["style"] == 1:    # dot grid
        for yy in range(40, H, 80):
            for xx in range(40 + (yy // 80 % 2) * 40, W, 80):
                d.ellipse([xx - 6, yy - 6, xx + 6, yy + 6], fill=faint)
    else:                        # big soft circles
        for cx, cy, r in [(120, 380, 260), (980, 900, 330), (200, 1600, 300)]:
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=faint, width=24)
    d.rounded_rectangle([60, 70, W - 60, 170], 28, fill=tuple(int(c * 0.6) for c in top), outline=acc, width=4)
    d.text((W // 2, 120), "SCAM ALERT USA", font=font("ExtraBold", 46), fill=acc, anchor="mm")
    d.text((W // 2, H - 60), "AI-made explainer · for awareness only", font=font("Medium", 28), fill=GREY, anchor="mm")
    return im, d


def block(d, y, text, f, fill, maxw=920, gap=14, hl_line=False):
    for ln in wrap(d, text, f, maxw):
        if hl_line:
            bw = d.textlength(ln, font=f)
            d.rounded_rectangle([W / 2 - bw / 2 - 18, y - 8, W / 2 + bw / 2 + 18, y + f.size + 14], 14, fill=RED)
        d.text((W // 2, y), ln, font=f, fill=fill, anchor="ma")
        y += f.size + gap
    return y


def fit_font(d, text, weight, size, maxw, max_lines):
    while size > 30:
        f = font(weight, size)
        if len(wrap(d, text, f, maxw)) <= max_lines:
            return f
        size -= 4
    return font(weight, size)


def phone(im, sender, msg, highlight=None):
    d = ImageDraw.Draw(im)
    x0, y0, x1 = 150, 470, 930
    f = font("Medium", 38)
    lines = wrap(d, msg, f, 600)
    if len(lines) > 7:
        f = font("Medium", 33)
        lines = wrap(d, msg, f, 620)
    lh = f.size + 14
    bh = len(lines) * lh + 50
    y1 = y0 + 160 + bh + 70
    pal = {"light": ((242, 244, 248), (225, 228, 235), (25, 28, 36), (60, 66, 80)),
           "dark": ((22, 24, 30), (52, 56, 66), (240, 242, 246), (200, 205, 215)),
           "blue": ((236, 242, 252), (214, 228, 250), (20, 30, 50), (40, 70, 130))}[THEME["phone"]]
    screen, bubble, ink, head = pal
    d.rounded_rectangle([x0, y0, x1, y1], 60, fill=(18, 18, 22), outline=THEME["acc"], width=6)
    d.rounded_rectangle([x0 + 22, y0 + 22, x1 - 22, y1 - 22], 44, fill=screen)
    d.text((W // 2, y0 + 70), sender[:30], font=font("SemiBold", 30), fill=head, anchor="mm")
    d.text((W // 2, y0 + 108), "Text Message · Today", font=font("Regular", 24), fill=(130, 136, 150), anchor="mm")
    bx0, by0 = x0 + 50, y0 + 150
    d.rounded_rectangle([bx0, by0, bx0 + 680, by0 + bh], 34, fill=bubble)
    # highlight: mark the characters of `highlight`, even when it runs over two lines
    flat = " ".join(lines)
    hs = flat.find(" ".join((highlight or "").split())) if highlight else -1
    he = hs + len(" ".join(highlight.split())) if hs >= 0 else -1
    y, pos = by0 + 25, 0
    for ln in lines:
        a, b = max(hs, pos), min(he, pos + len(ln))
        d.text((bx0 + 30, y), ln, font=f, fill=ink)
        if hs >= 0 and a < b:
            hx = bx0 + 30 + d.textlength(ln[:a - pos], font=f)
            hw = d.textlength(ln[a - pos:b - pos], font=f)
            d.rounded_rectangle([hx - 6, y - 4, hx + hw + 6, y + f.size + 8],
                                8, fill=(255, 205, 205), outline=RED, width=4)
            d.text((hx, y), ln[a - pos:b - pos], font=f, fill=(120, 0, 0))
        y += lh
        pos += len(ln) + 1
    return y1


def draw_scenes(data):
    scenes = []
    # 1 hook
    pick_theme(data)
    im, d = bg()
    lay = THEME["layout"]
    if lay == 0:      # big icon, then the question
        paste_emoji(im, THEME["emoji"], W // 2, 420, 300)
        block(d, 640, data["hook"], fit_font(d, data["hook"], "Black", 104, 940, 2), WHITE)
        block(d, 960, "DON'T tap the link.", font("Black", 88), WHITE, hl_line=True)
        block(d, 1180, "Here's how to spot it", font("SemiBold", 48), THEME["acc"])
    elif lay == 1:    # question on top, the fake text below with a SCAM stamp
        block(d, 250, data["hook"], fit_font(d, data["hook"], "Black", 96, 940, 2), WHITE)
        yb = phone(im, data["sender"], data["message"])
        stamp = Image.new("RGBA", (620, 200), (0, 0, 0, 0))
        sd = ImageDraw.Draw(stamp)
        sd.rounded_rectangle([8, 8, 612, 192], 26, outline=RED, width=16)
        sd.text((310, 100), "SCAM", font=font("Black", 140), fill=RED, anchor="mm")
        stamp = stamp.rotate(-14, expand=True, resample=Image.BICUBIC)
        im.paste(stamp, (W // 2 - stamp.width // 2, (470 + yb) // 2 - stamp.height // 2), stamp)
        paste_emoji(im, THEME["emoji"], 900, 470, 150)
        d = ImageDraw.Draw(im)
        block(d, min(yb + 60, 1650), "DON'T tap the link.", font("Black", 80), WHITE, hl_line=True)
    else:             # warning sign + icon side by side, giant words
        paste_emoji(im, "\u26A0", 330, 430, 260)
        paste_emoji(im, THEME["emoji"], 750, 430, 260)
        block(d, 680, data["hook"].upper(), fit_font(d, data["hook"].upper(), "Black", 110, 960, 3), THEME["acc"])
        block(d, 1080, "It's a scam.", font("Black", 100), WHITE, hl_line=True)
        block(d, 1300, "3 signs to spot it", font("Bold", 56), WHITE)
    scenes.append(im)
    # 2 the message
    im, d = bg()
    block(d, 270, "The fake text:", font("ExtraBold", 64), WHITE)
    yb = phone(im, data["sender"], data["message"])
    block(d, yb + 70, "It looks real. It isn't.", font("Bold", 58), THEME["acc"])
    scenes.append(im)
    # 3-5 red flags
    for i, fl in enumerate(data["flags"], 1):
        im, d = bg()
        d.rounded_rectangle([W / 2 - 230, 220, W / 2 + 230, 310], 45, fill=RED)
        d.text((W // 2, 265), f"RED FLAG #{i}", font=font("ExtraBold", 50), fill=WHITE, anchor="mm")
        block(d, 345, fl["head"], fit_font(d, fl["head"], "Black", 66, 960, 1), WHITE)
        yb = phone(im, data["sender"], data["message"], highlight=fl["highlight"])
        block(d, yb + 60, fl["sub"], font("SemiBold", 48), WHITE, maxw=900)
        scenes.append(im)
    # 6 what to do (fixed, true steps)
    im, d = bg()
    block(d, 300, "What to do", font("Black", 96), WHITE)
    steps = ["Don't tap. Don't reply.", "Forward it to 7726 (SPAM).", "Report at reportfraud.ftc.gov", "Delete it."]
    y = 560
    for n, s in enumerate(steps, 1):
        d.ellipse([110, y, 210, y + 100], fill=GREEN)
        d.text((160, y + 50), str(n), font=font("Black", 56), fill=WHITE, anchor="mm")
        for k, ln in enumerate(wrap(d, s, font("Bold", 56), 730)):
            d.text((250, y + 18 + k * 66), ln, font=font("Bold", 56), fill=WHITE)
        y += 210
    scenes.append(im)
    # 7 call to action
    im, d = bg()
    block(d, 420, "Not sure about a text?", font("Black", 84), WHITE)
    d.rounded_rectangle([110, 760, W - 110, 1140], 40, fill=WHITE)
    d.text((W // 2, 860), "Scam Checker Pro", font=font("Black", 72), fill=NAVY, anchor="mm")
    d.text((W // 2, 960), "Paste any text → see the risk", font=font("SemiBold", 46), fill=(60, 70, 95), anchor="mm")
    d.text((W // 2, 1050), "Free · link on our channel page", font=font("Bold", 46), fill=GREEN, anchor="mm")
    block(d, 1300, "Subscribe for a new scam alert every day", font("ExtraBold", 56), THEME["acc"])
    if season_greeting():
        block(d, 1480, season_greeting() + " Stay safe", font("Black", 64), WHITE, hl_line=True)
        paste_emoji(im, "\U0001F384" if "Christmas" in season_greeting() else "\U0001F389", W // 2, 1640, 130)
    scenes.append(im)
    return scenes


# ----------------------------------------------------------------- 2b. more formats (owner 22 Dec 2026:
# "every day different content, not one theme, use real photos too")
FORMATS = ["phone", "story", "top3"]          # rotates video by video

WIDE_SCAM_TYPES = SCAM_TYPES + [
    "phone call from a fake bank 'fraud department' asking you to move money to a 'safe account'",
    "AI voice-clone call that sounds like a family member in trouble",
    "fake tech-support pop-up on the computer with a phone number to call",
    "QR code sticker on a parking meter that leads to a fake payment site",
    "Facebook Marketplace buyer who 'overpays' or asks for a verification code",
    "fake holiday charity donation request",
    "rental listing scam asking for a deposit before you see the home",
    "fake online store from a social media ad that never ships",
    "caller who says you missed jury duty and must pay a fine",
    "card skimmer hidden on a gas pump or ATM",
    "romance scam that turns into a crypto 'investment'",
    "fake 'Google Voice verification code' request",
    "gift card payment demanded by a caller pretending to be a company or agency",
    "fake delivery 'missed package' card left on the door",
    "fake shopping refund or 'overcharge' phone call",
]


def photo_bg(query, used=None):
    """A free photo from Wikimedia Commons for this scene (objects/places), or None."""
    if TEST_MODE or not query:
        return None
    try:
        r = requests.get("https://commons.wikimedia.org/w/api.php", timeout=30,
                         headers={"User-Agent": "ScamAlertUSA/1.0 (github.com/Rokadmilan1996)"},
                         params={"action": "query", "format": "json", "generator": "search",
                                 "gsrsearch": f"{query} filetype:bitmap", "gsrnamespace": 6, "gsrlimit": 15,
                                 "prop": "imageinfo", "iiprop": "url|size|extmetadata|mime", "iiurlwidth": 1300})
        pages = sorted((r.json().get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    except Exception as e:
        log("  photo search failed:", str(e)[:120])
        return None
    for p in pages:
        title = p.get("title", "")
        ii = (p.get("imageinfo") or [{}])[0]
        if ii.get("mime") not in ("image/jpeg", "image/png") or ii.get("width", 0) < 900:
            continue
        if re.search(r"logo|icon|map|diagram|flag|coat of arms|svg|chart|screenshot", title, re.I):
            continue
        if used is not None and title in used:
            continue
        try:
            raw = requests.get(ii.get("thumburl") or ii["url"], timeout=60,
                               headers={"User-Agent": "ScamAlertUSA/1.0"}).content
            from io import BytesIO
            im = Image.open(BytesIO(raw)).convert("RGB")
        except Exception:
            continue
        meta = ii.get("extmetadata") or {}
        artist = re.sub(r"<[^>]+>", "", (meta.get("Artist") or {}).get("value", "")).strip()[:60]
        lic = (meta.get("LicenseShortName") or {}).get("value", "")
        if used is not None:
            used[title] = f"{title.replace('File:', '')} - {artist or 'unknown'} ({lic or 'Wikimedia Commons'})"
        log(f"  photo for '{query}': {title}")
        return im
    return None


PW, PH = 1140, 2027          # photo scenes are drawn a bit bigger and slowly panned


def photo_canvas(photo):
    """Photo filling a PWxPH canvas, darkened so white text stays readable."""
    if photo is None:           # plain gradient in the channel colours (no banner, _brand adds it)
        top, bot = THEME["top"], THEME["bot"]
        im = Image.new("RGB", (PW, PH))
        d = ImageDraw.Draw(im)
        for y in range(PH):
            t = y / PH
            d.line([(0, y), (PW, y)], fill=tuple(int(top[i] * (1 - t) + bot[i] * t) for i in range(3)))
        return im
    k = max(PW / photo.width, PH / photo.height)
    ph = photo.resize((int(photo.width * k) + 1, int(photo.height * k) + 1), Image.LANCZOS)
    x, y = (ph.width - PW) // 2, (ph.height - PH) // 2
    im = ph.crop((x, y, x + PW, y + PH))
    shade = Image.new("L", (PW, PH))
    sd = ImageDraw.Draw(shade)
    for yy in range(PH):        # darker at top and bottom, where the text sits
        t = yy / PH
        sd.line([(0, yy), (PW, yy)], fill=int(150 + 80 * abs(t - 0.45) * 2.2) if t > 0 else 200)
    im = Image.composite(Image.new("RGB", (PW, PH), (0, 0, 0)), im, shade.point(lambda v: min(v, 215)))
    return im


def ptext(d, y, text, f, fill, maxw=940, gap=14, box=None):
    for ln in wrap(d, text, f, maxw):
        if box:
            bw = d.textlength(ln, font=f)
            d.rounded_rectangle([PW / 2 - bw / 2 - 20, y - 10, PW / 2 + bw / 2 + 20, y + f.size + 16], 16, fill=box)
        d.text((PW // 2, y), ln, font=f, fill=fill, anchor="ma", stroke_width=0 if box else 3,
               stroke_fill=(0, 0, 0))
        y += f.size + gap
    return y


def badge(d, text, fill=None):
    fill = fill or RED
    f = font("ExtraBold", 44)
    bw = d.textlength(text, font=f)
    d.rounded_rectangle([PW / 2 - bw / 2 - 34, 240, PW / 2 + bw / 2 + 34, 326], 43, fill=fill)
    d.text((PW // 2, 283), text, font=f, fill=WHITE, anchor="mm")


def write_script_fmt(fmt, history):
    recent = [h.get("type", "") for h in history[-15:]]
    pool = WIDE_SCAM_TYPES if fmt == "story" else SCAM_TYPES
    stype = random.choice([t for t in pool if t not in recent] or pool)
    used = "; ".join(h.get("title", "") for h in history[-40:]) or "none yet"
    fix = ""
    for attempt in range(1, 4):
        if fmt == "story":
            data = _story_script(stype, used, fix)
        else:
            data = _top3_script(used, fix, [h.get("type", "") for h in history[-6:]])
        problems = validate_fmt(fmt, data)
        if problems:
            log(f"  draft {attempt} not usable: {problems}")
            continue
        notes = fact_check_any(data)
        if notes is None:
            data["type"] = stype if fmt == "story" else "top 3: " + ", ".join(s["scam"] for s in data["items"])
            return data
        log(f"  draft {attempt} failed the fact-check: {notes}")
        fix = ("\nA fact-checker rejected your last draft for these reasons - avoid them completely this time:\n- "
               + "\n- ".join(str(n)[:300] for n in notes[:5]) + "\n")
    raise RuntimeError("Three drafts failed the checks - no video this time")


COMMON_RULES = """Accuracy: every statement must be true according to official US sources (FTC, FBI IC3, FCC, USPS, IRS, SSA, AARP Fraud Watch, the named company's own security pages). Do not invent statistics, dollar amounts lost, dates, news events or quotes. Avoid absolute words like "always", "never", "every", "all" in your own claims - say "usually", "often", "real companies don't ask this way".
Any person in the video is clearly a made-up example ("Imagine Linda...", "Here's how it usually goes") - never claim it happened to a real person.
No real phone numbers or working links. No real person's name besides officials quoted from official sources (better: none).
photo: 2-4 plain English words for a stock photo of OBJECTS or PLACES that fit the scene (e.g. "smartphone in hand", "gas station pump", "parking meter", "laptop keyboard", "credit card", "mailbox suburban house", "grandmother phone call" is NOT allowed - no people). No brand names, no logos.
VIEWS & RETENTION: the hook must hit in the first second (name the scam and the fear); short, punchy spoken lines; no greeting, no channel name. Title max 55 characters before #shorts, honest curiosity gap, the scam name people would search for, at most one emoji, no ALL CAPS sentence.
It is the holiday season: shopping, package, charity and gift card scams are common - use that when it fits."""


def _story_script(stype, used, fix):
    prompt = f"""You write ONE YouTube Short for "{CHANNEL_NAME}" (teaches American adults, parents and grandparents to spot scams).
FORMAT: a quick STORY. Walk the viewer through how this scam usually plays out, step by step, like a mini movie, then the warning signs and what to do.
THIS VIDEO: {stype}.
Already made (do not repeat): {used}
{COMMON_RULES}
{fix}
Return JSON only:
{{
 "title": "... #shorts",
 "hook": "on-screen hook, max 34 chars",
 "hook_voice": "one spoken sentence, max 14 words",
 "hook_photo": "photo words",
 "scenes": [  exactly 4 story steps
   {{"on_screen": "max 40 chars", "voice": "1-2 sentences, max 28 words", "photo": "photo words"}}
 ],
 "signs": ["3 warning signs, each max 38 chars"],
 "signs_voice": "1-2 sentences naming the 3 signs, max 35 words",
 "do": ["3 short true steps, each max 34 chars, e.g. Hang up and call the number on your card"],
 "do_voice": "1-2 sentences, max 32 words",
 "description": "2-3 helpful sentences, then 'Sources: <1-3 official sources such as ftc.gov pages>'",
 "tags": ["8-12 short tags"]
}}"""
    if TEST_MODE:
        return {"title": "The Gas Pump Trick Stealing Card Numbers #shorts", "hook": "Check the pump first!",
                "hook_voice": "This tiny gas pump trick can empty your bank account.", "hook_photo": "gas station pump",
                "scenes": [{"on_screen": f"Step {i}", "voice": f"This is story step number {i}, told in a short sentence.",
                            "photo": "gas station pump"} for i in range(1, 5)],
                "signs": ["Loose card slot", "Broken security seal", "Keypad feels thick"],
                "signs_voice": "Watch for a loose card slot, a broken seal, and a thick keypad.",
                "do": ["Pay inside or tap to pay", "Use a credit card", "Check your statements"],
                "do_voice": "Pay inside or tap your card, and check your statements.",
                "description": "Skimmers copy card data.\nSources: fbi.gov", "tags": ["skimmer"]}
    return gemini(prompt, temperature=0.95)


def _top3_script(used, fix, recent):
    prompt = f"""You write ONE YouTube Short for "{CHANNEL_NAME}" (teaches American adults, parents and grandparents to spot scams).
FORMAT: "3 scams to watch for" - three DIFFERENT current US scams in one fast Short (one text, one phone call, one online/in-person), each with one clear way to spot it.
Recently covered (choose others if you can): {"; ".join(recent)}
Already made titles (do not repeat): {used}
{COMMON_RULES}
{fix}
Return JSON only:
{{
 "title": "... #shorts",
 "hook": "on-screen hook, max 34 chars, e.g. 3 scams hitting phones now",
 "hook_voice": "one spoken sentence, max 14 words",
 "hook_photo": "photo words",
 "items": [  exactly 3
   {{"scam": "short scam name, max 30 chars", "spot": "how to spot it, max 60 chars", "voice": "2 sentences, max 32 words", "photo": "photo words"}}
 ],
 "do": ["3 short true steps, each max 34 chars"],
 "do_voice": "1-2 sentences, max 32 words",
 "description": "2-3 helpful sentences, then 'Sources: <1-3 official sources>'",
 "tags": ["8-12 short tags"]
}}"""
    if TEST_MODE:
        return {"title": "3 Holiday Scams To Watch #shorts", "hook": "3 scams hitting phones now",
                "hook_voice": "Three holiday scams are hitting phones right now.", "hook_photo": "smartphone",
                "items": [{"scam": f"Scam {i}", "spot": "How to spot it in one line", "voice": "Here is scam number "
                           f"{i}. Here is how you spot it.", "photo": "credit card"} for i in range(1, 4)],
                "do": ["Slow down", "Call the real number", "Report it at ftc.gov"],
                "do_voice": "Slow down and call the real number.", "description": "Holiday scams.\nSources: ftc.gov",
                "tags": ["scams"]}
    return gemini(prompt, temperature=0.95)


def validate_fmt(fmt, d):
    try:
        if not isinstance(d, dict) or len(d["hook"]) > 42 or "#shorts" not in d["title"].lower():
            return "hook/title"
        if fmt == "story":
            if len(d["scenes"]) != 4 or len(d["signs"]) != 3 or len(d["do"]) != 3:
                return "counts"
            for s in d["scenes"]:
                if len(s["on_screen"]) > 48 or len(s["voice"].split()) > 36:
                    return "scene too long"
        else:
            if len(d["items"]) != 3 or len(d["do"]) != 3:
                return "counts"
            for s in d["items"]:
                if len(s["scam"]) > 36 or len(s["spot"]) > 70 or len(s["voice"].split()) > 40:
                    return "item too long"
        text = json.dumps(d)
        if re.search(r"\b(?!555)\d{3}[-. )]+\d{3}[-. ]\d{4}\b", text):
            return "real-looking phone number"
        if re.search(r"https?://(?!(www\.)?(ftc|fbi|ic3|fcc|usps|irs|ssa|aarp|consumer\.ftc|reportfraud\.ftc)\.)", text):
            return "link"
        return None
    except (KeyError, TypeError) as e:
        return f"missing field {e}"


def fact_check_any(data):
    if TEST_MODE:
        return None
    claims = {k: v for k, v in data.items() if k not in ("tags", "hook_photo") and "photo" not in k}
    prompt = f"""You are a strict fact-checker for a US consumer-protection channel.
Check every factual claim in this Short script about scams. Made-up example people ("Imagine Linda") are fine and are NOT claims.
Compare with official guidance from the FTC, FBI IC3, FCC, USPS, IRS, SSA and the named companies' own security pages.
Flag: wrong facts, invented statistics or numbers, absolute words that official sources do not support, advice that could hurt someone, or anything misleading.
Do NOT flag style or wording preferences. Ignore the holiday greeting.

SCRIPT:
{json.dumps(claims, ensure_ascii=False, indent=1)}

Return JSON only: {{"ok": true or false, "problems": ["..."], "style_only": true if every problem is only about style}}"""
    try:
        r = gemini(prompt, temperature=0.1)
    except RuntimeError as e:
        return [f"fact-check unavailable: {e}"]
    if isinstance(r, list):
        r = r[0] if r and isinstance(r[0], dict) else {}
    if not isinstance(r, dict) or "ok" not in r:
        return ["fact-check answer unreadable"]
    if r.get("ok") or r.get("style_only"):
        return None
    return r.get("problems") or ["not ok"]


def _photo_scene(photo, credits):
    im = photo_canvas(photo)
    return im, ImageDraw.Draw(im)


def _brand(d):
    d.text((PW // 2, 175), "SCAM ALERT USA", font=font("ExtraBold", 44), fill=AMBER, anchor="mm",
           stroke_width=3, stroke_fill=(0, 0, 0))
    d.text((PW // 2, PH - 170), "AI-made explainer · for awareness only", font=font("Medium", 28),
           fill=(210, 215, 225), anchor="mm", stroke_width=2, stroke_fill=(0, 0, 0))


def _do_scene(data, credits, photo_q):
    im, d = _photo_scene(photo_bg(photo_q, credits), credits)
    _brand(d)
    badge(d, "WHAT TO DO", GREEN)
    y = 450
    for n, s in enumerate(data["do"], 1):
        d.ellipse([110, y, 210, y + 100], fill=GREEN)
        d.text((160, y + 50), str(n), font=font("Black", 56), fill=WHITE, anchor="mm")
        for k, ln in enumerate(wrap(d, s, font("Bold", 58), 820)):
            d.text((250, y + 14 + k * 68), ln, font=font("Bold", 58), fill=WHITE, stroke_width=3,
                   stroke_fill=(0, 0, 0))
        y += 250
    return im


def draw_story(data, credits):
    scenes = []
    im, d = _photo_scene(photo_bg(data.get("hook_photo"), credits), credits)
    _brand(d)
    badge(d, "SCAM ALERT")
    ptext(d, 620, data["hook"].upper(), fit_font(d, data["hook"].upper(), "Black", 120, 940, 3), WHITE)
    ptext(d, 1180, "Here's how it works", font("ExtraBold", 60), (20, 20, 20), box=AMBER)
    scenes.append(im)
    for i, s in enumerate(data["scenes"], 1):
        im, d = _photo_scene(photo_bg(s.get("photo"), credits), credits)
        _brand(d)
        badge(d, f"STEP {i}", (40, 60, 110))
        ptext(d, 440, s["on_screen"], fit_font(d, s["on_screen"], "Black", 92, 940, 3), WHITE)
        scenes.append(im)
    im, d = _photo_scene(photo_bg(data["scenes"][-1].get("photo"), credits), credits)
    _brand(d)
    badge(d, "3 WARNING SIGNS")
    y = 450
    for s in data["signs"]:
        y = ptext(d, y, s, font("ExtraBold", 66), WHITE, box=(170, 30, 30)) + 70
    scenes.append(im)
    scenes.append(_do_scene(data, credits, data.get("hook_photo")))
    lines = [data["hook_voice"]] + [s["voice"] for s in data["scenes"]] + [data["signs_voice"], data["do_voice"]]
    return scenes, lines


def draw_top3(data, credits):
    scenes = []
    im, d = _photo_scene(photo_bg(data.get("hook_photo"), credits), credits)
    _brand(d)
    badge(d, "SCAM ALERT")
    ptext(d, 620, data["hook"].upper(), fit_font(d, data["hook"].upper(), "Black", 120, 940, 3), WHITE)
    ptext(d, 1180, "Number 1 is everywhere", font("ExtraBold", 60), (20, 20, 20), box=AMBER)
    scenes.append(im)
    for i, s in enumerate(data["items"], 1):
        im, d = _photo_scene(photo_bg(s.get("photo"), credits), credits)
        _brand(d)
        d.text((PW // 2, 520), f"#{i}", font=font("Black", 230), fill=AMBER, anchor="mm",
               stroke_width=6, stroke_fill=(0, 0, 0))
        y = ptext(d, 720, s["scam"].upper(), fit_font(d, s["scam"].upper(), "Black", 96, 940, 2), WHITE)
        ptext(d, y + 60, "Spot it: " + s["spot"], font("Bold", 56), WHITE, box=(170, 30, 30))
        scenes.append(im)
    scenes.append(_do_scene(data, credits, data["items"][0].get("photo")))
    lines = [data["hook_voice"]] + [s["voice"] for s in data["items"]] + [data["do_voice"]]
    return scenes, lines


def cta_scene():
    """Same closing scene for every format (Scam Checker Pro + Subscribe + holiday greeting)."""
    im, d = bg()
    block(d, 420, "Not sure about a message?", font("Black", 80), WHITE)
    d.rounded_rectangle([110, 760, W - 110, 1140], 40, fill=WHITE)
    d.text((W // 2, 860), "Scam Checker Pro", font=font("Black", 72), fill=NAVY, anchor="mm")
    d.text((W // 2, 960), "Paste any text → see the risk", font=font("SemiBold", 46), fill=(60, 70, 95), anchor="mm")
    d.text((W // 2, 1050), "Free · link on our channel page", font=font("Bold", 46), fill=GREEN, anchor="mm")
    block(d, 1300, "Subscribe for a new scam alert every day", font("ExtraBold", 56), THEME["acc"])
    if season_greeting():
        block(d, 1480, season_greeting() + " Stay safe", font("Black", 64), WHITE, hl_line=True)
        paste_emoji(im, "\U0001F384" if "Christmas" in season_greeting() else "\U0001F389", W // 2, 1640, 130)
    return im


def cta_voice():
    return ("Have you seen this one? Comment yes or no. Check any message free with Scam Checker Pro, "
            "link on our channel page. " + (season_greeting() + " Stay safe this holiday season. "
                                             if season_greeting() else "")
            + "Subscribe, so the next scam doesn't catch you.")


def season_greeting():
    """Holiday greeting (owner asked 21 Dec 2026); turns itself off after 1 Jan."""
    import datetime as _dt
    t = _dt.datetime.now(_dt.timezone.utc)
    if t.month == 12 and 14 <= t.day <= 26:
        return "Merry Christmas!"
    if (t.month == 12 and t.day >= 27) or (t.month == 1 and t.day <= 1):
        return "Happy New Year!"
    return ""


def voice_lines(data):
    return ([data["hook_voice"], data["message_voice"]] + [f["voice"] for f in data["flags"]] + [
        "Here's what to do. Don't tap it, and don't reply. Forward the text to 7726. "
        "Report it at report fraud dot F T C dot gov. Then delete it.",
        "Have you gotten this one? Comment yes or no. Check any text free with Scam Checker Pro, "
        "link on our channel page. " + (season_greeting() + " Stay safe this holiday season. " if season_greeting() else "")
        + "Subscribe, because the next text you get could look just like this one."])


# ----------------------------------------------------------------- 3. voice
async def _tts(text, path, rate):
    import edge_tts
    try:
        com = edge_tts.Communicate(text, VOICE, rate=rate, boundary="WordBoundary")
    except TypeError:
        com = edge_tts.Communicate(text, VOICE, rate=rate)
    timings = []
    with open(path, "wb") as f:
        async for chunk in com.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                s = chunk["offset"] / 1e7
                timings.append((s, s + chunk["duration"] / 1e7, chunk.get("text", "")))
    return timings


def make_voice(text, path):
    if TEST_MODE:
        dur = max(2.0, len(text.split()) / 2.6)
        run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"sine=frequency=330:duration={dur}", "-q:a", "4", path])
        words = text.split()
        step = dur / len(words)
        return [(i * step, (i + 1) * step, w) for i, w in enumerate(words)]
    global VOICE
    backups = [VOICE, VOICE, "en-US-ChristopherNeural", "en-US-GuyNeural", VOICE, "en-US-BrianNeural"]
    for attempt, v in enumerate(backups):
        try:
            VOICE = v
            t = asyncio.run(_tts(text, path, "+6%"))
            if Path(path).exists() and Path(path).stat().st_size > 1000:
                VOICE = backups[0]
                return t
        except Exception as e:
            log(f"  tts error ({v}):", str(e)[:120])
        time.sleep(min(15 * (attempt + 1), 60))
    raise RuntimeError("Voice generation failed")


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "default=nw=1:nk=1", path]).strip())


# ----------------------------------------------------------------- 4. video
def caption_chunks(timings, text):
    words = [t[2] for t in timings] if timings and all(t[2] for t in timings) else text.split()
    if len(words) != len(timings):
        words = text.split()[:len(timings)]
    chunks, cur = [], []
    for i, (s, e, _) in enumerate(timings[:len(words)]):
        cur.append((words[i], s, e))
        if len(cur) == 3 or re.search(r"[.,!?]$", words[i]):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def caption_png(chunk, dst):
    im = Image.new("RGBA", (W, 200), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    f = font("Black", 64)
    text = " ".join(w for w, _, _ in chunk).upper()
    tw = d.textlength(text, font=f)
    if tw > 980:
        f = font("Black", int(64 * 980 / tw))
        tw = d.textlength(text, font=f)
    d.rounded_rectangle([W / 2 - tw / 2 - 26, 40, W / 2 + tw / 2 + 26, 160], 26, fill=(0, 0, 0, 170))
    d.text((W // 2, 100), text, font=f, fill=AMBER, anchor="mm", stroke_width=2, stroke_fill=(0, 0, 0))
    im.save(dst)


def scene_clip(img_path, audio, timings, text, dst, idx):
    dur = duration(audio) + 0.35
    chunks = caption_chunks(timings, text)
    inputs = ["-framerate", str(FPS), "-i", img_path]
    fade = "" if idx == 1 else ",fade=t=in:st=0:d=0.25"     # scene 1 starts sharp - no fade from black
    if Image.open(img_path).size == (PW, PH):     # photo scene: slow pan across the bigger picture
        sx, sy = PW - W, PH - H
        rnd = random.Random(str(img_path))
        x0, x1 = rnd.choice([(0, sx), (sx, 0), (sx // 2, sx // 2)])
        y0, y1 = rnd.choice([(0, sy), (sy, 0)])
        pan = (",crop=%d:%d:'%d+(%d)*t/%.3f':'%d+(%d)*t/%.3f'"
               % (W, H, x0, x1 - x0, dur, y0, y1 - y0, dur))
    else:
        pan = ""
    filt = "[0:v]format=yuv420p,loop=-1:1,trim=duration=%.3f,setpts=PTS-STARTPTS%s%s[b0]" % (dur, pan, fade)
    last = "b0"
    for k, ch in enumerate(chunks):
        png = WORK / f"cap{idx}_{k}.png"
        caption_png(ch, png)
        inputs += ["-i", png]
        s = ch[0][1]
        e = chunks[k + 1][0][1] if k + 1 < len(chunks) else ch[-1][2] + 0.3
        filt += f";[{last}][{k + 1}:v]overlay=0:1560:enable='between(t,{s:.3f},{e:.3f})'[b{k + 1}]"
        last = f"b{k + 1}"
    tmp = str(dst) + ".tmp.mp4"
    run(["ffmpeg", "-y", *inputs, "-i", audio, "-filter_complex", filt, "-map", f"[{last}]",
         "-map", f"{len(chunks) + 1}:a", "-af", "apad", "-t", f"{dur:.3f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", tmp])
    os.replace(tmp, dst)


MUSIC = dict(ch=[[220.0, 261.63, 329.63], [174.61, 220.0, 261.63], [196.0, 246.94, 293.66], [164.81, 207.65, 246.94]],
             step=4, seg=4.0, kick=1.0)


def _chord_note(ch, i, seg):
    e = str(ch[3][i])
    for k in (2, 1, 0):
        e = f"if(eq(mod(floor(t/{seg}),4),{k}),{ch[k][i]},{e})"
    return e


def make_music(dur, out):
    m = MUSIC
    n = [_chord_note(m["ch"], i, m["seg"]) for i in range(3)]
    idx = f"mod(floor(t*{m['step']}),4)"
    arp_f = f"if(eq({idx},0),{n[0]},if(eq({idx},2),{n[2]},{n[1]}))*2"
    arp = f"0.30*exp(-7*mod(t,1/{m['step']}))*(sin(2*PI*({arp_f})*t)+0.3*sin(4*PI*({arp_f})*t))"
    pad = "0.10*(" + "+".join(f"sin(2*PI*({x})*t)+0.33*sin(6*PI*({x})*t)" for x in n) + ")"
    kick = m["kick"]
    bass = f"0.28*sin(2*PI*({n[0]})/4*t)*(0.6+0.4*(1-exp(-4*mod(t,{kick}))))"
    kk = f"0.55*sin(2*PI*(45+90*exp(-30*mod(t,{kick})))*mod(t,{kick}))*exp(-9*mod(t,{kick}))"
    e = f"{arp}+{pad}+{bass}+{kk}"
    run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"aevalsrc='{e}':s=44100:d={dur}",
         "-af", f"highpass=f=35,lowpass=f=6000,afade=t=in:d=1.5,afade=t=out:st={max(0, dur - 2.5)}:d=2.5,loudnorm=I=-20:TP=-2",
         "-ac", "2", "-ar", "44100", out])


def add_music(joined, final):
    music = WORK / "music.wav"
    try:
        make_music(round(duration(joined) + 0.5, 2), str(music))
    except Exception as e:
        log("music skipped:", e)
        run(["ffmpeg", "-y", "-i", joined, "-c", "copy", "-movflags", "+faststart", final])
        return
    run(["ffmpeg", "-y", "-i", joined, "-i", music, "-filter_complex",
         "[1:a]volume=0.35,aresample=44100[m];[0:a]asplit=2[v][vs];"
         "[m][vs]sidechaincompress=threshold=0.03:ratio=4:attack=40:release=600[md];"
         "[v][md]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]",
         "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", final])


def build():
    OUT.mkdir(exist_ok=True)
    WORK.mkdir(exist_ok=True)
    get_inter()
    history = load_history()
    fmt = os.getenv("SCAM_FORMAT") or FORMATS[len(history) % len(FORMATS)]
    log("Format:", fmt)
    credits = {}
    if fmt != "phone":
        try:
            data = write_script_fmt(fmt, history)
            log("Title:", data["title"])
            pick_theme(data)
            scenes, lines = (draw_story if fmt == "story" else draw_top3)(data, credits)
            scenes.append(cta_scene())
            lines.append(cta_voice())
        except Exception as e:          # never miss a slot: fall back to the classic phone format
            log(f"  {fmt} format failed ({str(e)[:200]}) - using the phone format")
            fmt, credits = "phone", {}
    if fmt == "phone":
        data = write_script(history)
        log("Title:", data["title"])
        scenes = draw_scenes(data)
        lines = voice_lines(data)

    clips = []
    for i, (im, text) in enumerate(zip(scenes, lines), 1):
        png = WORK / f"s{i}.png"
        im.save(png)
        audio = WORK / f"v{i}.mp3"
        timings = make_voice(text, audio)
        clip = WORK / f"c{i}.mp4"
        scene_clip(png, audio, timings, text, clip, i)
        clips.append(clip)
        log(f"  scene {i} done ({duration(clip):.1f}s)")
    (WORK / "list.txt").write_text("".join(f"file '{c}'\n" for c in clips))
    joined = WORK / "joined.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", WORK / "list.txt", "-c", "copy", joined])
    add_music(joined, OUT / "video.mp4")
    total = duration(OUT / "video.mp4")
    log(f"Video ready: {total:.1f}s")
    # cover picture for search, channel page and the Shorts shelf (= the hook scene, which
    # is also the first frame of the video)
    Image.open(WORK / "s1.png").convert("RGB").save(OUT / "thumbnail.jpg", quality=92)
    if total > 59.5:
        raise RuntimeError(f"Short too long ({total:.1f}s)")
    desc = (data["description"].strip() + "\n\n"
            "Not sure about a text? Check it free with Scam Checker Pro: " + CHECKER_URL + "\n"
            "(The link is also on our channel page.)\n\n"
            "If you get a scam text: don't tap or reply, forward it to 7726 (SPAM), "
            "report it at reportfraud.ftc.gov, then delete it.\n\n"
            + ("Photos: Wikimedia Commons - " + "; ".join(credits.values()) + "\n\n" if credits else "")
            + "Any scam message or person in this video is a made-up example. This video is AI-assisted and "
            "fact-checked, for awareness only. Not affiliated with any company or agency named.\n\n"
            "Subscribe for a new scam alert every day.\n#scamalert #scams #shorts")
    title = data["title"] if "#shorts" in data["title"].lower() else data["title"][:60] + " #shorts"
    meta = {"title": title[:100], "description": desc[:4900], "tags": data.get("tags", [])[:15]}
    (OUT / "meta.json").write_text(json.dumps(meta, indent=1))
    (OUT / "title.txt").write_text(meta["title"])
    (OUT / "upload_text.txt").write_text(meta["title"] + "\n\n" + meta["description"])
    history.append({"title": data["title"], "type": data.get("type", ""), "format": fmt,
                    "message": (data.get("message") or data.get("hook", ""))[:120],
                    "date": time.strftime("%Y-%m-%d")})
    save_history(history)


# ----------------------------------------------------------------- 5. pinterest feed
SITE = "https://rokadmilan1996.github.io/scam-alert-usa/"


def slugify(t):
    t = re.sub(r"#\w+", "", t).lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:60] or "scam-alert"


def _esc(t):
    return (str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def publish_pin(vid):
    """A small page + a 2:3 Pin picture for every uploaded Short, and docs/feed.xml for
    Pinterest's RSS auto-publish. Staged with git add so the workflow's commit includes it."""
    meta = json.loads((OUT / "meta.json").read_text())
    docs = ROOT / "docs"
    title = re.sub(r"\s*#\w+", "", meta["title"]).strip()
    slug = slugify(title)
    d = docs / "a" / slug
    d.mkdir(parents=True, exist_ok=True)
    src = WORK / "s2.png" if (WORK / "s2.png").exists() else WORK / "s1.png"
    im = Image.open(src).convert("RGB").crop((0, 0, 1080, 1620))         # 1080x1620 = 2:3
    dr = ImageDraw.Draw(im)
    dr.rectangle([0, 1180, 1080, 1620], fill=(11, 26, 58))
    y = 1210
    tf = fit_font(dr, title, "Black", 70, 980, 3)
    for ln in wrap(dr, title, tf, 980)[:3]:
        dr.text((540, y), ln, font=tf, fill=WHITE, anchor="ma")
        y += tf.size + 12
    dr.rounded_rectangle([90, 1480, 990, 1580], 26, fill=AMBER)
    dr.text((540, 1530), "Check any text FREE - Scam Checker Pro", font=font("ExtraBold", 40), fill=NAVY, anchor="mm")
    im.save(d / "pin.jpg", quality=88)
    first = meta["description"].split("\n")[0][:300]
    url = SITE + "a/" + slug + "/"
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)} | Scam Alert USA</title>
<meta name="description" content="{_esc(first)}">
<meta property="og:title" content="{_esc(title)}"><meta property="og:description" content="{_esc(first)}">
<meta property="og:image" content="{url}pin.jpg"><meta property="og:url" content="{url}"><meta property="og:type" content="article">
<meta name="twitter:card" content="summary_large_image">
<style>body{{margin:0;font-family:system-ui,sans-serif;background:#0b1a38;color:#fff}}main{{max-width:560px;margin:auto;padding:20px}}
h1{{font-size:26px}}a.b{{display:block;text-align:center;background:#1d63d8;color:#fff;padding:14px;border-radius:12px;font-weight:700;text-decoration:none;margin:12px 0}}
.y{{position:relative;padding-top:177%}}.y iframe{{position:absolute;inset:0;width:100%;height:100%;border:0;border-radius:12px}}p{{line-height:1.5;color:#d5def0}}</style></head>
<body><main><h1>{_esc(title)}</h1><div class="y"><iframe src="https://www.youtube.com/embed/{vid}" allowfullscreen title="{_esc(title)}"></iframe></div>
<p>{_esc(first)}</p>
<p>Got a scam text? Don't tap or reply. Forward it to 7726 (SPAM), report it at reportfraud.ftc.gov, then delete it.</p>
<a class="b" href="{CHECKER_URL}">Check any text FREE with Scam Checker Pro</a>
<a class="b" style="background:#e53935" href="https://www.youtube.com/@Scamalertusapro?sub_confirmation=1">Subscribe to Scam Alert USA</a>
<p style="font-size:13px">Any scam message or person shown is a made-up example. AI-assisted, fact-checked, for awareness only.</p></main></body></html>"""
    (d / "index.html").write_text(page)
    # feed: newest 30 items, kept in docs/items.json
    items_file = docs / "items.json"
    try:
        items = json.loads(items_file.read_text())
    except Exception:
        items = []
    items = [i for i in items if i["url"] != url]
    items.insert(0, {"title": title, "url": url, "img": url + "pin.jpg", "desc": first,
                     "date": time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime())})
    items = items[:30]
    items_file.write_text(json.dumps(items, indent=1))
    xml = ['<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>',
           f"<title>Scam Alert USA</title><link>{SITE}</link><description>Daily scam alerts for American families: spot fake texts before you tap.</description><language>en</language>"]
    for i in items:
        xml.append(f"<item><title>{_esc(i['title'])}</title><link>{i['url']}</link><guid>{i['url']}</guid>"
                   f"<pubDate>{i['date']}</pubDate><description>{_esc(i['desc'])}</description>"
                   f"<enclosure url=\"{i['img']}\" type=\"image/jpeg\" length=\"0\"/>"
                   f"<media:content url=\"{i['img']}\" medium=\"image\" type=\"image/jpeg\"/></item>")
    xml.append("</channel></rss>")
    (docs / "feed.xml").write_text("".join(xml))
    subprocess.run(["git", "add", "docs"], cwd=ROOT)
    log("  Pinterest feed item:", url)


# ----------------------------------------------------------------- 5a. bluesky
BSKY_HANDLE = os.getenv("BSKY_HANDLE", "scamalertusa.bsky.social")


def bluesky_post(vid):
    """One post per uploaded Short: short warning text, a clickable Scam Checker link and a
    link card to the YouTube Short with the Pin picture. Needs the BSKY_APP_PASSWORD secret."""
    pw = os.getenv("BSKY_APP_PASSWORD", "").strip()
    if not pw:
        log("  bluesky skipped (no BSKY_APP_PASSWORD)")
        return
    from datetime import datetime, timezone
    api = "https://bsky.social/xrpc/"
    r = requests.post(api + "com.atproto.server.createSession",
                      json={"identifier": BSKY_HANDLE, "password": pw}, timeout=30)
    r.raise_for_status()
    sess = r.json()
    auth = {"Authorization": "Bearer " + sess["accessJwt"]}
    meta = json.loads((OUT / "meta.json").read_text())
    title = re.sub(r"\s*#\w+", "", meta["title"]).strip()
    first = re.split(r"(?<=[.!?])\s", meta["description"].split("\n")[0])[0][:180]
    link_txt = "rokadmilan1996.github.io/scam-checker"
    text = f"\u26a0\ufe0f {title}\n\n{first}\n\nNot sure about a text? Check it free: {link_txt}"
    b = text.encode("utf-8")
    start = b.index(link_txt.encode("utf-8"))
    facets = [{"index": {"byteStart": start, "byteEnd": start + len(link_txt.encode("utf-8"))},
               "features": [{"$type": "app.bsky.richtext.facet#link", "uri": CHECKER_URL}]}]
    embed = {"$type": "app.bsky.embed.external",
             "external": {"uri": f"https://youtube.com/shorts/{vid}", "title": title[:300],
                          "description": "Watch the 40-second scam alert on YouTube - Scam Alert USA"}}
    pin = ROOT / "docs" / "a" / slugify(title) / "pin.jpg"
    if pin.exists():
        import io
        im = Image.open(pin).convert("RGB")
        im.thumbnail((800, 1200))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82)
        up = requests.post(api + "com.atproto.repo.uploadBlob", data=buf.getvalue(), timeout=60,
                           headers={**auth, "Content-Type": "image/jpeg"})
        if up.ok:
            embed["external"]["thumb"] = up.json()["blob"]
    record = {"$type": "app.bsky.feed.post", "text": text, "facets": facets, "embed": embed, "langs": ["en"],
              "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
    r = requests.post(api + "com.atproto.repo.createRecord", headers=auth, timeout=30,
                      json={"repo": sess["did"], "collection": "app.bsky.feed.post", "record": record})
    r.raise_for_status()
    log("  bluesky posted:", r.json().get("uri", ""))


# ----------------------------------------------------------------- 5b. youtube
def upload():
    if not ((ROOT / "UPLOAD_ON").exists() or os.getenv("AUTO_UPLOAD", "").lower() == "true"):
        log("Test phase (no UPLOAD_ON file) - video kept as a GitHub Release only, not uploaded")
        return
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build as gbuild
    from googleapiclient.http import MediaFileUpload
    creds = Credentials(None, refresh_token=os.environ["YT_REFRESH_TOKEN"],
                        client_id=os.environ["YT_CLIENT_ID"], client_secret=os.environ["YT_CLIENT_SECRET"],
                        token_uri="https://oauth2.googleapis.com/token",
                        scopes=["https://www.googleapis.com/auth/youtube.upload"])
    yt = gbuild("youtube", "v3", credentials=creds)
    meta = json.loads((OUT / "meta.json").read_text())
    body = {"snippet": {"title": meta["title"], "description": meta["description"], "tags": meta["tags"],
                        "categoryId": "27", "defaultLanguage": "en", "defaultAudioLanguage": "en"},
            "status": {"privacyStatus": os.getenv("YT_PRIVACY", "public"), "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": True}}
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(str(OUT / "video.mp4"), resumable=True,
                                                        chunksize=8 * 1024 * 1024))
    resp = None
    while resp is None:
        _, resp = req.next_chunk(num_retries=8)
    vid = resp["id"]
    log("Uploaded: https://youtu.be/" + vid)
    (OUT / "youtube_id.txt").write_text(vid)
    thumb = OUT / "thumbnail.jpg"
    if thumb.exists():
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumb))).execute()
            log("  thumbnail set")
        except Exception as e:
            log("  thumbnail not set (verify phone number on channel):", str(e)[:200])
    try:
        publish_pin(vid)
    except Exception as e:
        log("  pinterest feed skipped:", e)
    try:
        bluesky_post(vid)
    except Exception as e:
        log("  bluesky skipped:", str(e)[:200])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "short"
    if cmd == "short":
        if not TEST_MODE and not GEMINI_KEY:
            sys.exit("GEMINI_API_KEY secret is missing")
        build()
    elif cmd == "upload":
        upload()
    else:
        sys.exit(__doc__)
