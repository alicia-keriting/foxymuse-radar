# foxymuse Radar

foxymuse Radar on Agentverse and ASI:One (first entered as Trend-to-Clip Radar).

Name a game or niche, get the fastest-rising videos right now ranked by
views/hour, plus a ready hook and caption draft. Built for small short-form
creators (Reels / TikTok / Shorts) who post daily and need to know what is
rising before it peaks, not after.

**Live agent:** `@foxymuse-radar`
- Agentverse: https://agentverse.ai/agents/details/agent1qf9czxfslp0uyc7cktdk5r4lmfp6dauv4hh8plyu2tgpkw4ffrnvsr7hmg7/profile
- ASI:One: https://asi1.ai/ai/agent1qf9czxfslp0uyc7cktdk5r4lmfp6dauv4hh8plyu2tgpkw4ffrnvsr7hmg7

**Public page / live demo:** https://radar.foxymuse.cv

## How to use

Open the ASI:One link above, or mention `@foxymuse-radar` in ASI:One, and send one game or niche
name - that is the whole job, one turn:

```
gta 6
fortnite
minecraft
valorant
roblox
```

You get back, in one reply:

1. The top rising videos from the last 24h, ranked by **views/hour**
   (channel, age, link for each)
2. A **hook draft** for the #1 rising video
3. A **caption draft** with creator credit + source link + hashtags

Want another niche? Just name the game.

## Why views/hour

Total views reward old videos. A daily clip creator needs velocity: a video
doing 30,000 views/hour at 8 hours old is a wave you can still ride; a
10M-view video from last month is not. Ranking by views/hour over a 24h
window first, auto-widening for quiet games surfaces the wave while it is still rising.

## How it works

- `agent.py` - the deployed agent, single file, stdlib-only data path.
  Fetches YouTube search results, parses `ytInitialData` video entries
  (title / views / published time / length / channel), includes live
  streams labelled LIVE and ranked by current watchers, filters out
  Shorts-length videos, computes views/hour, ranks, and drafts
  the hook + caption. In-memory cache per niche (TTL 10m) so repeat replies
  are instant; a cold niche is two parallel search fetches (~2-7s).
  Speaks the Agent Chat Protocol (uAgents), so it is reachable from ASI:One.
- `radar.py` - the same ranking engine as a local module (search variants +
  channel RSS ages), with disk cache and JSONL telemetry.
- `server.py` - optional local public page + API (`GET /api/radar?q=gta+6`,
  `POST /api/review`) on `127.0.0.1:18796`.
- `prewarm.py` - pre-fills the local cache for common niches.

Telemetry is emitted as JSON lines. Hosted agent: `radar_fetch`,
`scan_partial`, `agent_reply`. Local engine: `answer_ok`, `answer_empty`.

## Run / test locally

```bash
# No install needed for the data path (stdlib only):
python3 agent.py "gta 6"
python3 agent.py "valorant"

# Full agent (Agent Chat Protocol) - needs uAgents:
pip install "uagents>=0.25.5"
python3 agent.py

# Local web page + API (needs yt-dlp, Python 3.10-3.12):
python3 -m pip install -r requirements.txt
python3 server.py   # http://127.0.0.1:18796
```

Deploying to Agentverse: create a Hosted Agent and paste `agent.py` as-is
(it is self-contained), or use `avctl hosting push`. Set the profile name,
description, keywords, and starter prompts (`all games`,
`mobile fps games`, `game streams`, `gta 6 vs fortnite`,
`suggest an fps game`) so ASI:One can discover it.

## Example sessions (real data, 14 Dec 2026)

See [`examples/sessions-2026-12-14.md`](examples/sessions-2026-12-14.md) -
verbatim replies for `gta 6`, `valorant`, and `roblox` from the live hosted
agent, plus local `fortnite` / `minecraft` runs. Numbers move fast; that is
the point of the tool.

## Limitations

- Views/hour for videos older than a day is estimated from relative
  upload-time text ("2 days ago"), so ages are coarse (24h / 48h buckets).
  Those rates are shown with a leading tilde, like ~1,234/h.
- Scans run against a time budget and return partial results rather than
  hanging on one slow fetch.
- Live streams are included and labelled LIVE, ranked by current
  watchers, so stream scans show what is live now plus stream videos.
  Shorts-length videos are filtered out on purpose: the output is
  source material worth clipping, not clips that already exist.
- A niche with nothing rising after widening returns an honest empty answer
  instead of padding the list.

## License

MIT - see [LICENSE](LICENSE).
