"""Prewarm radar cache for starter niches so agent replies stay <20s."""
from radar import get_radar

for q in ["gta 6", "fortnite", "minecraft", "valorant"]:
    rows, cached, _ = get_radar(q, force=True)
    top = rows[0]["views_per_hour"] if rows else 0
    print(q, len(rows), "rows, top", top, "/h", flush=True)
