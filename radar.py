"""foxymuse Radar core: real YouTube trend data ranked by views/hour.

Search variants merged + deduped, ages from channel RSS (exact) or
search-page relative text,
ranked by views/hour. Results cached per niche so agent replies stay <20s.
"""
import hashlib, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path

ROOT = Path(__file__).parent
CACHE = ROOT / "cache"; CACHE.mkdir(exist_ok=True)
TELEMETRY = ROOT / "telemetry.jsonl"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"}
UPLOAD_DATE_SORT = "&sp=CAI%253D"
CACHE_TTL = 2 * 3600

def log_event(kind, **kw):
    rec = {"ts": time.time(), "kind": kind, **kw}
    with open(TELEMETRY, "a") as f:
        f.write(json.dumps(rec) + "\n")

def parse_age_hours(text):
    if not text: return None
    t = text.lower().replace("streamed", "").replace("premiered", "").strip()
    for pat, mult in [(r"(\d+)\s*months?", 720.0), (r"(\d+)\s*weeks?", 168.0),
                      (r"(\d+)\s*days?", 24.0), (r"(\d+)\s*hours?", 1.0),
                      (r"(\d+)\s*minutes?", 1/60), (r"(\d+)\s*seconds?", 1/3600)]:
        m = re.search(pat, t)
        if m: return int(m.group(1)) * mult
    return None

def relative_ages(search_url):
    try:
        req = urllib.request.Request(search_url, headers=UA)
        html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    except Exception:
        return {}
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
    if not m: return {}
    try: data = json.loads(m.group(1))
    except Exception: return {}
    ages = {}
    def walk(o):
        if isinstance(o, dict):
            vr = o.get("videoRenderer")
            if isinstance(vr, dict):
                pub = vr.get("publishedTimeText") or {}
                txt = pub.get("simpleText") or "".join(
                    r.get("text", "") for r in pub.get("runs", []) if isinstance(r, dict))
                h = parse_age_hours(txt)
                if vr.get("videoId") and h is not None:
                    ages.setdefault(vr["videoId"], h)
            for v in o.values(): walk(v)
        elif isinstance(o, list):
            for v in o: walk(v)
    walk(data); return ages

def rss_ages(channel_ids):
    out = {}
    for cid in channel_ids:
        try:
            req = urllib.request.Request(
                f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", headers=UA)
            xml = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
        except Exception:
            continue
        for block in xml.split("<entry>")[1:]:
            vid = re.search(r"<yt:videoId>([^<]+)</yt:videoId>", block)
            pub = re.search(r"<published>([^<]+)</published>", block)
            if vid and pub:
                try: out[vid.group(1)] = datetime.fromisoformat(pub.group(1)).timestamp()
                except Exception: pass
        time.sleep(0.3)
    return out

def ytdlp_json(url, args=()):
    import shutil
    if not find_spec("yt_dlp") and not shutil.which("yt-dlp"):
        raise RuntimeError("yt-dlp is not installed. Run: python3 -m pip install -r requirements.txt")
    cmd = [sys.executable, "-m", "yt_dlp"] if find_spec("yt_dlp") else ["yt-dlp"]
    cmd += ["--no-config", "--no-warnings", "--no-progress", "-J"]
    cookies = os.environ.get("YTDLP_COOKIES")
    if cookies and Path(cookies).is_file():
        cmd += ["--cookies", cookies]
    try:
        result = subprocess.run([*cmd, *args, url], capture_output=True, check=True, timeout=120)
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise RuntimeError("Video search failed.") from None
    if not isinstance(data, dict):
        raise RuntimeError("Invalid video search result.")
    return data

def fetch_radar(query, hours=48, limit=25):
    """Live fetch via yt-dlp flat search. Returns rows ranked views/hour."""
    entries, seen, rel = [], set(), {}
    for variant in ["{q}", "{q} gameplay"]:
        q = urllib.parse.quote_plus(variant.format(q=query))
        url = f"https://www.youtube.com/results?search_query={q}{UPLOAD_DATE_SORT}"
        try:
            flat = ytdlp_json(url, ["--flat-playlist", "--playlist-end", str(limit)])
        except (SystemExit, Exception):
            continue
        for e in flat.get("entries", []):
            if e.get("url") and "/shorts/" not in e["url"] and e.get("id") not in seen:
                seen.add(e.get("id")); entries.append(e)
        for vid, h in relative_ages(url).items(): rel.setdefault(vid, h)
        time.sleep(1)
    now = time.time()
    cids = []
    for e in entries:
        cid = e.get("channel_id")
        if cid and cid not in cids: cids.append(cid)
    rss = rss_ages(cids[:40])
    rows = []
    for e in entries:
        is_live = e.get("live_status") == "is_live"
        # Live watchers only from the concurrent count. Zero stays zero;
        # total views must never pose as current watchers.
        v = (e.get("concurrent_view_count") or 0) if is_live else (e.get("view_count") or 0)
        if is_live:
            age = 0
        elif e.get("id") in rss: age = max(0.25, (now - rss[e["id"]]) / 3600)
        elif e.get("id") in rel: age = max(0.25, rel[e["id"]])
        else: continue
        if age > hours: continue
        rows.append({"views_per_hour": v if is_live else round(v / age), "views": v,
                     "watching": v if is_live else None, "is_live": is_live,
                     "age_hours": round(age, 1),
                     "duration_min": round((e.get("duration") or 0) / 60),
                     "channel": e.get("channel") or "", "title": e.get("title") or "",
                     "url": e.get("webpage_url") or e["url"]})
    rows.sort(key=lambda r: -r["views_per_hour"])
    return rows

def slug(q):
    base = re.sub(r"[^a-z0-9]+", "-", q.lower()).strip("-") or "niche"
    return base + "-" + hashlib.sha1(q.strip().lower().encode()).hexdigest()[:8]

def get_radar(query, force=False):
    """Cached radar per niche (TTL 2h). Returns (rows, cached_bool, fetched_at)."""
    p = CACHE / f"{slug(query)}.json"
    old = None
    if p.exists():
        try:
            old = json.loads(p.read_text())
        except Exception:
            old = None  # corrupt cache is a miss, not a crash
    if old and not force and old.get("query") == query and \
            time.time() - old["fetched_at"] < (CACHE_TTL if old.get("rows") else 300):
        return old["rows"], True, old["fetched_at"]
    try:
        rows = fetch_radar(query)
    except Exception:
        if old and old.get("rows"):
            return old["rows"], True, old["fetched_at"]  # keep last good
        raise
    fetched = time.time()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"query": query, "fetched_at": fetched, "rows": rows}))
    tmp.replace(p)  # atomic: readers never see a partial file
    log_event("radar_fetch", query=query, rows=len(rows))
    return rows, False, fetched

def hook_caption(row, query):
    title = re.sub(r"\s+", " ", row["title"]).strip()
    core = re.split(r"[|—–-]", title)[0].strip()[:60]
    hook = core.upper() if len(core) > 8 else f"{query.upper()} IS BLOWING UP RIGHT NOW"
    caption = (f"{core} — rising at {row['views_per_hour']:,} views/hour. "
               f"Credit: {row['channel']} Source: {row['url']} "
               f"#{re.sub(r'[^a-z0-9]', '', query.lower()) or 'gaming'} #gaming #clips")
    return hook, caption

def answer(query, top=5):
    """One-turn agent answer. Returns (text, meta)."""
    t0 = time.time()
    try:
        rows, cached, fetched = get_radar(query)
    except Exception as e:
        log_event("answer_error", query=query, error=str(e)[:200])
        return (f"Radar hiccup for '{query}' — try again in a minute, or try a niche like 'gta 6' or 'fortnite'.",
                {"ok": False, "secs": round(time.time() - t0, 2)})
    if not rows:
        log_event("answer_empty", query=query)
        return (f"No fresh uploads rising in '{query}' in the last 48h. Try a broader niche, e.g. 'gta 6', 'fortnite', 'minecraft'.",
                {"ok": True, "rows": 0, "cached": cached, "secs": round(time.time() - t0, 2)})
    lines = [f"Fastest-rising in {query} right now (views/hour, last 48h):"]
    for i, r in enumerate(rows[:top], 1):
        if r.get("is_live"):
            lines.append(f"{i}. LIVE {r['views_per_hour']:,} watching — {r['title'][:70]} ({r['channel']}, live now) {r['url']}")
        else:
            lines.append(f"{i}. {r['views_per_hour']:,}/h — {r['title'][:70]} ({r['channel']}, {r['age_hours']}h old) {r['url']}")
    hook, caption = hook_caption(rows[0], query)
    lines += ["", f"Hook draft: {hook}", f"Caption draft: {caption}",
              "", "Want another niche? Just name the game."]
    secs = round(time.time() - t0, 2)
    log_event("answer_ok", query=query, rows=len(rows), cached=cached, secs=secs)
    return "\n".join(lines), {"ok": True, "rows": len(rows), "cached": cached, "secs": secs}

if __name__ == "__main__":
    q = " ".join(sys.argv[1:]) or "gta 6"
    text, meta = answer(q)
    print(text); print(meta, file=sys.stderr)
