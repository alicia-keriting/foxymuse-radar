"""foxymuse Radar (Trend-to-Clip Radar): dynamic game radar agent for Agentverse / ASI:One.

Not a fixed title list. Scan ALL games, any single game (known or obscure,
full title or slang), or scan by facet instead of title: genre ("mobile fps
games", "horror games"), platform ("ps5 racing", "steam games", "switch
games"), mode ("valorant ranked", "fortnite creative", "ranked gameplay"),
and stream ("game streams", "vtuber stream highlights"). It scans real
YouTube data for the fastest-rising videos right now (views/hour, last 24h)
plus hook/caption drafts, understands follow-ups ("the second one",
"another hook", "top 10"), compares games or facets ("gta 6 vs fortnite"),
and suggests what to clip ("suggest an fps game", "what should I clip").
Games only: non-game topics are declined without scanning.

Self-contained: stdlib only for data (no yt-dlp, no local modules, no disk).
Parses YouTube search ytInitialData directly. In-memory cache per game
(TTL 10m, refresh forces fresh) and per-sender session memory, so repeat/follow-up replies are
instant; a cold game is two parallel search fetches (~2-5s).
Telemetry is printed as JSON lines (hosted logs).

Hosted on Agentverse: this whole file is the hosted agent.
Local test:  python3 agent_hosted.py "gta 6" "the second one" "another hook"
             (each argument is one turn of the same session)
"""
import asyncio
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from datetime import datetime, timezone
from uuid import uuid4

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
UPLOAD_DATE_SORT = "&sp=CAI%253D"  # YouTube search sort: upload date
CACHE_TTL = 10 * 60  # fresh window; 'refresh' forces a new scan
SESSION_TTL = 6 * 3600
WINDOW_HOURS = 24  # 24h trend window, ranked by views/hour
VARIANT_BUDGET = 10
ALL_GAMES_BUDGET = 12
TURN_BUDGET = 16  # one deadline per chat turn, all branches share it
EMPTY_CACHE_TTL = 60  # failed/quiet scans retry soon, not after 10m
_turn_deadline = [None]  # monotonic deadline for the current turn


def _deadline(budget):
    d = time.monotonic() + budget
    if _turn_deadline[0] is not None:
        d = min(d, _turn_deadline[0])
    return d


def _time_left():
    if _turn_deadline[0] is None:
        return TURN_BUDGET
    return _turn_deadline[0] - time.monotonic()
_cache = {}     # (slug, window) -> (fetched_at, rows)
_sessions = {}  # sender -> {query, rows, shown, lang, updated, history}


def log_event(kind, **kw):
    print(json.dumps({"ts": round(time.time(), 3), "kind": kind, **kw}), flush=True)


def age_label(hours):
    if hours < 48:
        return f"{hours:g}h ago"
    return f"{round(hours / 24):g}d ago"


def display(q):
    out = q.title()
    for a, b in [("Gta", "GTA"), ("Ea ", "EA "), ("Fc ", "FC "), ("Nba", "NBA"),
                 ("Pubg", "PUBG"), ("Cs2", "CS2"), ("Rdr2", "RDR2"),
                 ("Fps", "FPS"), ("Ps5", "PS5"), ("Ps4", "PS4"), ("Pc ", "PC "),
                 ("Vr", "VR"), ("Rpg", "RPG"), ("Jrpg", "JRPG"),
                 ("Mmorpg", "MMORPG"), ("Moba", "MOBA"), ("Mmo", "MMO")]:
        out = out.replace(a, b)
    return out


def slug(q):
    return re.sub(r"[^a-z0-9]+", "-", q.lower()).strip("-") or "game"


# --------------------------------------------------------------------------
# Data core: YouTube search -> ranked rows
# --------------------------------------------------------------------------
def _text(node):
    if not isinstance(node, dict):
        return ""
    if node.get("simpleText"):
        return node["simpleText"]
    return "".join(r.get("text", "") for r in node.get("runs", [])
                   if isinstance(r, dict))


def parse_views(text):
    if not text:
        return None
    t = text.lower().replace(",", "").strip()
    if "no views" in t:
        return 0
    m = re.search(r"([\d.]+)\s*([kmb])?", t)
    if not m:
        return None
    mult = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}.get(m.group(2), 1)
    return int(float(m.group(1)) * mult)


def parse_age_hours(text):
    if not text:
        return None
    t = text.lower().replace("streamed", "").replace("premiered", "").strip()
    units = [(r"(\d+)\s*(?:months?|mo)\b", 720.0),
             (r"(\d+)\s*(?:weeks?|w)\b", 168.0),
             (r"(\d+)\s*(?:days?|d)\b", 24.0),
             (r"(\d+)\s*(?:hours?|h)\b", 1.0),
             (r"(\d+)\s*(?:minutes?|m|min)\b", 1 / 60),
             (r"(\d+)\s*(?:seconds?|s|sec)\b", 1 / 3600)]
    for pat, mult in units:
        m = re.search(pat, t)
        if m:
            return int(m.group(1)) * mult
    return None


def parse_length_min(text):
    if not text:
        return None
    parts = text.strip().split(":")
    try:
        secs = 0
        for p in parts:
            secs = secs * 60 + int(p)
    except ValueError:
        return None
    return secs / 60


def parse_search_html(html, window=WINDOW_HOURS):
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except Exception:
        return []
    renderers = []

    def walk(o):
        if isinstance(o, dict):
            vr = o.get("videoRenderer")
            if isinstance(vr, dict):
                renderers.append(vr)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    rows = []
    for vr in renderers:
        vid = vr.get("videoId")
        views_text = (_text(vr.get("viewCountText"))
                      or _text(vr.get("shortViewCountText")))
        views = parse_views(views_text)
        age_text = _text(vr.get("publishedTimeText"))
        age = parse_age_hours(age_text)
        dur = parse_length_min(_text(vr.get("lengthText")))
        # Live now: LIVE badge and/or a watching count, no length and no
        # published time. Live streams are part of the radar (all games and
        # stream facets), ranked by current watchers and labelled LIVE.
        badge_blob = json.dumps(vr.get("badges") or [])
        is_live = ("BADGE_STYLE_TYPE_LIVE_NOW" in badge_blob
                   or "watching" in views_text.lower())
        if not vid or views is None:
            continue
        if is_live:
            rows.append({
                "views_per_hour": views,  # current watchers = live heat
                "views": views,
                "watching": views,
                "is_live": True,
                "age_hours": 0,
                "duration_min": 0,
                "channel": _text(vr.get("ownerText")),
                "title": _text(vr.get("title")),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "video_id": vid,
            })
            continue
        if age is None:
            continue
        if dur is None or dur <= 1.0:  # Shorts-length only
            continue
        age = max(0.25, age)
        if age > window:
            continue
        rows.append({
            "views_per_hour": round(views / age),
            "views": views,
            "watching": None,
            "is_live": False,
            "age_hours": round(age, 1),
            "age_approx": age >= 24 and bool(re.search(r"\d+\s*(?:days?|d|weeks?|w)\b", age_text, re.I)),
            "duration_min": round(dur),
            "channel": _text(vr.get("ownerText")),
            "title": _text(vr.get("title")),
            "url": f"https://www.youtube.com/watch?v={vid}",
            "video_id": vid,
        })
    return rows


def _fetch_variant(args):
    query, window = args
    q = urllib.parse.quote_plus(query)
    url = f"https://www.youtube.com/results?search_query={q}{UPLOAD_DATE_SORT}"
    try:
        req = urllib.request.Request(url, headers=UA)
        html = urllib.request.urlopen(req, timeout=15).read(4_000_001).decode("utf-8", "replace")
        return parse_search_html(html, window)
    except Exception as e:
        log_event("fetch_error", query=query, error=str(e)[:200])
        return []


def _fetch_batches(queries, fetch, deadline, query, window):
    batches = {}
    pool = ThreadPoolExecutor(max_workers=len(queries))
    try:
        futures = {pool.submit(fetch, q): q for q in queries}
        for future in as_completed(futures, timeout=max(0, deadline - time.monotonic())):
            q = futures[future]
            try:
                batches[q] = future.result()
            except Exception as e:
                log_event("fetch_error", query=q, error=str(e)[:200])
    except FuturesTimeoutError:
        pass
    finally:
        # A context manager would wait for running requests after the deadline.
        pool.shutdown(wait=False, cancel_futures=True)
    if len(batches) < len(queries):
        log_event("scan_partial", query=query, window=window,
                  completed=len(batches), total=len(queries))
    # Keep the original priority for duplicate videos and tied rates.
    return [batches[q] for q in queries if q in batches]


def _rank_rows(batches):
    merged = {}
    for batch in batches:
        for row in batch:
            merged.setdefault(row["video_id"], row)
    return sorted(merged.values(), key=lambda r: -r["views_per_hour"])


def fetch_radar(query, window=WINDOW_HOURS, light=False):
    """Search variants in parallel, deduped, ranked by views/hour.

    Works for any game title: the bare title catches news/trailers, the
    gameplay variant catches clip-worthy moments. A light scan adds gameplay
    only when the title search finds fewer than five videos.
    """
    if light or re.search(r"\b(gameplay|highlights?|walkthrough|trailer|stream|"
                          r"guide|tutorial|update|leak|secrets?|montage|fails?|"
                          r"clutch|mods?|boss)\b", query, re.I):
        variants = [query]
    else:
        variants = [query, f"{query} gameplay"]
    deadline = _deadline(VARIANT_BUDGET)

    def scan(terms):
        return _fetch_batches(terms, lambda q: _fetch_variant((q, window)),
                              deadline, query, window)

    rows = _rank_rows(scan(variants))
    if light and len(rows) < 5 and time.monotonic() < deadline:
        rows = _rank_rows([rows] + scan([f"{query} gameplay"]))
    if not re.search(r"\b(sports?|football|nba|nfl|fifa|efootball|mlb|nhl|"
                     r"rocket league)\b", query, re.I):
        rows = [r for r in rows
                if r["channel"].strip().upper() not in {"NFL", "NBA", "MLB", "NHL"}
                and not re.search(r"\b(NFL|NBA|MLB|NHL)\b|FULL GAME HIGHLIGHTS",
                                  r["title"], re.I)]
    return rows


def get_radar(query, window=WINDOW_HOURS, force=False, light=False):
    key = (slug(query), window)
    hit = _cache.get(key)
    ttl = CACHE_TTL if (hit and hit[1]) else EMPTY_CACHE_TTL
    if hit and not force and time.time() - hit[0] < ttl:
        return hit[1], True
    rows = fetch_radar(query, window, light=light)
    if rows or not hit:
        _cache[key] = (time.time(), rows)
    log_event("radar_fetch", query=query, window=window, rows=len(rows))
    return rows, False


def stats(rows):
    if not rows:
        return {"top": 0, "top3_avg": 0, "count": 0}
    top3 = rows[:3]
    return {"top": rows[0]["views_per_hour"],
            "top3_avg": round(sum(r["views_per_hour"] for r in top3) / len(top3)),
            "count": len(rows)}


# --------------------------------------------------------------------------
# Language + query understanding (any game, slang shortcuts only)
# --------------------------------------------------------------------------
ALIASES = {
    "cod": "call of duty", "warzone": "call of duty warzone",
    "gta": "gta 6", "gta6": "gta 6", "gta vi": "gta 6",
    "fn": "fortnite", "mc": "minecraft", "valo": "valorant",
    "apex": "apex legends", "lol": "league of legends",
    "cs2": "counter strike 2", "csgo": "counter strike 2",
    "pubg": "pubg battlegrounds", "ml": "mobile legends",
    "ff": "free fire", "rdr2": "red dead redemption 2",
    "elden": "elden ring", "fifa": "ea fc 26", "fc26": "ea fc 26",
    "nba": "nba 2k26", "genshin": "genshin impact",
    "hsr": "honkai star rail", "zzz": "zenless zone zero",
    "wuwa": "wuthering waves", "ark": "ark survival ascended",
    "rust": "rust game", "tarkov": "escape from tarkov",
    "eft": "escape from tarkov", "dbd": "dead by daylight",
    "rl": "rocket league", "ow2": "overwatch 2", "ow": "overwatch 2",
    "dota": "dota 2", "hok": "honor of kings", "aov": "arena of valor",
    "codm": "call of duty mobile", "wz": "call of duty warzone",
    "bo6": "call of duty black ops 6", "mw3": "call of duty modern warfare 3",
    "ac": "assetto corsa", "gt7": "gran turismo 7", "fh5": "forza horizon 5",
    "sims": "the sims 4", "stardew": "stardew valley",
    "helldivers": "helldivers 2", "bg3": "baldurs gate 3",
    "witcher": "the witcher 3", "cyberpunk": "cyberpunk 2077",
    "hogwarts": "hogwarts legacy", "zelda": "zelda tears of the kingdom",
    "tekken": "tekken 8", "sf6": "street fighter 6", "mk1": "mortal kombat 1",
}
GREETINGS = {"halo", "hallo", "hello", "hi", "hey", "hai", "hei", "yo", "p",
             "ping", "assalamualaikum", "selamat pagi", "selamat siang",
             "selamat malam", "help", "bantuan", "menu", "mulai", "start",
             "test", "tes", "ok", "oke", "thanks", "makasih", "terima kasih"}
ID_WORDS = re.compile(r"\b(yang|lagi|dong|mana|lebih|rame|saran|bingung|"
                      r"mau|clip|klip|hari ini|terbaru|kedua|ketiga|lain|"
                      r"banding|atau|buat|untuk|cari|tolong|game apa)\b", re.I)

# Genre -> candidate games to scan live for suggestions. The ranking is
# data-driven; this list only decides what gets scanned.
GENRES = {
    "fps": ["valorant", "call of duty", "counter strike 2", "apex legends"],
    "shooter": ["valorant", "call of duty", "counter strike 2", "apex legends"],
    "battle royale": ["fortnite", "pubg battlegrounds", "apex legends", "free fire"],
    "br": ["fortnite", "pubg battlegrounds", "apex legends", "free fire"],
    "moba": ["mobile legends", "league of legends", "dota 2", "honor of kings"],
    "horror": ["dead by daylight", "phasmophobia", "resident evil", "poppy playtime"],
    "racing": ["forza horizon 5", "assetto corsa", "gran turismo 7", "need for speed"],
    "balap": ["forza horizon 5", "assetto corsa", "gran turismo 7", "need for speed"],
    "bola": ["ea fc 26", "efootball", "rocket league", "nba 2k26"],
    "sports": ["ea fc 26", "efootball", "rocket league", "nba 2k26"],
    "mobile": ["mobile legends", "free fire", "pubg mobile", "genshin impact"],
    "hp": ["mobile legends", "free fire", "pubg mobile", "genshin impact"],
    "rpg": ["elden ring", "baldurs gate 3", "genshin impact", "black myth wukong"],
    "survival": ["minecraft", "rust game", "ark survival ascended", "palworld"],
    "fighting": ["tekken 8", "street fighter 6", "mortal kombat 1", "dragon ball sparking zero"],
    "anime": ["genshin impact", "honkai star rail", "zenless zone zero", "wuthering waves"],
    "gacha": ["genshin impact", "honkai star rail", "zenless zone zero", "wuthering waves"],
    "indie": ["stardew valley", "hollow knight silksong", "balatro", "lethal company"],
    "sandbox": ["minecraft", "roblox", "terraria", "the sims 4"],
    "jrpg": ["persona 5", "final fantasy 14", "metaphor refantazio", "like a dragon"],
    "soulslike": ["elden ring", "lies of p", "sekiro", "black myth wukong"],
    "roguelike": ["hades 2", "balatro", "dead cells", "vampire survivors"],
    "mmorpg": ["world of warcraft", "final fantasy 14", "lost ark", "throne and liberty"],
    "mmo": ["world of warcraft", "final fantasy 14", "lost ark", "throne and liberty"],
    "puzzle": ["balatro", "candy crush", "geometry dash", "portal"],
    "strategy": ["age of empires 4", "civilization 7", "starcraft 2", "total war warhammer 3"],
    "simulation": ["the sims 4", "cities skylines 2", "farming simulator 25", "euro truck simulator 2"],
    "platformer": ["celeste", "hollow knight silksong", "astro bot", "super mario odyssey"],
    "party": ["among us", "fall guys", "stumble guys", "gang beasts"],
    "card": ["hearthstone", "clash royale", "balatro", "yu gi oh master duel"],
    "rhythm": ["osu", "geometry dash", "friday night funkin", "audition ayodance"],
    "open world": ["gta 6", "elden ring", "cyberpunk 2077", "red dead redemption 2"],
    "action": ["gta 6", "black myth wukong", "stellar blade", "god of war ragnarok"],
    "adventure": ["zelda tears of the kingdom", "hogwarts legacy", "ghost of tsushima", "spider man 2"],
    "tower defense": ["clash royale", "bloons td 6", "plants vs zombies", "arknights"],
    "idle": ["cookie clicker", "afk journey", "idle heroes", "tap titans 2"],
    "tycoon": ["roblox tycoon", "planet coaster 2", "cities skylines 2", "game dev tycoon"],
}
DEFAULT_SUGGEST = ["gta 6", "fortnite", "minecraft", "mobile legends"]
# All-games 24h trend: scan the biggest games in parallel, merge, and
# rank purely by views/hour. Cache (10m) makes repeats instant.
ALL_GAMES_POOL = ["gta 6", "fortnite", "minecraft", "valorant",
                  "call of duty", "mobile legends", "roblox", "genshin impact"]


def detect_lang(raw, session):
    # Replies are always English, whatever language the user writes in.
    return "en"


def clean_query(raw):
    """Strip mentions + intent phrasing, keep the game title intact."""
    q = (raw or "").strip()
    q = re.sub(r"@agent1[a-z0-9]+", " ", q, flags=re.I)
    q = re.sub(r"\bagent1[a-z0-9]{20,}\b", " ", q, flags=re.I)
    q = re.sub(r"@[\w.-]+", " ", q).strip()
    q = re.sub(r"^((tolong|bisa|minta)\s+)?(cariin|carikan|cari|cek|lihat|"
               r"tampilkan|show me|find|scan)\s+", "", q, flags=re.I)
    q = re.sub(r"^(apa\s+)?(yang\s+)?(lagi\s+)?(trending|viral|rame|naik|hot|"
               r"rising|trending now)\s+(di|in|on|buat|untuk)?\s*", "", q, flags=re.I)
    q = re.sub(r"^(what'?s|what is)\s+(trending|hot|rising)(\s+(in|on)\b)?\s*",
               "", q, flags=re.I)
    q = re.sub(r"\b(top|best)\s*\d+\s*(clip|clips|klip|video|moments?)?\s*"
               r"(di|in|dari|from)?\s*", "", q, flags=re.I)
    q = re.sub(r"\s+(dong|ya|nih|please|hari ini|today|terbaru|latest|"
               r"minggu ini|this week)\s*[?.!]*$", "", q, flags=re.I)
    q = re.sub(r"[?.!]+$", "", q)
    q = re.sub(r"\s+", " ", q).strip(" ,:-")
    return q[:60]


def resolve_game(raw):
    q = clean_query(raw)
    q = re.sub(r"\s+(game|gameplay)$", "", q, flags=re.I).strip()
    return ALIASES.get(q.lower(), q)


def parse_window(raw):
    if re.search(r"\b(hari ini|today|24\s*jam|24h)\b", raw, re.I):
        return 24
    if re.search(r"\b(48\s*jam|48h|2\s*hari|2 days)\b", raw, re.I):
        return 48
    if re.search(r"\b(minggu ini|this week|7\s*hari|seminggu)\b", raw, re.I):
        return 168
    return WINDOW_HOURS


def parse_top(raw, default=5):
    m = re.search(r"\btop\s*(\d{1,2})\b", raw, re.I)
    if m:
        return max(1, min(10, int(m.group(1))))
    return default



# --------------------------------------------------------------------------
# Dynamic facets: scan by genre / platform / mode / stream, not title only.
# A query may be a title, a facet ("mobile fps games"), title + facet
# ("valorant ranked", "gta 6 ps5"), or all games ("trending games").
# --------------------------------------------------------------------------
PLATFORM_TERMS = {
    "playstation 5": "ps5", "ps5": "ps5", "playstation 4": "ps4", "ps4": "ps4",
    "playstation": "playstation", "xbox series x": "xbox", "xbox": "xbox",
    "nintendo switch 2": "nintendo switch", "nintendo switch": "nintendo switch",
    "switch 2": "nintendo switch", "switch": "nintendo switch",
    "nintendo": "nintendo", "steam deck": "steam deck", "steam": "steam",
    "pc": "pc", "mobile": "mobile", "android": "mobile", "ios": "mobile",
    "iphone": "mobile", "meta quest": "vr", "vr": "vr", "console": "console",
}
GENRE_TERMS = {
    "battle royale": "battle royale", "open world": "open world",
    "tower defense": "tower defense", "fps": "fps", "tps": "third person shooter",
    "shooter": "shooter", "moba": "moba", "horror": "horror",
    "racing": "racing", "balap": "racing", "sports": "sports",
    "football": "football", "bola": "football", "rpg": "rpg", "jrpg": "jrpg",
    "mmorpg": "mmorpg", "mmo": "mmo", "survival": "survival",
    "fighting": "fighting", "anime": "anime", "gacha": "gacha",
    "indie": "indie", "sandbox": "sandbox", "soulslike": "soulslike",
    "roguelike": "roguelike", "puzzle": "puzzle", "strategy": "strategy",
    "simulation": "simulation", "simulator": "simulator",
    "platformer": "platformer", "party": "party", "card": "card",
    "rhythm": "rhythm", "action": "action", "adventure": "adventure",
    "idle": "idle", "tycoon": "tycoon", "br": "battle royale",
}
MODE_TERMS = {
    "search and destroy": "search and destroy", "team deathmatch": "team deathmatch",
    "deathmatch": "deathmatch", "ranked": "ranked", "competitive": "competitive",
    "casual": "casual", "solo": "solo", "duo": "duo", "trio": "trio",
    "squad": "squad", "multiplayer": "multiplayer", "co-op": "coop",
    "coop": "coop", "single player": "single player", "pvp": "pvp",
    "pve": "pve", "hardcore": "hardcore", "creative": "creative",
    "tournament": "tournament", "esports": "esports", "pro match": "pro match",
    "scrim": "scrim", "custom room": "custom room", "1v1": "1v1",
    "speedrun": "speedrun", "online": "online", "story mode": "story mode",
    "campaign": "campaign", "zombies": "zombies", "battle royale": "battle royale",
}
STREAM_TERMS = {
    "live stream": "live stream", "live streaming": "live stream",
    "stream highlights": "live stream", "stream clips": "live stream",
    "streamer": "streamer", "streaming": "live stream",
    "stream": "live stream", "streams": "live stream",
    "vtuber": "vtuber", "twitch": "twitch", "vod": "stream vod",
}
CONTENT_TERMS = {
    "funny moments": "funny moments", "easter eggs": "easter eggs",
    "boss fight": "boss fight", "gameplay": "gameplay",
    "highlights": "highlights", "highlight": "highlights",
    "walkthrough": "walkthrough", "guide": "guide", "tutorial": "tutorial",
    "trailer": "trailer", "update": "update", "leak": "leak",
    "secrets": "secrets", "secret": "secrets", "fails": "fails",
    "fail": "fails", "montage": "montage", "clutch": "clutch",
    "mods": "mods", "mod": "mods", "tips": "tips",
}
FACET_GROUPS = [("platform", PLATFORM_TERMS), ("genre", GENRE_TERMS),
                ("mode", MODE_TERMS), ("stream", STREAM_TERMS),
                ("content", CONTENT_TERMS)]
ALL_GAMES_RE = re.compile(
    r"\b(all|any|every|semua)\s+(games?|gaming)\b|\b(trending|hot|viral|popular|"
    r"best|top|new)\s+(games?|gaming)\b|\bgames?\s+(trending|viral|hot)\b|"
    r"\bgaming\s+(trending|viral|hot|highlights?)\b|^games?$|^gaming$|"
    r"^trending$|\bgames?\s+apa\s+yang\s+(trending|viral|rame|hot)\b|"
    r"^what'?s\s+(trending|hot|rising)\b|^what is\s+(trending|hot|rising)\b|"
    r"\b(what|which)\s+games?\s+(are\s+)?(trending|hot|viral|popular|rising)\b|"
    r"\bgames?\s+are\s+(trending|hot|viral|popular|rising)\b|"
    r"\bacross\s+all\s+(titles|games)\b", re.I)
GENERIC_WORDS = {"all", "any", "every", "game", "games", "gaming", "trending",
                 "viral", "hot", "rising", "popular", "best", "top", "new",
                 "latest", "today", "now", "clip", "clips", "video", "videos",
                 "what", "should", "i", "suggest", "recommend", "scan",
                 "show", "find", "me", "a", "an", "the", "for", "to"}


def parse_facets(raw):
    """Split a query into (title, facets dict). Facet words are removed
    from the title; whatever remains is the game title (may be empty)."""
    low = clean_query(raw).lower()
    if low in KNOWN or low in ALIASES:
        return ALIASES.get(low, low), {}
    protected = ""
    for title in sorted(KNOWN_GAMES | set(ALIASES.values()), key=len, reverse=True):
        if len(title) >= 5 and re.search(rf"(?<![a-z0-9]){re.escape(title)}(?![a-z0-9])", low):
            protected = ALIASES.get(title, title)
            low = re.sub(rf"(?<![a-z0-9]){re.escape(title)}(?![a-z0-9])", " ", low)
            break
    text = " " + low + " "
    text = re.sub(r"\b(suggest|recommend|what should i clip|what to clip|"
                  r"scan|show me|find|trending|viral|rising|hot|popular|"
                  r"best|top\s*\d*|new|latest|today|now|please|dong)\b",
                  " ", text)
    facets = {}
    for group, terms in FACET_GROUPS:
        for term in sorted(terms, key=len, reverse=True):
            if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text):
                facets.setdefault(group, [])
                if terms[term] not in facets[group]:
                    facets[group].append(terms[term])
                text = re.sub(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])",
                              " ", text)
    if len(facets.get("stream", [])) > 1 and "live stream" in facets["stream"]:
        facets["stream"].remove("live stream")
    title = re.sub(r"\s+", " ", text).strip(" ,:-")
    title = re.sub(r"\b(games?|gaming)\b", " ", title)
    title = re.sub(r"\s+", " ", title).strip()
    if title and all(w in GENERIC_WORDS for w in title.split()):
        title = ""
    if protected:
        title = protected
    elif title:
        title = ALIASES.get(title, title)
    return title, facets


def build_query(raw):
    """Return (search_query, label) for any game/facet/all-games query."""
    if ALL_GAMES_RE.search(clean_query(raw)):
        title, facets = parse_facets(raw)
        if not facets:
            return "gaming gameplay highlights", "All Games"
    title, facets = parse_facets(raw)
    terms = []
    for group in ("platform", "genre", "mode", "stream", "content"):
        terms += facets.get(group, [])
    if title:
        extra = [t for t in terms
                 if not all(w in title.split() for w in t.split())]
        search = " ".join([title] + extra).strip()
        return search, display(search)
    if terms:
        search = " ".join(terms)
        if not re.search(r"\b(gameplay|highlights|stream|trailer|guide)\b", search):
            search += " gameplay"
        if facets.get("stream") and not (facets.get("genre") or facets.get("platform")):
            search = search + " gaming" if "vtuber" not in search else search + " live stream"
        label = display(search.replace(" gameplay", " games")
                        .replace(" gaming", "").replace(" highlights", ""))
        return search, label
    # plain title, known or obscure: scan it as-is
    q = resolve_game(raw)
    return q, display(q)


def has_facets(raw):
    title, facets = parse_facets(raw)
    return bool(facets) or bool(ALL_GAMES_RE.search(clean_query(raw)))


# --------------------------------------------------------------------------
# Hook / caption variations
# --------------------------------------------------------------------------
def _core_title(row):
    title = re.sub(r"\s+", " ", row["title"]).strip()
    return re.split(r"[|\u2014\u2013-]", title)[0].strip()[:60]


def hook_variations(row, query):
    core = _core_title(row)
    game = query.upper()
    hooks = []
    if len(core.split()) >= 4:
        hooks.append(core.upper())
    hooks.append(f"NOBODY EXPECTED THIS IN {game}...")
    hooks.append(f"EVERYONE IS WATCHING THIS {game} MOMENT RIGHT NOW")
    if len(core.split()) < 4 and len(core) > 8:
        hooks.append(core.upper())
    return hooks[:3]


def caption_variations(row, query):
    core = _core_title(row)
    tag = "#" + slug(query).replace("-", "")
    rate = f"{row['views_per_hour']:,}"
    if row.get("is_live"):
        return [
            f"{core}: live now with {rate} watching. "
            f"Credit: {row['channel']} Source: {row['url']} {tag} #gaming #clips",
            f"This {query} stream is live right now ({rate} watching). "
            f"Credit: {row['channel']} {row['url']} {tag} #gaming",
            f"Wait for it... {core}. Credit: {row['channel']} "
            f"Source: {row['url']} {tag} #clips #gaming",
        ]
    return [
        f"{core}: rising at {rate} views/hour. "
        f"Credit: {row['channel']} Source: {row['url']} {tag} #gaming #clips",
        f"This {query} moment is taking off right now ({rate}/hour). "
        f"Credit: {row['channel']} {row['url']} {tag} #gaming",
        f"Wait for it... {core}. Credit: {row['channel']} "
        f"Source: {row['url']} {tag} #clips #gaming",
    ]


def hook_caption(row, query):
    return hook_variations(row, query)[0], caption_variations(row, query)[0]


# --------------------------------------------------------------------------
# Session memory (multi-turn)
# --------------------------------------------------------------------------
def get_session(session_id):
    now = time.time()
    for k in [k for k, v in _sessions.items() if now - v["updated"] > SESSION_TTL]:
        del _sessions[k]
    s = _sessions.get(session_id)
    if s is None:
        s = {"query": None, "rows": [], "shown": 5, "lang": "en",
             "updated": now, "history": []}
        _sessions[session_id] = s
    s["updated"] = now
    return s


def remember(session, query, rows, shown, label=None, window=WINDOW_HOURS):
    session.update(query=query, rows=rows, shown=shown, label=label or query,
                   window=window, fetched_at=time.time())
    if query and (not session["history"] or session["history"][-1] != query):
        session["history"].append(query)
        session["history"] = session["history"][-8:]


# --------------------------------------------------------------------------
# Replies
# --------------------------------------------------------------------------
def greeting_reply(lang="en"):
    return ("Hey! \U0001F44B I'm foxymuse Radar, a dynamic game radar.\n\n"
            "Scan **all games**, any title, or scan by genre, platform, "
            "mode, or stream. I rank what's rising fastest right now "
            "(views/hour, last 24h) with hook and caption drafts.\n\n"
            "Try: `all games` \u00b7 `gta 6` \u00b7 `mobile fps games` \u00b7 "
            "`ps5 racing games` \u00b7 `game streams` \u00b7 `valorant ranked`\n"
            "Compare: `gta 6 vs fortnite` \u00b7 Suggest: `suggest an fps game`\n"
            "Then follow up: `the second one` \u00b7 `another hook` \u00b7 `top 10`")


def format_rows(query, rows, top, lang="en", window=WINDOW_HOURS, label=None):
    win = {24: "24h", 48: "48h", 168: "7 days", 720: "30 days"}.get(window, f"{window}h")
    lines = [f"\U0001F4E1 **{label or display(query)}: fastest rising** (views/hour, live by watchers, last {win})", ""]
    for i, r in enumerate(rows[:top], 1):
        # ASI:One renders markdown: a single newline becomes a space, so
        # each ranked item is its own paragraph (blank line between items)
        # and the link is short markdown instead of a bare wrapping URL.
        # One paragraph per item: ASI:One collapses single newlines, so a
        # title line + meta line would run together. Single flowing line
        # per rank, blank line between ranks, wraps cleanly on mobile.
        title = r['title'][:70].replace('[', '(').replace(']', ')')
        if r.get("is_live"):
            lines.append(f"**{i}. LIVE \u00b7 {r['views_per_hour']:,} watching** \u2014 {title} "
                         f"\u00b7 {r['channel']} \u00b7 live now "
                         f"\u00b7 [Watch]({r['url']})")
        else:
            prefix = "~" if r.get("age_approx") else ""
            lines.append(f"**{i}. {prefix}{r['views_per_hour']:,}/h** \u2014 {title} "
                         f"\u00b7 {r['channel']} \u00b7 {age_label(r['age_hours'])} "
                         f"\u00b7 [Watch]({r['url']})")
        lines.append("")
    hook, caption = hook_caption(rows[0], label or query)
    lines += [f"\U0001F3AC **Hook:** {hook}", "", f"\u270D\uFE0F **Caption:** {caption}", ""]
    lines.append("Next? `the second one` \u00b7 `another hook` \u00b7 `top 10` \u00b7 "
                 "`compare with <another game>`")
    return "\n".join(lines)


def scan_game(query, window=WINDOW_HOURS, force=False):
    """Scan one game, broadening the window for quieter games.

    Returns (rows, window_used) so replies can label the real window.
    """
    rows, _ = get_radar(query, window, force=force)
    if not rows and _time_left() > 2:
        rows, _ = get_radar(f"{query} gameplay highlights", window, force=force)
    for wider in (48, 168, 720):
        if rows or wider <= window or _time_left() <= 2:
            continue
        rows, _ = get_radar(query, wider, force=force)
        if rows:
            return rows, wider
    return rows, window


def answer_scan(query, session, lang, top=5, window=WINDOW_HOURS, force=False, label=None):
    t0 = time.time()
    try:
        rows, window = scan_game(query, window, force=force)
    except Exception as e:
        log_event("answer_error", query=query, error=str(e)[:200])
        rows = []
    if not rows:
        msg = (f"No fresh videos found for '{label or query}'. Try the full "
               f"title, a facet like `mobile fps games`, or say "
               f"`all games` and I'll scan everything.")
        return msg, {"ok": True, "rows": 0, "secs": round(time.time() - t0, 2)}
    remember(session, query, rows, top, label=label, window=window)
    return format_rows(query, rows, top, lang, window, label=label), {
        "ok": True, "rows": len(rows), "secs": round(time.time() - t0, 2)}


def answer_all_games(session, lang, top=5, window=WINDOW_HOURS, force=False):
    """Scan all games: pool of the biggest titles, merged, views/hour."""
    t0 = time.time()
    deadline = _deadline(ALL_GAMES_BUDGET)
    completed = [len(ALL_GAMES_POOL)]
    def scan_pool(win):
        batches = _fetch_batches(ALL_GAMES_POOL,
                              lambda q: get_radar(q, win, force=force, light=True)[0],
                              deadline, "all games", win)
        completed[0] = len(batches)
        return batches
    try:
        rows = _rank_rows(scan_pool(window))
        used = window
        if len(rows) < 5 and window < 48 and time.monotonic() < deadline:
            wider = scan_pool(48)
            if any(wider):
                rows, used = _rank_rows(wider + [rows]), 48
    except Exception as e:
        log_event("answer_error", query="all games", error=str(e)[:200])
        rows, used = [], window
    if not rows:
        return ("No fresh game videos found in the last 24h. "
                "Try `gta 6` or `mobile fps games`."), {
            "ok": True, "rows": 0, "secs": round(time.time() - t0, 2)}
    remember(session, "all games", rows, top, label="All Games", window=used)
    text = format_rows("all games", rows, top, lang, used, label="All Games")
    text += (f"\n\nResults from {completed[0]} of {len(ALL_GAMES_POOL)} "
             "selected big games, ranked by views/hour.")
    return text, {"ok": True, "rows": len(rows), "all_games": True,
                  "secs": round(time.time() - t0, 2)}


def answer_compare(a_raw, b_raw, session, lang, window=WINDOW_HOURS):
    t0 = time.time()
    for side in (a_raw, b_raw):
        if looks_non_game(side):
            return non_game_reply(side, lang), {
                "ok": True, "rejected_non_game": True,
                "secs": round(time.time() - t0, 2)}
    a, la = build_query(a_raw)
    b, lb = build_query(b_raw)
    if not a or not b or a.lower() == b.lower():
        return greeting_reply(lang), {"ok": True, "secs": 0}
    batches = _fetch_batches([a, b], lambda q: scan_game(q, window)[0],
                             _deadline(ALL_GAMES_BUDGET), "compare", window)
    rows_a = batches[0] if len(batches) > 0 else []
    rows_b = batches[1] if len(batches) > 1 else []
    sa, sb = stats(rows_a), stats(rows_b)
    if not rows_a and not rows_b:
        return answer_scan(a, session, lang, window=window)
    winner, loser = (a, b) if sa["top3_avg"] >= sb["top3_avg"] else (b, a)
    w_rows = rows_a if winner == a else rows_b
    w_stats = sa if winner == a else sb
    l_stats = sb if winner == a else sa
    ratio = (w_stats["top3_avg"] / l_stats["top3_avg"]) if l_stats["top3_avg"] else 0
    remember(session, winner, w_rows, 5, label=la if winner == a else lb)
    if True:
        wl = la if winner == a else lb
        ll = lb if winner == a else la
        win = {24: "24h", 48: "48h", 168: "7 days"}.get(window, f"{window}h")
        lines = [f"⚔️ **{la} vs {lb}** (views/hour, last {win})", "",
                 f"**{la}**: top {sa['top']:,}/h · top-3 avg "
                 f"{sa['top3_avg']:,}/h · {sa['count']} fresh videos", "",
                 f"**{lb}**: top {sb['top']:,}/h · top-3 avg "
                 f"{sb['top3_avg']:,}/h · {sb['count']} fresh videos", "",
                 f"🏆 **{wl} is hotter right now**"
                 + (f" (~{ratio:.1f}× the top-3 average of {ll})" if ratio >= 1.2 else " (close)")
                 + f". Clip {wl} first today.", ""]
    if w_rows:
        lines.append(format_rows(winner, w_rows, 3, lang, window, label=la if winner == a else lb))
    return "\n".join(lines), {"ok": True, "compare": [a, b], "winner": winner,
                               "secs": round(time.time() - t0, 2)}


def answer_suggest(genre, session, lang):
    t0 = time.time()
    games = GENRES.get(genre, DEFAULT_SUGGEST)
    batches = _fetch_batches(games, lambda q: scan_game(q)[0],
                             _deadline(ALL_GAMES_BUDGET), "suggest", WINDOW_HOURS)
    results = list(zip(games, batches))
    ranked = sorted(((q, rows, stats(rows)) for q, rows in results),
                    key=lambda x: -x[2]["top3_avg"])
    ranked = [r for r in ranked if r[1]]
    if not ranked:
        return greeting_reply(lang), {"ok": True, "secs": round(time.time() - t0, 2)}
    best_q, best_rows, _ = ranked[0]
    remember(session, best_q, best_rows, 5)
    label = genre or "games"
    if True:
        lines = [f"💡 **{display(label)} clip suggestions**: scanned {len(games)} "
                 f"games live, ranked by heat:", ""]
    for i, (q, rows, st) in enumerate(ranked, 1):
        lines.append(f"**{i}. {display(q)}**: top {st['top']:,}/h, "
                     f"top-3 average {st['top3_avg']:,}/h")
        lines[-1] += f" \u2014 {rows[0]['title'][:70].replace('[','(').replace(']',')')} \u00b7 [Watch]({rows[0]['url']})"
        lines.append("")
    lines += [format_rows(best_q, best_rows, 3, lang)]
    return "\n".join(lines), {"ok": True, "suggest": label,
                               "secs": round(time.time() - t0, 2)}


ORDINAL = {"pertama": 0, "kedua": 1, "ketiga": 2, "keempat": 3, "kelima": 4,
           "first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4,
           "1": 0, "2": 1, "3": 2, "4": 3, "5": 4}


def answer_followup(raw, session, lang):
    """Handle references to the previous scan. Returns (text, meta) or None."""
    low = raw.lower().strip(" ?.!")
    rows, query = session.get("rows") or [], session.get("query")
    label = session.get("label") or (display(query) if query else query)

    # hook / caption variations for the current top pick
    if rows and re.search(r"\b(another|lain|variasi|variation|alternatif|ganti)\b.*"
                          r"\b(hook|caption)\b|\b(hook|caption)\b.*\b(lain|another|"
                          r"variasi|variation|alternatif|ganti)\b|\b(variasi|variation)\b", low):
        sel = rows[session.get("selected", 0)] if session.get("selected", 0) < len(rows) else rows[0]
        hooks = hook_variations(sel, label)
        caps = caption_variations(sel, label)
        head = "🎬 **Hook variations:**"
        lines = [head, ""]
        for i, h in enumerate(hooks, 1):
            lines += [f"**{i}.** {h}", ""]
        lines += ["✍️ **Caption variations:**", ""]
        for i, c in enumerate(caps, 1):
            lines += [f"**{i}.** {c}", ""]
        return "\n".join(lines), {"ok": True, "followup": "variations"}

    # pick by ordinal / number
    m = re.search(r"\b(?:yang|the|nomor|no\.?|number|#)\s*"
                  r"(pertama|kedua|ketiga|keempat|kelima|first|second|third|"
                  r"fourth|fifth|\d{1,2})\b", low)
    if rows and m and not re.search(r"\b(kenapa|why)\b", low):
        idx = ORDINAL.get(m.group(1), int(m.group(1)) - 1 if m.group(1).isdigit() else 0)
        if 0 <= idx < len(rows):
            session["selected"] = idx
            r = rows[idx]
            hook, caption = hook_caption(r, label)
            head = f"🎯 **Pick #{idx + 1}: {label}**"
            heat = (f"LIVE · {r['views_per_hour']:,} watching"
                    if r.get("is_live") else f"{r['views_per_hour']:,}/h")
            meta = (f"{r['channel']} · live now" if r.get("is_live") else
                    f"{r['channel']} · {age_label(r['age_hours'])} · "
                    f"{r['duration_min']} min")
            return ("\n".join([
                head, "",
                f"**{heat}**: {r['title'][:90]}",
                meta,
                f"[Watch]({r['url']})", "",
                f"🎬 **Hook:** {hook}", "", f"✍️ **Caption:** {caption}"]),
                {"ok": True, "followup": f"pick{idx + 1}"})

    # more results / top N of the same game
    if rows and re.fullmatch(r"(lagi|more|semua|all|top\s*\d+|show more|"
                             r"show all|lihat semua)", low):
        top = parse_top(low, default=min(10, session.get("shown", 5) + 5))
        session["shown"] = top
        return format_rows(query, rows, top, lang, session.get("window", WINDOW_HOURS), label=label), {"ok": True, "followup": "more"}

    # newest first instead of fastest
    if rows and re.fullmatch(r"(yang\s+)?(terbaru|newest|paling baru|latest|"
                             r"newest first)", low):
        newest = sorted(rows, key=lambda r: r["age_hours"])
        session["rows"] = newest
        return format_rows(query, newest, session.get("shown", 5), lang, session.get("window", WINDOW_HOURS), label=label), \
            {"ok": True, "followup": "newest"}

    # refresh the same game
    if query and re.fullmatch(r"(refresh|ulang|update|cek lagi|scan lagi|"
                              r"refresh now)", low):
        if query == "all games":
            return answer_all_games(session, lang, top=session.get("shown", 5),
                                    window=session.get("window", WINDOW_HOURS),
                                    force=True)
        return answer_scan(query, session, lang, top=session.get("shown", 5),
                           window=session.get("window", WINDOW_HOURS),
                           force=True, label=label)

    # why is #1 winning / advice on the current result
    if rows and re.search(r"\b(kenapa|why|saran|rekomendasi|recommend|"
                          r"bagus|pilih yang mana|which one)\b", low):
        st = stats(rows)
        ratio = st["top"] / st["top3_avg"] if st["top3_avg"] else 0
        if True:
            heat = (f"LIVE with {rows[0]['views_per_hour']:,} watching"
                    if rows[0].get("is_live")
                    else f"{rows[0]['views_per_hour']:,}/h")
            when = "live now" if rows[0].get("is_live") else age_label(rows[0]['age_hours'])
            text = (f"💡 For **{label}**, take **#1** first: "
                    f"{heat} from {rows[0]['channel']}, "
                    f"{when}"
                    + (f", ~{ratio:.1f}× the top-3 average: that's where the "
                       f"momentum is." if ratio >= 1.3 else
                       ": the top 3 are close, so posting speed wins.")
                    + "\n\nWant a comparison? `compare with <game>`")
        return text, {"ok": True, "followup": "advice"}

    return None


def parse_compare(raw, session):
    """Return (a, b) game strings or None."""
    low = raw.lower()
    m = re.search(r"(.+?)\s+(?:vs\.?|versus)\s+(.+)", low)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"(?:bandingkan|compare)\s+(.+?)\s+(?:sama|dengan|dan|and|with)\s+(.+)", low)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"(?:bandingkan|compare)\s+(?:sama|dengan|with)\s+(.+)", low)
    if m and session.get("query"):
        return session["query"], m.group(1)
    m = re.search(r"(?:mana|which).*(?:lebih rame|lebih panas|hotter|better)\W*"
                  r"(.+?)\s+(?:atau|or)\s+(.+)", low)
    if m:
        return m.group(1), m.group(2)
    return None


def parse_suggest(raw):
    """Return genre key ('' for generic) or None."""
    low = raw.lower()
    if not re.search(r"\b(saran|suggest|rekomendasi|recommend|ide|bingung|"
                     r"mau clip apa|clip apa|game apa|what should i clip|"
                     r"what to clip)\b", low):
        return None
    for genre in GENRES:
        if re.search(rf"\b{re.escape(genre)}\b", low):
            return genre
    return ""


# --------------------------------------------------------------------------
# Games-only check: any game title or facet,
# and commands are scanned/handled. Anything else is declined WITHOUT
# scanning. Unknown/obscure titles pass only with an explicit game marker
# ("<title> game" / "<title> gameplay" / simulator / tycoon ...), so a
# non-game topic can never slip through as a "niche".
# --------------------------------------------------------------------------
GAME_MARKER = re.compile(
    r"\b(games?|gameplay|gaming|simulator|tycoon|walkthrough|speedrun|"
    r"esports?|steam|playstation|xbox|nintendo)\b", re.I)

# Whitelisted game titles (normalized lowercase). Alias keys/values and
# genre candidates are added automatically below.
KNOWN_GAMES = {
    # shooters / BR
    "fortnite","valorant","minecraft","roblox","call of duty",
    "call of duty warzone","call of duty mobile","call of duty black ops 6",
    "call of duty modern warfare 3","counter strike 2","apex legends",
    "pubg battlegrounds","pubg mobile","free fire","overwatch 2",
    "rainbow six siege","destiny 2","halo infinite","doom eternal",
    "battlefield 6","battlefield 2042","the finals","xdefiant",
    "delta force","arena breakout","blood strike","standoff 2",
    "critical ops","modern combat","farlight 84","bloodstrike",
    # open world / action
    "gta 6","gta 5","grand theft auto 6","grand theft auto v",
    "red dead redemption 2","elden ring","stellar blade",
    "black myth wukong","cyberpunk 2077","the witcher 3","hogwarts legacy",
    "zelda tears of the kingdom","zelda breath of the wild",
    "god of war ragnarok","spider man 2","ghost of tsushima",
    "assassins creed shadows","assassin's creed shadows",
    "skyrim","fallout 4","fallout 76","starfield","baldurs gate 3",
    "baldur's gate 3","helldivers 2","palworld","ark survival ascended",
    "rust game","escape from tarkov","dayz","the forest",
    "sons of the forest","subnautica","terraria","stardew valley",
    "the sims 4","cities skylines 2","planet coaster 2",
    "cooking simulator","restaurant simulator","overcooked 2",
    "goat simulator 3","powerwash simulator","farming simulator 25",
    "euro truck simulator 2","american truck simulator",
    "flight simulator","microsoft flight simulator",
    # moba / strategy / card
    "mobile legends","league of legends","dota 2","honor of kings",
    "arena of valor","wild rift","hearthstone","clash royale",
    "clash of clans","brawl stars","age of empires 4","starcraft 2",
    "warcraft","total war warhammer 3","civilization 7","civ 7",
    "teamfight tactics","tft","auto chess",
    # sports / racing
    "ea fc 26","efootball","rocket league","nba 2k26","f1 25",
    "forza horizon 5","forza motorsport","assetto corsa",
    "assetto corsa competizione","gran turismo 7","need for speed",
    "need for speed unbound","the crew motorfest","wrc","motogp 25",
    "fifa","pes","football manager 26","mlb the show 25","wwe 2k25",
    "ufc 5","tony hawk","skate","riders republic",
    # anime / gacha / rpg
    "genshin impact","honkai star rail","zenless zone zero",
    "wuthering waves","honkai impact 3rd","blue archive","nikke",
    "goddess of victory nikke","arknights","fate grand order","fgo",
    "pokemon","pokemon go","pokemon tcg pocket","yu gi oh master duel",
    "dragon ball sparking zero","naruto x boruto","one piece bounty rush",
    "solo leveling arise","tower of fantasy","punishing gray raven",
    "final fantasy 14","final fantasy xiv","ff14","world of warcraft",
    "wow","lost ark","throne and liberty","path of exile 2","poe2",
    "diablo 4","diablo iv","monster hunter wilds","monster hunter world",
    "persona 5","persona 3 reload","metaphor refantazio","like a dragon",
    "yakuza","nier automata","devil may cry 5","bayonetta",
    "dark souls 3","sekiro","bloodborne","lies of p","armored core 6",
    "remnant 2","warframe","war thunder","world of tanks",
    "world of warships","eve online","runescape","osrs","albion online",
    "black desert online","bdo","maplestory","ragnarok","ragnarok x",
    "point blank","lost saga","audition ayodance","ayodance",
    "dragon nest","closers","elsword","grand chase","seal online",
    # horror / indie / party
    "dead by daylight","phasmophobia","resident evil","resident evil 4",
    "poppy playtime","five nights at freddys","fnaf","granny",
    "hollow knight silksong","hollow knight","balatro","lethal company",
    "among us","fall guys","stumble guys","gang beasts","human fall flat",
    "it takes two","split fiction","a way out","overcooked",
    "plateup","content warning","repo","r.e.p.o","schedule 1",
    "dave the diver","cult of the lamb","hades 2","hades","dead cells",
    "vampire survivors","slay the spire","undertale","deltarune",
    "celeste","cuphead","geometry dash","osu","friday night funkin",
    # fighting / platform
    "tekken 8","street fighter 6","mortal kombat 1","guilty gear strive",
    "super smash bros ultimate","smash bros","mario kart 8 deluxe",
    "mario kart world","super mario odyssey","sonic x shadow generations",
    "astro bot","kirby","animal crossing new horizons","splatoon 3",
    "pikmin 4","metroid prime 4","donkey kong bananza",
    # mobile popular
    "genshin","free fire max","pubg","codm","mlbb","aov","hok",
    "efootball mobile","fc mobile","dream league soccer","dls",
    "8 ball pool","ludo king","candy crush","subway surfers",
    "temple run","hill climb racing 2","dr driving","bus simulator indonesia",
    "bussid","truck simulator","car parking multiplayer","cpm",
    "sakura school simulator","sakura simulator","granny 3",
    "blockman go","mini world","growtopia","pixel gun 3d",
}
# Franchise tokens: a query containing one of these as a whole word is a
# game query (e.g. "pokemon legends za", "mario wonder").
FRANCHISE_TOKENS = {
    "pokemon","mario","sonic","zelda","kirby","metroid","halo","doom",
    "fallout","skyrim","witcher","cyberpunk","fortnite","minecraft",
    "roblox","valorant","genshin","honkai","tekken","fifa","efootball",
    "nba","motogp","wwe","ufc","naruto","dragonball","onepiece",
    "assassins","resident","silent","persona","nier","sekiro",
    "bloodborne","warframe","runescape","maplestory","ragnarok",
    "growtopia","bussid","sakura","granny","fnaf","among","overcooked",
    "stardew","terraria","palworld","helldivers","tarkov","dayz",
    "subnautica","balatro","hades","celeste","cuphead","undertale",
}
KNOWN = (KNOWN_GAMES | set(ALIASES) | set(ALIASES.values())
             | set(GENRES) | {g for games in GENRES.values() for g in games}
             | set(DEFAULT_SUGGEST))
# Command words allowed without a game (follow-ups handled separately).
COMMAND_RE = re.compile(
    r"^(yang\s+)?(pertama|kedua|ketiga|keempat|kelima|first|second|third|"
    r"fourth|fifth|nomor\s*\d|no\.?\s*\d|#\d)$|"
    r"^(hook|caption)(\s+lain|\s+variasi)?$|^top\s*\d+$|"
    r"^(lagi|more|semua|all|terbaru|newest|latest|paling baru|refresh|"
    r"ulang|update|cek lagi|scan lagi|kenapa(\s+nomor\s*1)?|why|"
    r"saran|rekomendasi|pilih yang mana|which one)$", re.I)



# Non-game topics are declined WITHOUT scanning, even though any game
# title (known or obscure) and any game facet may be scanned. A known
# game / facet / explicit game marker overrides a block word that is
# part of a real title ("cooking simulator", "restaurant simulator").
NON_GAME_RE = re.compile(
    r"\b(resep|recipe|recipes|masak|memasak|cuaca|weather|forecast|"
    r"berita|news|politik|politics|election|pemilu|presiden|president|"
    r"saham|stock|stocks|crypto|bitcoin|forex|investasi|investment|"
    r"harga|price|prices|belanja|shopping|hotel|flight|tiket pesawat|"
    r"travel|wisata|liburan|obat|medicine|dokter|doctor|sakit|disease|"
    r"penyakit|diet|tugas|homework|essay|makalah|terjemah|translate|"
    r"translation|lirik|lyrics|lagu|song|songs|musik|music|film|movie|"
    r"movies|drama|sinetron|makanan|food|foods|minuman|drink|"
    r"nasi goreng|mie goreng|rendang|sate|bakso|seblak|pizza|burger|"
    r"kopi|coffee|kesehatan|health|fitness|workout|yoga|"
    r"pekerjaan|job|jobs|loker|bisnis|business|marketing|"
    r"agama|religion|pacar|dating|cinta|love story|"
    r"siapa|kapan|dimana|di mana|kenapa|apakah|bagaimana cara|"
    r"who is|when is|where is|why is|how to cook|how to make)\b", re.I)
QUESTION_RE = re.compile(
    r"^(who|what|when|where|why|how|siapa|kapan|dimana|kenapa|"
    r"bagaimana|apakah)\b", re.I)


def is_known_game(raw):
    """True if this may be scanned: known game, any facet (genre /
    platform / mode / stream / content), all-games, explicit game
    marker, or a plausible obscure game title. Non-game topics and
    general questions are denied."""
    low = clean_query(raw).lower()
    if not low:
        return False
    title, facets = parse_facets(raw)
    known = (low in KNOWN or title in KNOWN
             or bool(set(re.findall(r"[a-z0-9]+", low)) & FRANCHISE_TOKENS)
             or any(len(t) >= 5 and re.search(rf"\b{re.escape(t)}\b", low)
                    for t in KNOWN))
    if known or facets or ALL_GAMES_RE.search(low) or GAME_MARKER.search(low):
        # still block a clear non-game ask that merely mentions a facet
        if NON_GAME_RE.search(low) and not known and not GAME_MARKER.search(low):
            return False
        return True
    if NON_GAME_RE.search(low) or QUESTION_RE.search(low):
        return False
    # Plausible obscure title: short, title-like, no sentence intent.
    words = title.split() if title else low.split()
    if 1 <= len(words) <= 6 and all(re.fullmatch(r"[a-z0-9][a-z0-9'&.-]*", w)
                                    for w in words):
        return True
    return False


def looks_non_game(raw):
    """True means decline without scanning."""
    return not is_known_game(raw)


def non_game_reply(raw, lang="en"):
    topic = clean_query(raw)[:60]
    return (f"Sorry, I only scan games, so I can't help with "
            f"\u201c{topic}\u201d.\n\n"
            f"Try: `all games` \u00b7 `gta 6` \u00b7 `mobile fps games` \u00b7 "
            f"`game streams` \u00b7 `suggest an fps game`.")


def answer(raw, session_id="local"):
    """One agent turn. Returns (text, meta)."""
    t0 = time.time()
    _turn_deadline[0] = time.monotonic() + TURN_BUDGET
    session = get_session(session_id)
    raw = (raw or "").strip()
    # mentions never carry intent
    bare = re.sub(r"@[\w.-]+", " ", raw)
    bare = re.sub(r"\bagent1[a-z0-9]{20,}\b", " ", bare, flags=re.I)
    bare = re.sub(r"\s+", " ", bare).strip(" ?.!")
    lang = detect_lang(bare, session)
    session["lang"] = lang

    if not bare or bare.lower() in GREETINGS:
        return greeting_reply(lang), {"ok": True, "greeting": True,
                                      "secs": round(time.time() - t0, 2)}

    cmp_pair = parse_compare(bare, session)
    if cmp_pair:
        return answer_compare(cmp_pair[0], cmp_pair[1], session, lang,
                              window=parse_window(bare))

    # Explicit all-games asks route to the pool scan before suggest
    # parsing can swallow them ("game apa yang trending").
    if (ALL_GAMES_RE.search(clean_query(bare) or bare.lower())
            and not parse_facets(bare)[1]):
        return answer_all_games(session, lang, top=parse_top(bare),
                                window=parse_window(bare))

    genre = parse_suggest(bare)
    if genre is not None:
        # suggest only for a known genre or a generic game ask
        suggest_ok = bool(genre) or bool(re.search(
            r"\b(game|games|clip|klip)\b", bare, re.I)) or bool(re.search(
            r"\b(bingung mau clip apa|clip apa|what should i clip|"
            r"what to clip)\b", bare, re.I))
        if not suggest_ok or (genre and genre not in GENRES):
            return non_game_reply(bare, lang), {
                "ok": True, "rejected_non_game": True,
                "secs": round(time.time() - t0, 2)}
        title, facets = parse_facets(bare)
        extra = {k: v for k, v in facets.items() if k != "genre"}
        if extra or (facets.get("genre") and len(facets["genre"]) > 1):
            search, label = build_query(bare)
            return answer_scan(search, session, lang, top=parse_top(bare),
                               window=parse_window(bare), label=label)
        return answer_suggest(genre, session, lang)

    if not session.get("rows") and re.fullmatch(
            r"(yang\s+)?(pertama|kedua|ketiga|keempat|kelima|first|second|third)"
            r"|(hook|caption)(\s+lain)?|top\s*\d+|lagi|more|terbaru|newest"
            r"|refresh|ulang", bare, re.I):
        msg = ("Tell me what to scan first. For example: `all games`, "
               "`gta 6`, `mobile fps games`, or `game streams`.")
        return msg, {"ok": True, "followup_no_context": True,
                     "secs": round(time.time() - t0, 2)}

    follow = answer_followup(bare, session, lang)
    if follow:
        text, meta = follow
        meta.setdefault("secs", round(time.time() - t0, 2))
        return text, meta

    if looks_non_game(bare):
        log_event("rejected_non_game", query=bare[:60])
        return non_game_reply(bare, lang), {
            "ok": True, "rejected_non_game": True,
            "secs": round(time.time() - t0, 2)}

    if ALL_GAMES_RE.search(clean_query(bare)) and not parse_facets(bare)[1]:
        return answer_all_games(session, lang, top=parse_top(bare),
                                window=parse_window(bare))
    query, label = build_query(bare)
    if not query or query.lower() in GREETINGS:
        return greeting_reply(lang), {"ok": True, "greeting": True,
                                      "secs": round(time.time() - t0, 2)}
    return answer_scan(query, session, lang, top=parse_top(bare),
                       window=parse_window(bare), label=label)


# --------------------------------------------------------------------------
# uAgents chat protocol (ASI:One). No end-session: the chat stays open so
# follow-ups ("the second one", "another hook") work as a real conversation.
# --------------------------------------------------------------------------
try:
    from uagents import Agent, Context, Protocol
    from uagents_core.contrib.protocols.chat import (
        ChatAcknowledgement, ChatMessage, TextContent, chat_protocol_spec,
    )

    agent = Agent(
        name="foxymuse-radar",
        publish_agent_details=True,
        description=("foxymuse Radar: dynamic game radar. Scan all games, "
                     "any title, or scan by genre, platform, mode, or "
                     "stream (mobile fps games, ps5 racing, game streams, "
                     "valorant ranked). Fastest-rising videos and live "
                     "streams ranked by views/hour and current watchers, "
                     "hook and caption drafts, comparisons, and follow-ups. "
                     "For small gaming creators who post clips daily."),
    )
    protocol = Protocol(spec=chat_protocol_spec)

    def _text_msg(text):
        return ChatMessage(
            timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
            content=[TextContent(type="text", text=text)])

    @protocol.on_message(ChatMessage)
    async def handle(ctx: Context, sender: str, msg: ChatMessage):
        await ctx.send(sender, ChatAcknowledgement(
            timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id))
        raw = " ".join(c.text for c in msg.content
                       if isinstance(c, TextContent)).strip()
        ctx.logger.info(f"radar turn: {raw!r} from {sender}")
        if not raw:
            return  # platform handshake; ack above is enough, no greeting spam
        # Hosted processes are not guaranteed to survive between messages,
        # so session memory lives in Agentverse storage, keyed by sender.
        try:
            stored = ctx.storage.get(f"session:{sender}")
            if isinstance(stored, dict) and stored.get("rows"):
                _sessions[sender] = stored
        except Exception as e:
            ctx.logger.info(f"session load failed: {e}")
        try:
            text, meta = await asyncio.to_thread(answer, raw, sender)
        except Exception as e:
            ctx.logger.info(f"answer failed: {e}")
            text = ("Sorry, that scan hit a snag. Try again in a moment, "
                    "or send `all games`.")
            meta = {"ok": False, "error": str(e)[:200]}
        try:
            ctx.storage.set(f"session:{sender}", _sessions.get(sender, {}))
        except Exception as e:
            ctx.logger.info(f"session save failed: {e}")
        log_event("agent_reply", **meta)
        await ctx.send(sender, _text_msg(text))

    @protocol.on_message(ChatAcknowledgement)
    async def handle_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        ctx.logger.info(f"ack from {sender}")

    agent.include(protocol, publish_manifest=True)
except Exception as _e:  # uagents absent (plain local test): core still works
    agent = None
    log_event("uagents_unavailable", error=str(_e)[:200])


if __name__ == "__main__":
    if len(sys.argv) > 1:  # each arg = one turn of the same session
        for turn in sys.argv[1:]:
            print(f"\n>>> {turn}")
            text, meta = answer(turn, "cli")
            print(text)
            print(meta, file=sys.stderr)
    elif agent is not None:
        print("agent address:", agent.address)
        agent.run()
