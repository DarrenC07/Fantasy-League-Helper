"""Leak scan: no secret from .env (ESPN cookies, Discord webhook) and no private league name may be tracked,
staged, or in git history.

python scripts/leak_scan.py                          # tracked + staged files
python scripts/leak_scan.py --history                # also every commit's diff
python scripts/leak_scan.py --history --allow-history-names   # report names in history without failing

Secrets: the values in .env plus cookie/webhook patterns. Never printed: only the file (or commit) and
which key matched.

Private names: the user's first name, the user's team name, the league name and every other team name.
Read live from ESPN with the .env login; the list is also kept in leak_names.txt (gitignored), which is
the fallback when ESPN can't be reached and can hold extra names (one per line, # for comments).
Matched case-insensitively as whole words (a name inside a longer word, like a username, doesn't count).
Hits show a masked name. Only added lines of a diff are checked for names.

Exit 1 on any secret, and on any name outside history (or in history without --allow-history-names).
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMES_FILE = ROOT / "leak_names.txt"
SECRET_KEYS = ("ESPN_S2", "ESPN_SWID", "DISCORD_WEBHOOK_URL")
PATTERNS = {
    "discord webhook URL": re.compile(r"discord(app)?\.com/api/webhooks/\d+/[\w-]{20,}"),
    "SWID-style GUID cookie": re.compile(r"SWID\s*[=:]\s*['\"]?\{[0-9A-Fa-f-]{36}\}"),
    "espn_s2 cookie value": re.compile(r"espn_s2\s*[=:]\s*['\"]?[A-Za-z0-9%]{60,}"),
}
BINARY = (".png", ".jpg", ".jpeg", ".gif", ".pyc", ".ico", ".pdf")
APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "`": "'"})


def read_env() -> dict[str, str]:
    f = ROOT / ".env"
    if not f.exists():
        return {}
    out = {}
    for line in f.read_text(encoding="utf-8").splitlines():
        k, _, v = line.partition("=")
        if k.strip() and not k.strip().startswith("#"):
            out[k.strip()] = v.strip().strip("'\"")
    return out


def env_secrets(env: dict[str, str] | None = None) -> dict[str, str]:
    env = read_env() if env is None else env
    out = {}
    for k in SECRET_KEYS:
        v = env.get(k, "")
        if len(v) >= 8:
            out[k] = v
            out[k + " (braces stripped)"] = v.strip("{}")
    return out


# ---------------- private names ----------------

def names_from_payload(d: dict, swid: str) -> dict[str, str]:
    """{name: kind} from ESPN's league payload (mTeam + mSettings views)."""
    out = {}
    league = (d.get("settings") or {}).get("name", "").strip()
    if league:
        out[league] = "league name"
    me = swid.strip().strip("{}").lower()
    for m in d.get("members", []) or []:
        if str(m.get("id", "")).strip("{}").lower() == me:
            first = (m.get("firstName") or "").strip()
            if first:
                out[first] = "user's first name"
    for t in d.get("teams", []) or []:
        owners = {str(o).strip("{}").lower() for o in t.get("owners", []) or []}
        name = (t.get("name") or " ".join(x for x in (t.get("location"), t.get("nickname")) if x) or "").strip()
        if name:
            out[name] = "user's team name" if me in owners else "team name"
    return out


def live_names(env: dict[str, str]) -> dict[str, str] | None:
    """Names read from ESPN with the .env login, or None if that isn't possible."""
    if not all(env.get(k) for k in ("ESPN_LEAGUE_ID", "ESPN_S2", "ESPN_SWID")):
        return None
    try:
        from espn_api.requests.espn_requests import EspnFantasyRequests
        req = EspnFantasyRequests("nba", int(env.get("ESPN_YEAR") or 2027), int(env["ESPN_LEAGUE_ID"]),
                                  cookies={"espn_s2": env["ESPN_S2"], "SWID": env["ESPN_SWID"]})
        d = req.league_get(params={"view": ["mTeam", "mSettings"]})
    except Exception:  # noqa: BLE001 - never echo request details (they can carry cookies)
        return None
    return names_from_payload(d, env["ESPN_SWID"]) or None


def load_names_file(path: Path = NAMES_FILE) -> dict[str, str]:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, _, kind = line.split("#", 1)[0].partition("\t")
        if name.strip():
            out[name.strip()] = kind.strip() or "listed name"
    return out


def save_names_file(names: dict[str, str], path: Path = NAMES_FILE) -> None:
    lines = ["# Private names the leak scan blocks (gitignored). Refreshed from ESPN on every scan;",
             "# add extra names by hand, one per line (optionally: name<TAB>kind)."]
    lines += [f"{n}\t{k}" for n, k in sorted(names.items(), key=lambda x: (x[1], x[0].lower()))]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def private_names(env: dict[str, str]) -> tuple[dict[str, str], str]:
    """({name: kind}, source). Live names are merged into the fallback file."""
    saved = load_names_file()
    live = live_names(env)
    if live:
        merged = {**saved, **live}
        if merged != saved:
            save_names_file(merged)
        return merged, "ESPN live + " + NAMES_FILE.name
    return saved, (NAMES_FILE.name + " only (ESPN not reachable)") if saved else "none"


def name_patterns(names: dict[str, str]) -> list[tuple[str, str, re.Pattern]]:
    out = []
    for n, kind in names.items():
        n = n.translate(APOSTROPHES)
        out.append((n, kind, re.compile(r"(?<!\w)" + re.escape(n) + r"(?!\w)", re.IGNORECASE)))
    return out


def mask(name: str) -> str:
    return name[:2] + "*" * max(3, len(name) - 2)


def name_hits(text: str, pats, added_only: bool = False) -> list[tuple[int, str, str]]:
    """(line number, kind, masked name) for each line holding a private name."""
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        if added_only and not (line.startswith("+") and not line.startswith("+++")):
            continue
        line = line.translate(APOSTROPHES)
        for n, kind, rx in pats:
            if rx.search(line):
                hits.append((i, kind, mask(n)))
    return hits


# ---------------- scanning ----------------

def git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True).stdout


def scan_text(text: str, secrets: dict[str, str]) -> list[str]:
    hits = [k for k, v in secrets.items() if v and v in text]
    hits += [name for name, rx in PATTERNS.items() if rx.search(text)]
    return sorted(set(hits))


def history_commits() -> list[tuple[str, str]]:
    """(short hash, patch) for every commit on every ref."""
    out, cur, buf = [], None, []
    for line in git("log", "-p", "--all", "--format=@@COMMIT %h").splitlines():
        if line.startswith("@@COMMIT "):
            if cur:
                out.append((cur, "\n".join(buf)))
            cur, buf = line.split()[1], []
        else:
            buf.append(line)
    if cur:
        out.append((cur, "\n".join(buf)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", action="store_true")
    ap.add_argument("--allow-history-names", action="store_true",
                    help="report private names found in history, but don't fail on them")
    a = ap.parse_args()
    env = read_env()
    secrets = env_secrets(env)
    names, source = private_names(env)
    pats = name_patterns(names)
    problems, warnings = [], []
    tracked = set(git("ls-files").split("\n")) | set(git("diff", "--cached", "--name-only").split("\n"))
    tracked.discard("")
    for name in [".env"] + [n for n in tracked if n.startswith(".env") and n != ".env.example"]:
        if name in tracked:
            problems.append(f"{name}: secrets file is tracked/staged")
    for name in sorted(tracked):
        for _, kind, m in name_hits(name, pats):
            problems.append(f"{name}: file path holds a {kind} ({m})")
        f = ROOT / name
        if not f.is_file() or f.suffix.lower() in BINARY:
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        for h in scan_text(text, secrets):
            problems.append(f"{name}: {h}")
        for ln, kind, m in name_hits(text, pats):
            problems.append(f"{name}:{ln}: {kind} ({m})")
    staged = git("diff", "--cached")
    for h in scan_text(staged, secrets):
        problems.append(f"staged diff: {h}")
    for _, kind, m in name_hits(staged, pats, added_only=True):
        problems.append(f"staged diff: {kind} ({m})")
    if a.history:
        commits = history_commits()
        for h in scan_text("\n".join(p for _, p in commits), secrets):
            problems.append(f"git history: {h}")
        named = {}
        for sha, patch in commits:
            for _, kind, m in name_hits(patch, pats, added_only=True):
                named.setdefault(sha, set()).add(f"{kind} ({m})")
        for sha, found in named.items():
            (warnings if a.allow_history_names else problems).append(
                f"git history {sha}: {', '.join(sorted(found))}")
    print(f"Leak scan: {len(tracked)} tracked/staged files, {len(secrets) // 2} .env secrets, "
          f"{len(names)} private names ({source})" + (f", full history ({len(commits)} commits)" if a.history else "")
          + ".")
    if not tracked:
        print("Note: nothing is tracked or staged yet, so no files were checked. Stage the files (git add -A) "
              "and run the scan again before the first commit.")
    if not names:
        print("Note: no private names to check (no ESPN login in .env and no leak_names.txt).")
    if warnings:
        print(f"Private names in git history (reported, not failing: --allow-history-names), {len(warnings)} commits:")
        print("\n".join(f"- {w}" for w in warnings))
    if problems:
        print("LEAKS FOUND:\n" + "\n".join(f"- {p}" for p in problems))
        return 1
    print("Clean: no secrets" + (" and no private names" if names else "") + " found"
          + (" outside history." if warnings else "."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
