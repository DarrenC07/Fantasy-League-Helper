"""News in the store: cross-source de-duplication.

Every source item keeps its own row (uid = source id). When two sources report the same story for the same
player, the later copy gets `dup_of` = the first report's uid, so counts and "first known at" times use one
item per story. The same-story test matches the live news code's rule (agents/news_monitor.same_story): close
in time AND (similar words, the same box-score numbers, or the same status + day), and headlines naming
different statuses are an update, never a copy.
"""
import re
from datetime import datetime, timedelta

STOPWORDS = set("a an the and or of to in on for at with from by is was will be his her he has had have "
                "after over during vs against game games night season this that it as".split())
STATUS_WORDS = ("out", "doubtful", "questionable", "probable", "available", "return", "traded", "waived",
                "signed", "start", "bench")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WINDOW = timedelta(hours=18)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS and len(w) > 1}


def _signature(text: str) -> tuple:
    t = text.lower()
    return (frozenset(w for w in STATUS_WORDS if re.search(rf"\b{w}\b", t)),
            frozenset(d for d in WEEKDAYS if d in t))


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\b\d+(?:-\d+)?\b", re.sub(r"(\d+)-of-(\d+)", r"\1-\2", text)))


def same_story(a: dict, b: dict) -> bool:
    """a, b: rows with published (datetime), date_only, headline, summary."""
    if a["date_only"] or b["date_only"]:
        if abs((a["published"].date() - b["published"].date()).days) > 1:
            return False
    elif abs(a["published"] - b["published"]) > WINDOW:
        return False
    ha, hb = _signature(a["headline"])[0], _signature(b["headline"])[0]
    if ha and hb and not (ha & hb):
        return False
    ta, tb = f"{a['headline']} {a['summary']}", f"{b['headline']} {b['summary']}"
    wa, wb = _words(ta), _words(tb)
    if wa and wb and len(wa & wb) / len(wa | wb) >= 0.3:
        return True
    shared = _numbers(ta) & _numbers(tb)
    if len(shared) >= 3 or (len(shared) >= 2 and any("-" in n for n in shared)):
        return True
    sa, sb = _signature(ta), _signature(tb)
    return bool(sa[0] & sb[0]) and (bool(sa[1] & sb[1]) or not (sa[1] or sb[1]))


def mark_duplicates(con, since: datetime | None = None) -> int:
    """Set dup_of on later copies of a story from another source (per player, oldest report wins). Returns the
    number of rows newly marked. Items without a matched player are left alone (nothing to compare against)."""
    q = ("SELECT uid, source, player_id, published, date_only, headline, summary, dup_of FROM news "
         "WHERE player_id IS NOT NULL AND published IS NOT NULL")
    args: tuple = ()
    if since is not None:
        q += " AND published >= ?"
        args = ((since - WINDOW * 2).isoformat(timespec="seconds"),)
    by_player: dict[int, list[dict]] = {}
    for r in con.execute(q + " ORDER BY published, date_only", args):
        d = dict(r)
        d["published"] = datetime.fromisoformat(d["published"])
        by_player.setdefault(d["player_id"], []).append(d)
    marked = 0
    for items in by_player.values():
        firsts: list[dict] = []
        for it in items:
            if it["dup_of"]:
                continue
            hit = next((f for f in firsts if f["source"] != it["source"] and same_story(f, it)), None)
            if hit is None:
                firsts.append(it)
                continue
            con.execute("UPDATE news SET dup_of = ? WHERE uid = ?", (hit["uid"], it["uid"]))
            marked += 1
    return marked
