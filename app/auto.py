"""Zero-cost autonomous Short:  topic -> research -> script/spec -> free stills -> render -> AI judge -> Telegram.

    python -m app.auto --topic "Doomsday 1960 paper" [--wiki "Doomsday equation" | --facts facts.txt] [--out runs/] [--no-deliver]
    python -m app.auto --trend                       # pick a topic from Google Trends RSS first

Everything here is free-tier and keyed by env vars (all optional except one LLM key):
  GEMINI_API_KEY | GROQ_API_KEY | OPENROUTER_API_KEY     writer (first available) and judge (a DIFFERENT provider if one exists)
  CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN           FLUX stills (else keyless Pollinations)
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID                  delivery
Limits live in LIMITS (edit one place). Any 429/5xx fails over to the next provider.
Facts come from Wikipedia (keyless); every number the script says must appear in the fetched facts or the spec is rejected.
"""
from __future__ import annotations

import base64
import difflib
import functools
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import httpx

from . import formats, gallery_hf, ideabank, insights, lessons, looks, picker, stylemap, topicscore, tracker, variety, vidiq

try:   # keys come from the project's .env (never printed); on CI they are already in the environment
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
except ImportError:
    pass


LIMITS = {"deliver_drafts": False, "attempts": 3, "similarity_reject": 0.62, "history": Path("data/history.jsonl"), "max_mb": 48}
PASS = {"hook": 8, "visual_quality": 8, "accuracy": 9, "originality": 7, "policy": 10}   # the plan's judge table
ROOT = Path(__file__).resolve().parents[1]
HUD_TYPES = {"bubble", "title", "chip", "big", "label", "sub", "rows", "chain", "list", "stamp",
             "bars", "line", "ring", "delta", "kinetic", "tape", "toast", "cursor", "hf"}


# ---------------------------------------------------------------- LLM ladder (free tiers) ----------------------------------
def _providers() -> list[str]:
    # the owner's OpenCode Go subscription first: paid allowance ($60/month for glm-5.3-flash), no free-tier 429 walls
    return [p for p, k in (("opencode", "OPENCODE_API_KEY"), ("gemini", "GEMINI_API_KEY"), ("groq", "GROQ_API_KEY"), ("openrouter", "OPENROUTER_API_KEY")) if os.environ.get(k)]


def _call(provider: str, system: str, user: str, image: bytes | None = None) -> str:
    if provider == "opencode":
        # the owner's OpenCode Go subscription (docs/console/api/inference): OpenAI-compatible endpoint, billed to the Go allowance
        model = (os.environ.get("OPENCODE_VISION_MODEL") if image else None) or os.environ.get("OPENCODE_MODEL", "glm-5.3-flash")
        content = user if not image else [{"type": "text", "text": user},
                                          {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}}]
        r = httpx.post("https://opencode.ai/inference/go/openai/v1/chat/completions",
                       headers={"Authorization": "Bearer " + os.environ["OPENCODE_API_KEY"], "X-Title": "AgentShift Shorts pipeline",
                                "X-OpenCode-Session": "agentshift-shorts", "User-Agent": "agentshift-shorts/1.0"},
                       timeout=120, json={"model": model, "temperature": 0.7,
                                          "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    if provider == "gemini":
        parts = [{"text": user}] + ([{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image).decode()}}] if image else [])
        body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7}}
        models = [m for m in (os.environ.get("GEMINI_MODEL"), "gemini-2.5-flash", "gemini-3-flash-preview", "gemini-2.5-flash-lite", "gemini-flash-latest") if m]
        last: Exception | None = None
        for model in models:                       # 429/5xx on one model (free-tier quotas are per model) -> next model
            for attempt in range(2):
                try:
                    r = httpx.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                   headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=60, json=body)
                    if r.status_code in (429, 500, 502, 503, 504):
                        last = httpx.HTTPStatusError(f"{r.status_code} {model}", request=r.request, response=r)
                        time.sleep(3 * (attempt + 1))
                        continue
                    r.raise_for_status()
                    return r.json()["candidates"][0]["content"]["parts"][0]["text"]
                except (KeyError, IndexError, httpx.TimeoutException) as e:   # empty answer or hang -> next model
                    last = e
                    break
        raise last or RuntimeError("gemini failed")
    if provider == "groq":
        model = os.environ.get("GROQ_VISION_MODEL") if image else os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
        content = [{"type": "text", "text": user}] + ([{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}}] if image else [])
        r = httpx.post("https://api.groq.com/openai/v1/chat/completions", headers={"Authorization": "Bearer " + os.environ["GROQ_API_KEY"]},
                       timeout=120, json={"model": model, "response_format": {"type": "json_object"}, "temperature": 0.7,
                                          "messages": [{"role": "system", "content": system}, {"role": "user", "content": content if image else user}]})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    if provider == "openrouter":
        model = (os.environ.get("OPENROUTER_VISION_MODEL") if image else None) or os.environ.get("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free")
        content = user if not image else [{"type": "text", "text": user}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}}]
        r = httpx.post("https://openrouter.ai/api/v1/chat/completions", headers={"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"]},
                       timeout=120, json={"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    raise ValueError(provider)


def _json(text: str) -> dict:
    m = re.search(r"\{[\s\S]*\}", text)
    return json.loads(m.group(0) if m else text)


def ask(system: str, user: str, image: bytes | None = None, prefer: list[str] | None = None, exclude: str | None = None, wait: bool = True) -> tuple[dict, str]:
    """first provider that answers valid JSON wins; 429/5xx/parse errors fail over. If every provider is throttled (429/5xx/timeout) wait and go round again
    (free tiers recover within a minute or two). Returns (json, provider)."""
    avail = _providers()
    order = [p for p in (prefer or avail) if p in avail and p != exclude]
    if image is not None:
        order = [p for p in order if p != "groq" or os.environ.get("GROQ_VISION_MODEL")]   # Groq currently lists no vision model
        order = [p for p in order if p != "openrouter" or os.environ.get("OPENROUTER_VISION_MODEL")]   # judge fallback when Gemini is throttled (it was the ONLY vision judge: 429 = Short lost); set the var to a vision-capable model
        order = [p for p in order if p != "opencode" or os.environ.get("OPENCODE_VISION_MODEL")]   # glm-5.3-flash is text-only unless a vision model is set
    order = order or [p for p in avail if image is None or p == "gemini"]
    errs: list[str] = []
    for rnd in range(3):
        throttled = False
        for p in order:
            for n in range(2):                                    # a malformed-JSON reply is usually one-off: ask the same provider once more
                try:
                    return _json(_call(p, system, user, image)), p
                except (ValueError, json.JSONDecodeError) as e:
                    errs.append(f"{p}: {e!r}"[:160])
                except (httpx.HTTPError, KeyError) as e:
                    errs.append(f"{p}: {e!r}"[:160])
                    throttled = throttled or any(t in repr(e) for t in ("429", "503", "502", "500", "Timeout"))
                    break
        if not (throttled and rnd < 2 and wait):     # wait=False: a cheap check (photo relevance) gives up at once instead of holding the run
            break
        print(f"   all LLM providers throttled; waiting {40 * (rnd + 1)} s", flush=True)
        time.sleep(40 * (rnd + 1))
    raise RuntimeError("no free LLM provider answered: " + " | ".join(errs[-4:]) if errs else "set GEMINI_API_KEY or GROQ_API_KEY")


# ---------------------------------------------------------------- research (Wikipedia, keyless) -----------------------------
def wiki_facts(query: str, sentences: int = 40) -> dict:
    h = {"User-Agent": "AgentShiftShorts/1.0 (https://youtube.com/@agentshiftai; educational explainer Shorts)"}
    s = httpx.get("https://en.wikipedia.org/w/api.php", params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": 1},
                  headers=h, timeout=30).json()
    title = s["query"]["search"][0]["title"]
    e = httpx.get("https://en.wikipedia.org/w/api.php", params={"action": "query", "prop": "extracts", "explaintext": 1, "titles": title, "format": "json", "exlimit": 1},
                  headers=h, timeout=30).json()
    text = next(iter(e["query"]["pages"].values()))["extract"]
    text = " ".join(re.split(r"(?<=[.!?])\s+", text)[:sentences])
    return {"title": title, "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")), "text": text}


def trend_topics(geo: str = "US", n: int = 15) -> list[str]:
    r = httpx.get(f"https://trends.google.com/trending/rss?geo={geo}", timeout=30, follow_redirects=True)
    return re.findall(r"<title>(?!Daily Search Trends)([^<]+)</title>", r.text)[:n]


# One editorial promise for automatic uploads. Subjects are research keys, not claims.
HEADPHONES = "Noise-cancelling headphones"
PITCHES = {
    HEADPHONES: "Why noise-cancelling headphones quiet plane engines but let voices through",
    "Microwave oven": "Why you can see through the mesh on a microwave door",
    "Induction cooking": "Why a magnet can help you choose an induction pan",
    "Capacitive sensing": "Why wet fingers confuse a phone touchscreen",
    "Optical image stabilization": "What moves inside your phone when your hands shake?",
    "Automatic transmission": "What holds your car still in Park?",
    "Elevator": "How an elevator knows when to reopen its doors",
    "Wireless charging": "Why shifting your phone can stop wireless charging",
    "Bicycle freewheel": "Why your bike clicks when you stop pedalling",
    "Polarized sunglasses": "Why turning your head can darken a screen",
    "QR code": "How a scratched QR code can still scan",
    "USB-C": "Why identical looking USB-C cables charge at different speeds",
    "Vacuum flask": "What is inside the walls of a thermos?",
    "Wi-Fi": "Why moving your router can change your signal",
    "Washing machine": "Why a washing machine shakes with one heavy towel",
    "Heat pump": "How an air conditioner moves heat outdoors",
    "Automatic door": "How a sliding door notices you approaching",
    "Infrared remote control": "How a remote sends invisible commands",
    "Fingerprint scanner": "How a phone reads the ridges on a finger",
    "Electric kettle": "What makes a kettle switch itself off?",
    "Ball bearing": "Why the balls in a bearing need a cage",
    "Mechanical keyboard": "What changes inside a key when you press it?",
    "Dishwasher": "How dishwasher spray arms spin without their own motor",
    "Zipper": "How one slider joins two rows of teeth",
    "Escalator": "How escalator steps flatten at the end",
    "Electric motor": "Why a fan keeps turning after you switch it off",
    "Inkjet printing": "How a printer turns droplets into sharp letters",
    "Optical mouse": "Why a computer mouse struggles on glass",
    "Thermostat": "What makes a thermostat click?",
    "Bluetooth": "How wireless earbuds share crowded airwaves",
    "Camera obscura": "Why the image inside a pinhole camera is upside down",
    "Electronic paper": "Why an e-reader can hold a page without power",
    "Regenerative braking": "How slowing down can recharge an electric car",
    "Coffee filter": "Why paper and metal filters change a cup of coffee",
    "Door closer": "Why some doors slow down just before closing",
    "Vacuum cleaner": "Why a clogged filter weakens suction",
    "Bar code": "How a checkout scanner reads stripes",
    "Touchpad": "How a laptop tracks two fingers",
    "Light-emitting diode": "How an LED makes light without a hot wire",
    "Rice cooker": "How a basic rice cooker knows when to switch to warm",
}
EVERGREEN = list(PITCHES)
TOPICS = Path("data/topics.jsonl")      # every topic ever started: unlike history.jsonl (approved Shorts only) this stops repeats of drafts and parked tries


def _norm_topic(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)", "", t.lower()))


def recent_formats(n: int = 6) -> list[str]:
    """formats of the most recent started/finished Shorts, oldest first (from the topic ledger)"""
    path = ROOT / TOPICS
    out: list[str] = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("format") and r.get("outcome") == "started":
                out.append(r["format"])
    return out[-n:]


def used_topics(days_done: int = 60, days_parked: int = 3) -> set[str]:
    """normalised wiki titles / topics that must not be picked again: delivered or draft ones for `days_done`, parked or crashed ones for `days_parked`"""
    import datetime as dt
    path = ROOT / TOPICS
    out: set[str] = set()
    if not path.exists():
        return out
    today = dt.date.today()
    for line in path.read_text().splitlines():
        try:
            r = json.loads(line)
            age = (today - dt.date.fromisoformat(r["date"])).days
        except (ValueError, KeyError):
            continue
        keep = days_done if r.get("outcome") in ("delivered", "draft") else days_parked
        if age <= keep:
            out |= {_norm_topic(r.get("wiki", "")), _norm_topic(r.get("topic", ""))} - {""}
    return out


def delivered_today(per_day: int | None = None) -> bool:
    """today's quota of Shorts is already made (UTC): later schedule slots skip. The quota comes from the growth plan (1, or 2 when behind the goal)."""
    import datetime as dt
    from . import strategy
    path = ROOT / TOPICS
    today = dt.date.today().isoformat()
    done = sum(1 for line in path.read_text().splitlines() if f'"date": "{today}"' in line and '"outcome": "delivered"' in line) if path.exists() else 0
    return done >= (per_day or strategy.shorts_per_day())


def record_topic(topic: str, wiki: str, outcome: str, score: float | None = None, fmt: str | None = None) -> None:
    import datetime as dt
    path = ROOT / TOPICS
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps({"date": dt.date.today().isoformat(), "topic": topic, "wiki": wiki, "outcome": outcome, "score": score, "format": fmt}, ensure_ascii=False) + "\n")


def _format_boost() -> dict[str, float]:
    """views-based boost per format from the channel's own Shorts; the judge's scores only fill in when there are no results yet (they do not predict views: rho 0.19 on 14 Shorts)"""
    stats = topicscore.format_stats(picker.live_shorts())
    views = {f: v["boost"] for f, v in stats.items() if f in formats.FORMATS and v["n"] >= 2}
    return views or lessons.format_boost()


def pick_topic(deliver_chat: str | None = None, fmt: str | None = None) -> tuple[str, str, str]:
    """Every automatic slot explains one everyday device with a useful takeaway."""
    available = [key for key in EVERGREEN if not tracker.repeat_of(key, path=ROOT / TOPICS)]
    if HEADPHONES in available:
        return PITCHES[HEADPHONES], HEADPHONES, "how_it_works"
    data = insights.load()
    signals = (data.get("news") or []) + (data.get("trending") or [])
    words = lambda text: set(re.findall(r"[a-z]{4,}", text.lower())) - {"your", "what", "when", "with", "from", "inside", "through"}
    try:
        signals += trend_topics()[:10]
    except Exception:
        pass
    signals = [s for s in signals if isinstance(s, str)]
    live = picker.live_shorts()
    def merit(key):
        matches = sum(bool(words(key) & words(title)) for title in signals)
        return min(matches, 3)*.4 + topicscore.topic_boost(PITCHES[key], live)
    if available:
        choices = sorted(available, key=merit, reverse=True)[:4]
        def visual(key):
            try:
                return picker.visual_coverage([key, *[w for w in sorted(words(PITCHES[key]),key=lambda w:(-len(w),w)) if w not in words(key)][:2]])
            except Exception:
                return 0
        key = max(choices, key=lambda k: merit(k) + visual(k))
        return PITCHES[key], key, "how_it_works"
    # Expand within the same niche after the initial slate has been covered.
    for _ in range(3):
        batch, _ = ask("Pitch five new everyday devices, appliances or transport mechanisms. Each must answer a useful user question with visible cause and effect. No shopping, history, space, trivia, medical advice or politics. Return JSON with options, each containing topic (question), wiki (specific device article), subjects (3 distinct filmable objects).",
                       f"Already used: {tracker.covered(limit=180)}. Inspiration only: {signals[:8]}")
        for item in batch.get("options") or []:
            if not isinstance(item, dict):
                continue
            key, title = item.get("wiki"), item.get("topic")
            if not isinstance(key,str) or not isinstance(title,str) or not key or not title or tracker.repeat_of(key):
                continue
            check, _ = ask("Return JSON with everyday_device=true only for a useful explanation of a specific familiar device, appliance or vehicle component. Reject product reviews, general science and trivia.", f"{key}: {title}")
            if check.get("everyday_device") is True and picker.visual_coverage(item.get("subjects")) >= .5:
                return title, key, "how_it_works"
    raise RuntimeError("No new everyday device passed selection. Retry next slot.")


# ---------------------------------------------------------------- script -> spec -------------------------------------------
try:
    from . import gallery_hf as _gh
    HF_BLOCK = _gh.prompt_block()
except Exception:
    HF_BLOCK = "(gallery unavailable)"
try:
    from . import motionbank as _mb
    MOTION_CLIPS = ", ".join(c["name"] for c in _mb.manifest() if c.get("role", "ambient") != "object")
except Exception:                                   # the bank is optional
    MOTION_CLIPS = "none"
SYSTEM = f"""You write 25-35 second YouTube Shorts for the channel Agent Shift (brand AGENT SHIFT: how everyday technology works, one useful mechanism per episode). Output ONLY JSON.
Spec schema (JSON object): id (slug), title, voice "en-US-AndrewNeural", rate "+10%", brand "AGENT SHIFT", series_label (short upper-case tag),
Beats about something REAL that has been photographed (a named spacecraft, telescope, instrument, rocket, place, event, or an actual phenomenon such as a solar flare or an aurora) should add "photo":"<2-3 word search term for the subject, most specific first>" - a real free-licence photo (NASA / Wikimedia Commons) is used instead of generating one, which is free, credible and preferred; use it on at least 3 beats when the topic allows; keep the prompt as the fallback (the prompt must still describe the same subject with no people). Image prompts: no text/letters/numbers, NO people or faces at all (generated faces look uncanny and real people must never be generated: show an object, instrument, place, diagram-like scene or a silhouette from behind instead), documentary look with natural/practical light and real materials (no golden glow, no glowing orbs, no neon), and every beat a DIFFERENT shot type (macro, aerial, top-down, wide, silhouette). TOP-LEVEL key theme: one of "cool" (space/tech), "warm" (history/people/desert), "mono" (archival/serious), "earth" (nature/climate) - every picture is graded to it so the Short looks like one film. TOP-LEVEL key subscribe {{"title":"SUBSCRIBE","sub":"for more like this"}} (never a hud element), sources {{beat_key: "citation incl. URL"}}, beats[].
beat: key ("hook","b1".."b6","outro"), img ("s0.jpg"... unique per picture; reuse a name only to show the SAME picture again),
prompt (ONLY on the first beat that uses an img: photoreal cinematic 9:16 image prompt, no text, no logos, no real people's faces),
focal [x,y] 0-1, say (one or two short spoken sentences; write numbers as DIGITS like 1960, 8.3 billion, 17% - the voice reads them and the captions show them, so never spell a number out), hud[] on-screen elements, sfx optional [[word,"impact|pop|ding|whoosh",vol]].
hud element: {{"t": one of {sorted(HUD_TYPES)}, ...}}  bubble{{text}} title{{html with *accent*}} chip{{text,col}} big{{text,col,count?}} label{{text}}
sub{{html}} rows{{items:[[label,value,unit,col]],stagger}} chain{{steps:[[a,b]]}} list{{items:[[emoji,a,b]]}} stamp{{text,col}}; col in cy|am|ir|ok.
Motion graphics (use at least 2 per Short, vary them, prefer data ones when you have numbers): bars{{items:[[name,value,col]],unit}} line{{values:[numbers],labels:[first,last],col}}
ring{{pct:0-100,label,col}} delta{{text:"+176%",dir:"up|down",col}} kinetic{{text:"words with *accent*"}} tape{{text,col}} toast{{title,sub,icon}} cursor{{text}}.
GALLERY motion graphics (real open-source HyperFrames components rendered with YOUR text/numbers): {{"t":"hf","name":<one below>,"vars":{{...}},"at":"word","dur":2.5}}
{HF_BLOCK}
Use at least 2 hf elements per Short, a different name each time, one per beat, never next to another big element in the same beat; vars must hold real values from FACTS.
Any element may add "fx":"shine".
LOOK (required, top-level "look"): one visual language for the whole Short, from a professional motion-graphics style library: {looks.prompt_block()}.
Choose the one that fits the topic. GRAPHIC BEATS: a beat about an idea, a number, a scale or a comparison that has no real filmable subject sets "graphic": true
(no photo, footage or prompt needed): the look's designed ground with big type, the number and a gallery graphic carries it - clean, like a studio motion graphic.
Use 2-4 graphic beats per Short (never an AI picture of a real named object); real photos or footage for real subjects.
Moving-picture layers (optional, they make a still feel like video): beat "footage":"<2-3 concrete nouns, MOST SPECIFIC FIRST>" swaps that beat's picture for a real moving clip (NASA, or free stock video for any real, filmable subject: lava, ocean waves, clouds, cells, city lights)
(at most 3 per Short, never people or text, e.g. "asteroid impact", "volcano eruption", "ocean waves aerial"; a still is still required as fallback). Use real footage on 3 beats whenever the subject can be filmed. Beat "motion":"<clip>" picks a light layer
over the picture: {MOTION_CLIPS}; omit it and one is chosen from the mood. Do not stack two big elements in one beat (max ~1100px tall total).
EVERY hud element needs "at": a word that appears in that beat's "say" (exact word) - the element appears when it is spoken.
GOAL: every Short is built to earn: the channel's target is 1,000,000 views per Short and YouTube Partner Programme eligibility. Retention decides reach, so: a hook that promises something concrete in the first 2 seconds, a new fact or twist every beat, no filler, a last line that makes viewers replay or follow. Follow CHANNEL INSIGHTS (lessons, weakest stage, target progress) when they exist.
Hook = first beat: a surprising promise in <=2 seconds, with a bubble (the text the FORMAT gives) and a title. Last beat: resolve the opening with visible proof. End on a return to the opening shot with new meaning. No generic follow line.
DIRECT THE FILM before writing. Choose a single observable puzzle and a surprising mechanism. Plan the visual proof first.
Start mid-action on a specific object, with the surprise visible on mute. First spoken sentence <=7 words. Show a first answer by beat two.
Build from wide context to a close detail to cause and effect. Match the direction of movement across cuts. Favor a reveal, cutaway,
side-by-side demonstration or measured comparison over a list. Each beat must add new visible information. No decorative filler.
For ball bearing mechanics use the exact footage query "ball bearing cage" for an original animated cutaway.
Use footage on the opening, mechanism and reveal where possible, with different exact subject searches. Use diagrams for invisible processes.
Use one focal point per frame, short labels clear of the subject, sparse sound cues with numeric gain 0-1. Avoid repeating the narration in HUD.
Make the final title a specific question or unexpected fact. Do not disguise generated imagery as evidence.
Facts: use ONLY the supplied FACTS. Every number you write (digits in hud text or numbers in say) must be present in FACTS. Never invent statistics.
7-9 beats total, ~72-84 spoken words (hard max 112; the video must be under 45 s). Keep each hud text short (<=28 chars), written with digits not spelled numbers, as a complete short noun phrase (<=4 words, never a sentence fragment). No claims about real private individuals."""


WORDNUM = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
                                         "seventeen eighteen nineteen twenty".split())}
CLAIM_STOP = {"about", "around", "nearly", "almost", "more", "less", "than", "over", "under", "every", "only", "just", "with", "that", "this", "there",
              "their", "which", "would", "could", "have", "been", "were", "they", "from", "into", "what", "when", "where", "while", "times", "some"}


MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def _stems(text: str) -> set[str]:
    """5-letter word stems (4+ letter words) plus month names, so '13 Nov' and '13 November' share context"""
    words = re.findall(r"[a-z]+", text.lower())
    return {w[:5] for w in words if len(w) >= 4 and w not in CLAIM_STOP} | {"month:" + w[:3] for w in words if w[:3] in MONTHS and len(w) >= 3}


@functools.lru_cache(maxsize=8)
def _fact_sentences(facts_text: str) -> list[tuple[set, set]]:
    """per FACTS sentence: (number values in it, 5-letter stems of its words)"""
    out = []
    for sent in re.split(r"(?<=[.!?])\s+", facts_text):
        vals = _values(sent) | {float(WORDNUM[w]) for w in re.findall(r"[a-z]+", sent.lower()) if w in WORDNUM}
        out.append((vals, _stems(sent)))
    return out


def _number_supported(num: str, facts_text: str, context: str = "") -> bool:
    """a number is supported only if a FACTS sentence holds the same value (1% rounding allowed) AND shares a word with the claim's context
    ('22 humans' is not supported by '± 22 meters'). Whole numbers 1-5 are free (counts and ranks); a year only needs to be in FACTS."""
    try:
        v = float(num.replace(",", "").rstrip("."))
    except ValueError:
        return True
    if v in (1, 2, 3, 4, 5):      # list counts and ranks ('5 facts', step 4)
        return True
    ctx = _stems(context)
    year = v.is_integer() and 1000 <= v <= 2100 and "." not in num and "," not in num
    distinctive = len(re.sub(r"\D", "", num).strip("0")) >= 3 or year       # 2,550 or 10,935 cannot collide by chance; 22 or 92 easily can
    for vals, stems in _fact_sentences(facts_text):
        scaled = [v * m for m in (1, 1e3, 1e6, 1e9, 1e12)]             # '8.3' on screen for 8,300,678,395 (8.3B)
        if any(abs(sv - x) <= 0.01 * max(abs(x), 1) for x in vals for sv in scaled) and (distinctive or v * 10 % 10 or not ctx or ctx & stems):
            return True
    return False


PEOPLE = re.compile(r"\b(portrait|face|faces|man|men|woman|women|person|scientist|physicist|child|children|boy|girl|elderly|selfie|headshot)\b", re.I)   # close-up people: generated faces look uncanny
BEHIND = re.compile(r"silhouette|from behind|back view|backs? turned|no faces?|faceless", re.I)


SCALE = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12}


def _values(text: str) -> set[float]:
    """every number in a text as a value, with 'million'/'billion' etc. applied: '100 million' -> 1e8 (and 100)"""
    out: set[float] = set()
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*(thousand|million|billion|trillion)?", text, re.I):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        out.add(v)
        if m.group(2):
            out.add(v * SCALE[m.group(2).lower()])
    return out


def _said(num: str, spoken: set[float]) -> bool:
    try:
        v = float(num.replace(",", "").rstrip("."))
    except ValueError:
        return True
    return any(abs(v - s) <= 0.01 * max(abs(s), 1) for s in spoken)


SHOWN_FIELDS = ("text", "html", "title", "sub", "label", "end", "prefix", "wordmark", "kicker", "body", "keyword", "note")   # text a viewer reads (chart data is exempt)


def validate_spec(spec: dict, facts_text: str) -> list[str]:
    errs, keys, seen = [], set(), set()
    if not isinstance(spec, dict) or not isinstance(spec.get("beats"), list) or not all(isinstance(b, dict) for b in spec["beats"]):
        return ["the spec must be a JSON object whose beats are a list of objects (not strings)"]
    beats = spec.get("beats") or []
    if not 6 <= len(beats) <= 10:
        errs.append(f"need 6-10 beats, got {len(beats)}")
    for k in ("id", "title", "sources"):
        if not spec.get(k):
            errs.append(f"missing {k}")
    if not re.fullmatch(r"[a-z0-9-]+", str(spec.get("id", ""))):
        errs.append("id must be a lowercase slug")
    spoken = _values(" ".join(str(b.get("say", "")) for b in beats))     # the judge rejects screen/narration mismatches
    words = 0
    for b in beats:                       # the subscribe card is added by the pipeline; drop any the writer put in hud
        if isinstance(b.get("hud"), list):
            for e in b["hud"]:            # models sometimes name the element kind "type"/"kind": accept it
                if isinstance(e, dict) and "t" not in e:
                    for alt in ("type", "kind", "element"):
                        if alt in e:
                            e["t"] = e.pop(alt)
                            break
                if isinstance(e, dict) and e.get("t") in ("title", "sub"):
                    if not isinstance(e.get("html"), str) or not e["html"].strip():
                        from html import escape
                        for field in ("text", "title", "label", "sub"):
                            if isinstance(e.get(field), str) and e[field].strip():
                                e["html"] = escape(e.pop(field).strip(), quote=False)
                                break
                        else:
                            errs.append(f"{b.get('key')}: {e['t']} needs visible text in html")
                if isinstance(e, dict) and e.get("t") in gallery_hf.names():       # {"t":"titlecard-lockup", ...} -> {"t":"hf","name":"titlecard-lockup","vars":{...}}
                    name = e.pop("t")
                    given = e.pop("vars", None) if isinstance(e.get("vars"), dict) else {}
                    keep = {k: e.pop(k) for k in ("at", "dur", "h") if k in e}
                    given.update({k: v for k, v in e.items() if k != "name"})
                    e.clear()
                    e.update({"t": "hf", "name": name, "vars": given, **keep})
            b["hud"] = [e for e in b["hud"] if isinstance(e, dict) and e.get("t") != "subscribe"]
    for b in beats:
        k = b.get("key", "?")
        if k in keys:
            errs.append(f"duplicate key {k}")
        keys.add(k)
        if not b.get("say"):
            errs.append(f"{k}: no say")
            continue
        words += len(b["say"].split())
        for sent in re.split(r"(?<=[.!?])\s+", b["say"]):
            for num in re.findall(r"\d[\d,\.]*\d|\d", sent):
                if not _number_supported(num, facts_text, sent):
                    errs.append(f"{k}: spoken number {num} ('{sent[:60]}') is not in FACTS in that context - use a number FACTS gives for this exact thing, or drop it")
        if b.get("graphic"):                          # pure motion graphics: the look's designed ground, so no picture terms are needed
            for k2 in ("photo", "footage"):
                b.pop(k2, None)
            b.setdefault("prompt", "graphic ground")
        if b.get("img") not in seen:
            seen.add(b.get("img"))
            if not b.get("prompt") and (b.get("photo") or b.get("footage")):       # the writer gave a real-photo/footage term: that is also the fallback prompt
                b["prompt"] = f"documentary photograph of {b.get('photo') or b.get('footage')}, natural light, no text, no people"
            if not b.get("prompt"):
                errs.append(f"{k}: first use of {b.get('img')} needs a prompt")
        pr = str(b.get("prompt", ""))
        if PEOPLE.search(pr) and not BEHIND.search(pr):
            errs.append(f"{k}: image prompt shows a person ({PEOPLE.search(pr).group(0)}); generated faces look uncanny - describe an object, instrument, place or a silhouette from behind")
        sw = {re.sub(r"[^a-z0-9]", "", w.lower()) for w in b["say"].split()}
        for e in b.get("hud", []):
            if re.sub(r"[^a-z0-9]", "", str(e.get("at", "")).lower()) not in sw:      # auto-repair: anchor to the first substantial spoken word
                cand = [w for w in b["say"].split() if len(re.sub(r"[^A-Za-z0-9]", "", w)) > 3]
                if cand:
                    e["at"] = re.sub(r"[^A-Za-z0-9'-]", "", cand[0])
            if e.get("t") not in HUD_TYPES:
                errs.append(f"{k}: bad hud type {e.get('t')}")
            if e.get("t") == "hf":
                gallery_hf.repair(e)
                errs += [f"{k}: {m}" for m in gallery_hf.check(e)]
            if re.sub(r"[^a-z0-9]", "", str(e.get("at", "")).lower()) not in sw:
                errs.append(f"{k}: hud at={e.get('at')!r} is not a word in say")
            shown_vars = {kk: vv for kk, vv in (e.get("vars") or {}).items() if kk not in ("start", "dur", "duration", "emphasize")} if isinstance(e.get("vars"), dict) else {}
            blob = json.dumps({k: v for k, v in {**e, "vars": shown_vars}.items() if k in ("text", "html", "items", "steps", "values", "pct", "title", "sub", "label", "vars")}, ensure_ascii=False)
            for num in re.findall(r"\d[\d,\.]*\d|\d", re.sub(r"<[^>]+>", " ", blob.replace('"at"', ""))):
                if not _number_supported(num, facts_text, re.sub(r"<[^>]+>|[{}\[\]\"]", " ", blob) + " " + b["say"]):
                    errs.append(f"{k}: on-screen number {num} is not in FACTS in that context - use a number FACTS gives for this exact thing, or drop it")
            shown = " ".join(str(v) for kk, v in {**e, **(e.get("vars") if isinstance(e.get("vars"), dict) else {})}.items() if kk in SHOWN_FIELDS)
            for num in re.findall(r"\d[\d,\.]*\d|\d", re.sub(r"<[^>]+>", " ", shown)):
                said_here = re.findall(r"\d[\d,\.]*\d|\d", b["say"])                      # only a beat that speaks numbers can contradict its screen
                if said_here and not _said(num, spoken) and num not in ("1", "2", "3", "4", "5"):
                    errs.append(f"{k}: on-screen number {num} is never spoken - say exactly that number or remove it from the screen")
    if 128 < words <= 140 and not errs:
        spec["rate"] = "+28%"                      # slightly long script: speak faster instead of throwing it away (still under 50 s)
    elif not 70 <= words <= 128:
        errs.append(f"spoken words {words} outside 70-128")
    elif words > 100 and not errs:
        spec["rate"] = "+20%"                      # long script: speak faster so the Short stays <= ~45 s
    nfoot = 0
    for b in beats:                                   # optional moving layers: sanitise instead of failing the script
        if b.get("footage"):
            nfoot += 1
            if nfoot > 3 or not isinstance(b["footage"], str) or len(b["footage"]) > 60:
                b.pop("footage")
        if b.get("motion") not in (None, False) and b["motion"] not in MOTION_CLIPS.split(", "):
            b.pop("motion")
    names_seen: set = set()
    for b in beats:                                   # repair: one gallery graphic per beat and each component once; extras are dropped while 2+ remain
        kept = []
        for e in b.get("hud", []):
            if e.get("t") == "hf" and (e.get("name") in names_seen or any(x.get("t") == "hf" for x in kept)):
                if sum(1 for bb in beats for x in bb.get("hud", []) if x.get("t") == "hf") > 2:
                    continue
            if e.get("t") == "hf":
                names_seen.add(e.get("name"))
            kept.append(e)
        b["hud"] = kept
    hfs = [e for b in beats for e in b.get("hud", []) if e.get("t") == "hf"]
    if len(hfs) < 2:
        errs.append("use at least 2 gallery motion graphics (hud element t=hf) in the Short")
    if len({e.get("name") for e in hfs}) < len(hfs):
        errs.append("each hf gallery component may be used only once per Short")
    for b in beats:
        if sum(1 for e in b.get("hud", []) if e.get("t") == "hf") > 1:
            errs.append(f"{b.get('key')}: at most one hf element per beat")
    if spec.get("theme") not in ("cool", "warm", "mono", "earth"):
        spec["theme"] = "cool"
    if beats and not any(e.get("t") == "bubble" for e in beats[0].get("hud", [])):
        errs.append("hook needs a bubble")
    return sorted(set(errs))


def too_similar(spec: dict) -> float:
    path = ROOT / LIMITS["history"]
    if not path.exists():
        return 0.0
    mine = spec["title"].lower() + " " + " ".join(b["say"].lower() for b in spec["beats"])
    best = 0.0
    for line in path.read_text().splitlines()[-30:]:
        h = json.loads(line)
        best = max(best, difflib.SequenceMatcher(None, mine, h["blob"]).ratio())
    return best


SCREEN_FIELDS = ("text", "html", "title", "sub", "label", "wordmark", "kicker", "prefix", "options", "keyword", "note", "body", "end", "suffix")


def screen_text(spec: dict) -> str:
    """every word a viewer reads on screen, per beat (graphics included)"""
    out = []
    for b in spec.get("beats", []):
        bits = []
        for e in b.get("hud", []):
            bits += [str(e.get(k)) for k in SCREEN_FIELDS if e.get(k)] + [str(v) for k, v in (e.get("vars") or {}).items() if k in SCREEN_FIELDS and v]
            bits += [" ".join(map(str, row)) for row in (e.get("items") or []) if isinstance(row, (list, tuple))]
        out.append(f"[{b.get('key')}] SAYS: {b.get('say', '')} | SCREEN: {' / '.join(bits)}")
    return "\n".join(out)


def device_focus(spec: dict) -> list[str]:
    """Keep product listing details out of mechanism explainers, even if sourced."""
    text = str(spec.get("title", "")) + " " + screen_text(spec)
    errors = []
    if re.search(r"[$€£₹]\s*\d|\b(?:dollars?|rupees?|euros?|USD|INR|MSRP|retails? for|sells? for)\b", text, re.I):
        errors.append("Remove product prices. Use that beat to explain the mechanism or show its practical effect.")
    if re.search(r"\b(?:battery|batteries|charge|runtime|operation)\b[^.!?\n]{0,85}\b\d+\s*(?:hours?|hrs?)\b|\b\d+\s*(?:hours?|hrs?)\b[^.!?\n]{0,60}\b(?:battery|batteries|operation|playback|per charge)\b", text, re.I):
        errors.append("Remove model-specific battery runtime. Demonstrate what changes for the viewer instead.")
    return errors


def audit_claims(spec: dict, facts_text: str) -> list[str]:
    """before a render is spent: every claim the script makes (spoken or on screen) must be stated or directly implied by FACTS. The judge fails the Short
    for accuracy otherwise (the writer adds materials, causes and quantities from its own knowledge). One cheap text call; skipped if the free LLMs are busy."""
    try:
        out, _ = ask("You are a strict fact auditor for a science Short. Compare the SCRIPT with FACTS (the only allowed source). List every factual claim in the script "
                     "(spoken or on screen) that FACTS contradict or go beyond: named things, materials, causes, mechanisms, dates and quantities. Do NOT flag "
                     "adjectives or hype words (huge, colossal, amazing), common-knowledge definitions, rhetorical questions, opinions, framing, or lists of style words "
                     "on screen; only a concrete claim a viewer could check and find unsupported or wrong. Return ONLY JSON {\"unsupported\":[{\"beat\":\"key\",\"claim\":\"...\",\"fix\":\"say only what FACTS state\"}]}.",
                     f"FACTS:\n{facts_text[:9000]}\n\nSCRIPT:\n{screen_text(spec)}", prefer=["gemini", "groq", "openrouter"], wait=False)
    except Exception as e:  # noqa: BLE001 - the audit is an extra check, never a reason to lose a script
        print(f"   claims audit skipped ({str(e)[:80]})", flush=True)
        return []
    bad = out.get("unsupported") if isinstance(out, dict) else None
    return [f"{x.get('beat', '?')}: unsupported claim '{str(x.get('claim', ''))[:90]}' - {str(x.get('fix', 'say only what FACTS state'))[:80]}" for x in (bad or []) if isinstance(x, dict)][:6]


WRITER_FACTS = 7000          # characters of FACTS the writer sees (validation still checks against all of it); keeps the prompt under Groq's free request limit
WRITER_HINT = 2200


def allowed_numbers(facts_text: str, limit: int = 28) -> str:
    """the numbers FACTS really state, each with a few words of context: the writer may use these and no others (it kept inventing ratios and round-ups)"""
    out, seen = [], set()
    for sent in re.split(r"(?<=[.!?])\s+", facts_text):
        for m in re.finditer(r"\d[\d,]*(?:\.\d+)?(?:\s*(?:thousand|million|billion|trillion|%|percent|km|kg|m|kN|kW|hp|tonnes?|years?|days?))?", sent):
            tok = m.group(0).strip().rstrip(",.")
            if tok in seen or tok in ("1", "2", "3"):
                continue
            seen.add(tok)
            w = re.sub(r"\s+", " ", sent[max(0, m.start() - 40):m.end() + 30]).strip()
            out.append(f"{tok}  ({w})")
            if len(out) >= limit:
                return "\n".join(out)
    return "\n".join(out)


def _normalise_imgs(spec: dict) -> None:
    """a writer once named a picture 's1.mp4' (the footage file name); the renderer then crashed with 'shot image missing: img/s1.mp4'. Pictures are always .jpg here: footage is attached
    through the beat's "footage" key, never through "img"."""
    for b in spec.get("beats", []):
        img = b.get("img")
        if isinstance(img, str) and not img.lower().endswith((".jpg", ".jpeg", ".png")):
            b["img"] = re.sub(r"\.[A-Za-z0-9]+$", "", img) + ".jpg"


def write_spec(topic: str, facts: dict, notes: list[str] | None = None, fmt: str | None = None) -> tuple[dict, str]:
    fmt = fmt if fmt in formats.FORMATS else formats.choose(recent_formats())
    user = f"TOPIC: {topic}\n{formats.prompt_block(fmt)}\nFACTS (source {facts['url']}):\n{facts['text'][:WRITER_FACTS]}\n"
    if topic in PITCHES.values():
        user += "Focus on one familiar device, a visible mechanism and one practical implication. Each beat must help answer the opening question. Show a practical takeaway. Omit prices, brand comparisons, model-specific specifications and battery runtimes. Do not exaggerate partial effects into total results.\n"
    if topic == PITCHES[HEADPHONES]:
        user += "Show over-ear headphones and an airplane cabin. Contrast steady engine hum and a nearby voice. Explain the microphone and opposing sound, never promise total silence. On the anti-noise beat use footage query 'anti noise waves', no graphic flag, no cuts and minimal HUD.\n"
    nums = allowed_numbers(facts["text"])
    user += ("\nALLOWED NUMBERS (the only numbers FACTS state). Use a number on screen or in narration ONLY if it is in this list AND means the same thing there. "
             "Never compute, round up, convert, count or compare ('52 cars', '23 times more', '5 parts', 'a small town'): if no listed number fits a beat, use none in that beat.\n" + nums + "\n")
    hint = insights.hint()
    if hint:
        user += f"\nCHANNEL INSIGHTS (advisory, never a source of facts): {hint[:WRITER_HINT]}\n"
    try:                                                 # the weekly style radar: what faceless-Short edits get traction now (advisory)
        tk = [t for t in (json.loads((ROOT / "data" / "style_radar.json").read_text()).get("takeaways") or []) if isinstance(t, str)]
        if tk:
            user += f"\nSTYLE RADAR (what editing styles are winning in faceless Shorts right now; apply what serves this Short, never facts): {' | '.join(t[:150] for t in tk[:3])}\n"
    except (OSError, ValueError):
        pass
    learned = lessons.rules()
    if learned:                                          # complaints that keep coming back are avoided from the first attempt
        user += "\nSTANDING RULES LEARNED FROM PAST JUDGE REJECTIONS (follow them):\n- " + "\n- ".join(learned)
    out_different = variety.brief(fmt)
    if out_different:                                    # the recent Shorts must not look like this one (decided by code, not hope)
        user += "\n" + out_different + "\n"
    if notes:
        user += "\nFIX THESE PROBLEMS FROM THE LAST ATTEMPT:\n- " + "\n- ".join(notes)
    order = [["groq", "opencode", "gemini", "openrouter"], ["opencode", "gemini", "groq", "openrouter"], ["opencode", "gemini", "groq", "openrouter"]]
    for n in range(5):
        spec, prov = ask(SYSTEM, user, prefer=order[n // 2 % 3])      # a model that keeps failing the schema is swapped out
        errs = validate_spec(spec, facts["text"])
        if not errs and fmt == "how_it_works":
            errs.extend(device_focus(spec))
        if not errs:
            errs = audit_claims(spec, facts["text"])             # unsupported claims are fixed before any render is spent; every attempt is checked (the judge still gates accuracy)
            if errs:
                print("   claims audit:", "; ".join(errs)[:300], flush=True)
        if not errs:
            spec.setdefault("sources", {})["wiki"] = facts["url"]
            for i, u in enumerate(facts.get("extra_sources") or [], 1):
                spec["sources"][f"ref{i}"] = u
            if topic == PITCHES[HEADPHONES]:
                matches = [b for b in spec["beats"] if re.search(r"oppos|inverse|anti.noise|opposite|cancel.*wave", b["say"], re.I)]
                if not matches:
                    user += "\nExplain the opposing wave in its own beat."
                    continue
                beat = matches[0]
                for other in spec["beats"]:
                    if other.get("footage") == "anti noise waves":
                        other.pop("footage")
                if not beat.get("img"):
                    beat["img"] = beat["key"] + ".jpg"
                beat.update(footage="anti noise waves", graphic=False, photo="over ear headphones", prompt="Over ear headphones on a desk", cuts=[], hud=[])
            spec["format"] = fmt
            _normalise_imgs(spec)
            smap = stylemap.choose(spec, fmt, picker.live_shorts())      # topic -> look + colour theme, rotated away from the recent ones, learned from results
            spec["look"], spec["theme"], spec["style_map"] = smap["look"], smap["theme"], {k: smap[k] for k in ("class", "why", "lemo_style")}
            print(f"   style: {smap['look']} / {smap['theme']} for class {smap['class']} ({smap['why']})", flush=True)
            spec["series_label"] = spec.get("series_label") or formats.FORMATS[fmt]["label"]
            return spec, prov
        user += "\nYour last JSON failed validation: " + "; ".join(errs) + "\nReturn corrected JSON."
    raise RuntimeError("script failed validation 5x: " + "; ".join(errs))


# ---------------------------------------------------------------- judge (different model than the writer) ------------------
JUDGE = f"""You are a strict YouTube Shorts reviewer. You see a time-ordered contact sheet of REAL frames plus the narration and the fact sources.
Score 1-10: hook (do the first frames make a clear, surprising promise), visual_quality (real-looking imagery; penalise garbled text, warped objects,
extra fingers, soft/blurry pictures), accuracy (every claim and number on screen and in the narration is stated by the FACTS for that same thing - e.g. '22 crewed descents' does not support '22 humans'; score 5 or less for any such error), originality (new angle, not a re-cut),
policy (nothing misleading or against YouTube rules), visual_variety (different picture/camera every ~3-5 s), polish (lighting, no AI artefacts,
no clipped text), hierarchy (one focal point, legible type), consistency (one visual language), payoff (last frame closes the loop).
List wrong or generic stand-ins for specific subjects in visual_mismatches as beat and corrective action strings. Return an empty array when all subjects match.
Also list concrete fixes. Return JSON {{"visual_mismatches":[],"scores":{{"hook":n,"visual_quality":n,"accuracy":n,"originality":n,"policy":n,"visual_variety":n,
"polish":n,"hierarchy":n,"consistency":n,"payoff":n}},"fixes":["beat key: change"],"failing_part":"script|images|voice|none"}}.
Pass marks: {PASS}. Score visual_quality <=6 for a wrong subject, misleading reconstruction or imagery unrelated to the claim.
Score visual_variety <=6 for repeated assets disguised by zooms or changing captions. Score hook <=6 if the opening needs sound to make sense.
Score payoff <=6 unless the closing resolves the promise. Give a beat-specific replacement visual for every weak shot."""


SOFT = ("originality", "visual_variety")           # the harshest, most subjective dimensions: low scores there lower the average but do not block


def review_bar(s: dict) -> bool:
    """good enough to put in front of the owner, who is the final gate (/approve): safe and accurate for certain, a real hook, nothing badly broken and a decent average.
    The old all-scores-7+ bar was never met on free-tier imagery, so nothing was delivered for days."""
    if not s:
        return False
    return (s.get("policy", 0) >= 10 and s.get("accuracy", 0) >= 9 and s.get("hook", 0) >= 7
            and min(v for k, v in s.items() if k not in SOFT) >= 5 and min(s.values()) >= 3 and sum(s.values()) / len(s) >= 6.8)


def judge(run: Path, spec: dict, writer: str) -> dict:
    sheet = (run / "sheet.jpg").read_bytes()
    narr = " ".join(b["say"] for b in spec["beats"])
    facts = (spec.get("_facts") or {}).get("text", "")[:12000]          # the judge can only check accuracy if it sees what the Short is based on
    out, prov = ask(JUDGE, f"NARRATION: {narr}\nSOURCES: {json.dumps(spec['sources'])[:600]}\nFACTS (the only allowed source; any number or claim on screen or in the "
                           f"narration that these FACTS do not say, or say about something else, is an accuracy error):\n{facts}", image=sheet, exclude=writer)
    raw = out.get("scores")
    floors = {**PASS, "visual_variety": 7, "polish": 7, "hierarchy": 7, "consistency": 7, "payoff": 7}
    s = {k: v for k, v in raw.items() if k in floors and type(v) in (int, float) and 1 <= v <= 10} if isinstance(raw, dict) else {}
    if len(s) != len(floors):
        raise RuntimeError("incomplete frame review")
    weak = [f"{k}: scored {s[k]}, need {v}" for k, v in floors.items() if s[k] < v]
    mismatches = out.get("visual_mismatches", [])
    if not isinstance(mismatches, list):
        raise RuntimeError("invalid visual mismatch review")
    weak.extend("Replace mismatched subject: " + str(note)[:250] for note in mismatches[:5])
    fixes = out.get("fixes") or []
    if not isinstance(fixes, list):
        fixes = [str(fixes)]
    # Legacy reviewers sometimes report a mismatch only in their prose.
    for note in fixes:
        if re.search(r"generic (?:microscopic |stock )?(?:stock|landscape|image|photo|footage|clip)|wrong (?:species|animal|subject)|unrelated (?:image|photo|clip|footage)", str(note), re.I):
            weak.append("Replace mismatched subject: " + str(note)[:250])
    ok = review_bar(s) and not weak
    out["fixes"] = weak + [str(f) for f in fixes if isinstance(f, str)]
    # safe_zone is measured by code (qa_v2.safe_zone_overlay), not opinion: it is only recorded here as passing because the hard gate passed first
    (run / "vision.json").write_text(json.dumps({"scores": {**s, "safe_zone": 10}, "verdict": "approve" if ok else "revise",
                                                 "fixes": out.get("fixes", []), "judge": prov}, indent=1))
    return {"approved": ok, "scores": s, "fixes": out.get("fixes", []), "failing": out.get("failing_part", "script"), "judge": prov}


# ---------------------------------------------------------------- delivery -------------------------------------------------
def encode_for_telegram(src: Path, dst: Path) -> Path:
    for crf in (23, 26, 29):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-c:v", "libx264", "-preset", "slow", "-crf", str(crf), "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", "-c:a", "copy", str(dst)], check=True)
        if dst.stat().st_size < LIMITS["max_mb"] * 2**20:
            return dst
    raise RuntimeError("cannot get under the Telegram size limit")


def telegram(text: str, video: Path | None = None, chat: str | None = None) -> bool:
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), chat or os.environ.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        print("[telegram] not configured; skipped:", text[:120])
        return False
    base = f"https://api.telegram.org/bot{tok}/"
    if video:
        with open(video, "rb") as f:
            r = httpx.post(base + "sendVideo", data={"chat_id": chat, "caption": text[:1000], "supports_streaming": "true"}, files={"video": f}, timeout=300)
    else:
        r = httpx.post(base + "sendMessage", data={"chat_id": chat, "text": text[:4000]}, timeout=60)
    print(f"[telegram] {'video' if video else 'message'} sent" if r.status_code == 200 else f"[telegram] FAILED HTTP {r.status_code}: {r.text[:200]}", flush=True)
    return r.status_code == 200


def caption(spec: dict, j: dict) -> str:
    return (f"{spec['title'][:60]} #shorts\n\nJudge {j['judge']}: {j['scores']}\nSources: {json.dumps(spec['sources'], ensure_ascii=False)[:600]}\n"
            "Approved by the automatic review. The upload pack follows; check the upload notification for publication status.")


# ---------------------------------------------------------------- the loop -------------------------------------------------
def finish(spec: dict, writer: str, out: Path, deliver: bool, chat: str | None) -> tuple[bool, list[str], Path, dict | None]:
    """render + hard gates + judge + (on approval) ledger + Telegram. Cached stills are reused. Returns (approved, notes, run_dir, judge)."""
    out.mkdir(parents=True, exist_ok=True)
    sp = out / f"{spec['id']}.spec.json"
    sp.write_text(json.dumps(spec, ensure_ascii=False, indent=1))
    from . import produce            # heavy deps (opencv, playwright) load only when a render is needed
    m = produce.run(sp, out)
    run_dir = out / spec["id"]
    bad = [k for k, v in m["checks"].items() if v != "pass" and k != "vision"]
    if bad:
        return False, [f"hard gate failed: {k}: {m['checks'][k]}" for k in bad], run_dir, None
    j = None
    for n in range(3):                            # the judge call is the one that must not be lost after a 5-minute render: wait out the throttle
        try:
            j = judge(run_dir, spec, writer)
            break
        except RuntimeError as e:
            print(f"   judge unavailable ({n + 1}/3):", str(e)[:200], flush=True)
            if n < 2:
                time.sleep(90)
    if j is None:                                # still no judge: this attempt cannot be scored, the next one may be
        return False, ["judge unavailable; keep the script and visuals as they are"], run_dir, None
    print("   judge:", j, flush=True)
    lessons.record(spec, j["scores"], j.get("fixes") or [])
    res = produce.regate(run_dir, run_dir / "vision.json")
    from . import learning, scorecard
    card = scorecard.build(spec, run_dir, j["scores"])
    print(f"   scorecard: {scorecard.summary_line(card)} | fix first: {card.get('fix_first')} | guidelines ok: {card['policy']['ok']}", flush=True)
    try:
        (run_dir / "scorecard.json").write_text(json.dumps(card, indent=1, ensure_ascii=False))
        learning.record_features(spec, run_dir, card["stages"])
        with open(ROOT / "data" / "scorecards.jsonl", "a") as f:
            f.write(json.dumps({"spec_id": spec["id"], "stages": card["stages"], "policy_ok": card["policy"]["ok"]}) + "\n")
    except OSError:
        pass
    bad_policy = [c for c in card["policy"]["checks"] if c["hard"] and not c["ok"]]
    if j["approved"] and res["passed"] and not bad_policy:
        final = encode_for_telegram(run_dir / "final.mp4", run_dir / "telegram.mp4")
        ledger = ROOT / LIMITS["history"]
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with open(ledger, "a") as f:
            f.write(json.dumps({"id": spec["id"], "title": spec["title"], "scores": j["scores"],
                                "blob": spec["title"].lower() + " " + " ".join(b["say"].lower() for b in spec["beats"])}) + "\n")
        variety.record(spec)                             # the style ledger the next run's variety brief reads
        from . import pack
        text = pack.build(spec, [run_dir / "img" / "credits.json", run_dir / "vid" / "credits.json"])
        (run_dir / "publish.md").write_text(text)
        if deliver:
            telegram(caption(spec, j), final, chat)
            telegram(text, chat=chat)                        # second message: the full upload pack, ready to paste
        return True, [], run_dir, j
    fixes = ([card["fix_first"]] if card.get("fix_first") else []) + [f"guideline check failed: {c['check']} ({c['note']})" for c in bad_policy] + (j["fixes"] or [])
    sc = j["scores"]
    if sc.get("accuracy", 0) < 9 and sc.get("visual_variety", 0) >= 7 and min(sc.get("visual_quality", 0), sc.get("polish", 0), sc.get("consistency", 0)) >= 8:       # the look works: change the claims, not the visuals
        fixes = ["KEEP exactly the same look, graphic beats, layout and visual style; they scored 8+ for visuals, polish and consistency. Change ONLY the wording that FACTS do not support."] + \
                [f for f in fixes if not re.search(r"visual|image|picture|photo|footage|render|variety|text size|legib|font", f, re.I)]
    return False, fixes or ["raise visual quality and accuracy"], run_dir, j


def send_draft(spec: dict, run_dir: Path, j: dict, chat: str | None) -> None:
    final = encode_for_telegram(run_dir / "final.mp4", run_dir / "telegram.mp4")
    telegram("DRAFT (the automatic judge did not approve it, you decide). Weakest: " +
             ", ".join(f"{k} {v}" for k, v in sorted(j["scores"].items(), key=lambda kv: kv[1])[:3]) +
             "\nFixes: " + " | ".join(j["fixes"])[:500] + "\n\n" + caption(spec, j) + credits_line(run_dir) +
             "\nReply /approve to get the publish pack, or describe a change.", final, chat)


def credits_line(run_dir: Path) -> str:
    out = ""
    cj = run_dir / "img" / "credits.json"
    if cj.exists():
        c = json.loads(cj.read_text())
        out += "\nPhoto credits: " + "; ".join(f"{v['file']} ({v['license']}, {v['artist'][:40]})" for v in c.values())
    vj = run_dir / "vid" / "credits.json"
    if vj.exists():
        out += "\nFootage: " + "; ".join(f"{v['title'][:50]} ({v['center']}, {v['source']})" for v in json.loads(vj.read_text()).values())
    return out


def facts_for(topic: str, wiki: str | None, facts_file: Path | None, deliver: bool, chat: str | None) -> dict:
    if wiki == HEADPHONES and topic == PITCHES[HEADPHONES] and not facts_file:
        return {"title": HEADPHONES, "url": "https://www.sony.com/electronics/support/articles/00203389",
                "text": "Noise-cancelling headphones pick up surrounding noise with a microphone. The headphones generate an opposing sound wave. When the sounds combine at the ear, the unwanted sound is reduced, not completely removed. Active noise cancellation works especially well for steady low-frequency sounds such as airplane engines and train rumble. A nearby voice can remain audible. A proper fit helps noise cancellation."}
    if facts_file:   # hand-supplied FACTS: first line = source URL, rest = text (use when Wikipedia is unreachable / for primary sources)
        url, _, body = facts_file.read_text().partition("\n")
        return {"title": topic, "url": url.strip(), "text": body.strip()}
    try:
        return wiki_facts(wiki or topic)
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
        if deliver:
            telegram(f"Research failed for '{topic}': {e!r}. Send /facts <url> then the text, or retry later.", chat=chat)
        raise SystemExit(f"research failed ({e!r}); pass --facts <file> (line 1 = source URL, then the text)")


def run(topic: str, wiki: str | None, out: Path, deliver: bool = True, facts_file: Path | None = None, chat: str | None = None, fmt: str | None = None) -> int:
    facts = facts_for(topic, wiki, facts_file, deliver, chat)
    from . import research
    if not (wiki == HEADPHONES and topic == PITCHES[HEADPHONES] and not facts_file):
        facts = research.enrich(facts, topic, facts.get("title") or wiki)        # + trusted web sources when a TAVILY_API_KEY is set
    (out / "_last.facts.json").parent.mkdir(parents=True, exist_ok=True)
    wiki_title = facts.get("title") or wiki or topic
    fmt = fmt if fmt in formats.FORMATS else formats.choose(recent_formats())
    print(f"   format: {fmt}", flush=True)
    record_topic(topic, wiki_title, "started", fmt=fmt)
    notes: list[str] = []
    best = None                                   # best technically-clean attempt, delivered as a DRAFT if none is approved
    for attempt in range(1, LIMITS["attempts"] + 1):
        print(f"== attempt {attempt}/{LIMITS['attempts']}", flush=True)
        try:
            spec, writer = write_spec(topic, facts, notes, fmt)
        except RuntimeError as e:                       # the writer could not produce a valid script: retry the attempt, do not lose the run
            print("   writer failed:", str(e)[:300], flush=True)
            notes = [str(e)[:400]]
            continue
        sim = too_similar(spec)
        if sim >= LIMITS["similarity_reject"]:
            notes = [f"too similar to a recent video ({sim:.2f}); choose a clearly different angle and title"]
            continue
        spec["id"] = f"{spec['id']}-a{attempt}"
        spec["_facts"] = facts          # kept with the spec so later edit requests are validated against the same sources
        spec["_writer"] = writer
        from . import stills
        stills.TEXTURED.clear()
        stills.TOPIC, stills._TOPIC_USES["n"] = wiki_title, 0
        ok, notes, run_dir, j = finish(spec, writer, out, deliver, chat)
        if not ok:
            print("   attempt notes:", "; ".join(notes)[:600], flush=True)
        if not ok and j and j["scores"].get("accuracy", 0) >= 9 and j["scores"].get("policy", 0) >= 10:
            avg = sum(j["scores"].values()) / len(j["scores"])
            if best is None or avg > best[0]:
                best = (avg, spec, run_dir, j)
        if not ok and len(stills.TEXTURED) >= 5 and best is None:      # pictures could not be sourced and nothing earlier is worth delivering
            msg = (f"⏸ Not today: '{topic}'. The free image quota is used up ({len(stills.TEXTURED)} beats had no picture), so no Short was made. "
                   "Tomorrow's scheduled run will try again - nothing to do.")
            print(msg, flush=True)
            record_topic(topic, wiki_title, "parked")
            if deliver and chat:                       # only someone who asked (/new) is told; the daily run stays silent
                telegram(msg, chat=chat)
            return 4
        if ok:
            record_topic(topic, wiki_title, "delivered", round(sum(j["scores"].values()) / len(j["scores"]), 1))
            print("APPROVED", run_dir / "telegram.mp4")
            (out / "_last.json").write_text(json.dumps({"id": spec["id"], "spec": str(out / f"{spec['id']}.spec.json")}))
            return 0
    if best:                                      # factual + policy-safe but visually short of the bar -> hand to the owner as a clearly-labelled draft
        _, spec, run_dir, j = best
        record_topic(topic, wiki_title, "draft", round(best[0], 1))
        (out / "_last.json").write_text(json.dumps({"id": spec["id"], "spec": str(out / f"{spec['id']}.spec.json"), "draft": True}))
        if deliver and LIMITS["deliver_drafts"]:
            send_draft(spec, run_dir, j, chat)
        else:                                      # kept for the owner's inspection (workflow artifact), never sent to Telegram
            encode_for_telegram(run_dir / "final.mp4", run_dir / "telegram.mp4")
        print("DRAFT held back (below the quality bar, not sent to Telegram):", run_dir / "telegram.mp4")
        return 3
    record_topic(topic, wiki_title, "parked")
    if deliver and chat:
        why = "; ".join(notes)[:300] if notes else "no details"
        if "no free LLM provider" in why or "429" in why:
            why = "the free AI quota (Groq/Gemini) is used up for now"
        telegram(f"⏸ Not today: '{topic}' did not pass review after {LIMITS['attempts']} tries ({why}). No Short was made; tomorrow's run picks a fresh topic.", chat=chat)
    print("REJECTED after", LIMITS["attempts"], "attempts:", notes)
    return 2


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--delivered-today" in a:                  # exit 0 = yes (the workflow then skips this schedule slot)
        raise SystemExit(0 if delivered_today() else 1)
    arg = lambda k: a[a.index(k) + 1] if k in a else None
    topic = arg("--topic")
    fmt_arg = arg("--format")
    if "--trend" in a or "--auto" in a:
        topic, wiki_pick, fmt_arg = pick_topic(fmt=fmt_arg)
        a += ["--wiki", wiki_pick]
    if "--pick-only" in a:                       # evaluate the picker without making a Short
        print(json.dumps({"topic": topic, "wiki": arg("--wiki"), "format": fmt_arg, "already_used": sorted(used_topics())[:40]}, ensure_ascii=False))
        raise SystemExit(0)
    if not topic:
        raise SystemExit(__doc__)
    raise SystemExit(run(topic, arg("--wiki"), Path(arg("--out") or "runs"), "--no-deliver" not in a, Path(arg("--facts")) if arg("--facts") else None, None, fmt_arg))
