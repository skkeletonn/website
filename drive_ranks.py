"""Wifiskeleton Drive contributor ranks (IQ levels).

Points are shown as "IQ" on the site. A rank is just a threshold on total IQ.
Edit the list to rename ranks or move the thresholds.
"""

DRIVE_RANKS = [
    {"name": "Rookie",      "at": 0,    "color": "#8e8e93"},
    {"name": "Contributor", "at": 25,   "color": "#30a46c"},
    {"name": "Regular",     "at": 75,   "color": "#0071e3"},
    {"name": "Editor",      "at": 200,  "color": "#8944ab"},
    {"name": "Scholar",     "at": 500,  "color": "#e8412c"},
    {"name": "Legend",      "at": 1000, "color": "#c58a00"},
]


def rank_info(points):
    """Return the rank a point total sits in, plus progress to the next one."""
    points = max(int(points or 0), 0)
    idx = 0
    for i, r in enumerate(DRIVE_RANKS):
        if points >= r["at"]:
            idx = i
    cur = DRIVE_RANKS[idx]
    nxt = DRIVE_RANKS[idx + 1] if idx + 1 < len(DRIVE_RANKS) else None
    if nxt:
        pct = round((points - cur["at"]) / (nxt["at"] - cur["at"]) * 100)
        to_next = nxt["at"] - points
    else:
        pct, to_next = 100, 0
    return {
        "level": idx + 1, "name": cur["name"], "color": cur["color"], "at": cur["at"],
        "next": nxt["name"] if nxt else None, "next_at": nxt["at"] if nxt else None,
        "pct": pct, "to_next": to_next,
    }
