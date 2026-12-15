"""Public page + JSON API for foxymuse Radar (stdlib only).

GET /            public page (agent at work, live radar, telemetry, reviews)
GET /api/radar?q=gta+6   JSON one-turn answer
POST /api/review {name, stars, text}  append review (JSONL)
"""
import json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from radar import answer, get_radar, log_event, TELEMETRY

ROOT = Path(__file__).parent
REVIEWS = ROOT / "reviews.jsonl"
PORT = 18796

def telemetry_summary():
    counts = {}
    if TELEMETRY.exists():
        for line in TELEMETRY.read_text().splitlines():
            try: k = json.loads(line)["kind"]
            except Exception: continue
            counts[k] = counts.get(k, 0) + 1
    return counts

def reviews():
    if not REVIEWS.exists(): return []
    out = []
    for line in REVIEWS.read_text().splitlines():
        try: out.append(json.loads(line))
        except Exception: pass
    return out[-20:]

PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>foxymuse Radar</title>
<style>body{font-family:system-ui;max-width:760px;margin:2rem auto;padding:0 1rem;line-height:1.5}
input,button{font-size:1rem;padding:.5rem}pre{white-space:pre-wrap;background:#111;color:#eee;padding:1rem;border-radius:8px}
.small{color:#666;font-size:.9rem}</style></head><body>
<h1>foxymuse Radar</h1>
<p>Name a game or niche. Get the fastest-rising videos right now, ranked by
views/hour, plus a ready hook and caption draft. One turn, real data,
built for small short-form creators who post daily.</p>
<p><input id=q value="gta 6" size=24> <button onclick=go()>Radar</button></p>
<pre id=out>Try gta 6, fortnite, minecraft, valorant…</pre>
<p class=small id=tele></p>
<h2>Reviews</h2><div id=rev></div>
<p><input id=rname placeholder="name" size=12>
<select id=rstars><option>5</option><option>4</option><option>3</option><option>2</option><option>1</option></select>
<input id=rtext placeholder="did it finish the job?" size=34>
<button onclick=review()>Review</button></p>
<script>
async function go(){out.textContent='scanning…';
 const r=await fetch('/api/radar?q='+encodeURIComponent(q.value));const d=await r.json();
 out.textContent=d.text+'\\n\\n['+d.meta.secs+'s'+(d.meta.cached?', cached':'')+']';load();}
async function load(){const r=await fetch('/api/meta');const d=await r.json();
 tele.textContent='telemetry: '+JSON.stringify(d.telemetry);
 rev.innerHTML=d.reviews.map(x=>'<p>'+'★'.repeat(x.stars)+' <b>'+x.name+'</b> — '+x.text+'</p>').join('')||'<p class=small>no reviews yet</p>';}
async function review(){await fetch('/api/review',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({name:rname.value||'anon',stars:+rstars.value,text:rtext.value})});rtext.value='';load();}
load();
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b))); self.end_headers()
        self.wfile.write(b)
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            log_event("page_view")
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/api/radar":
            q = (parse_qs(u.query).get("q") or ["gta 6"])[0][:60]
            text, meta = answer(q)
            return self._send(200, json.dumps({"query": q, "text": text, "meta": meta}))
        if u.path == "/api/meta":
            return self._send(200, json.dumps({"telemetry": telemetry_summary(), "reviews": reviews()}))
        if u.path == "/health":
            return self._send(200, json.dumps({"ok": True, "ts": time.time()}))
        return self._send(404, json.dumps({"error": "not found"}))
    def do_POST(self):
        if urlparse(self.path).path != "/api/review":
            return self._send(404, json.dumps({"error": "not found"}))
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            rec = {"ts": time.time(), "name": str(d.get("name", "anon"))[:40],
                   "stars": max(1, min(5, int(d.get("stars", 5)))),
                   "text": str(d.get("text", ""))[:300]}
        except Exception:
            return self._send(400, json.dumps({"error": "bad json"}))
        with open(REVIEWS, "a") as f: f.write(json.dumps(rec) + "\n")
        log_event("review", stars=rec["stars"])
        return self._send(200, json.dumps({"ok": True}))
    def log_message(self, *a): pass

if __name__ == "__main__":
    print(f"radar server on 127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
