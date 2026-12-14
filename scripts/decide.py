"""Record a decision on a proposal: python scripts/decide.py <id> approve|reject [note]

Trades need their own confirmation: python scripts/decide.py <id> approve --confirm-trade

Appends to reports/decisions.jsonl. Recording an approval does NOT execute anything: the user makes
every move manually in the ESPN app; action tracking (agents/action_tracker.py, scripts/track.py) logs whether it was taken.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.orchestrator import TradeNeedsConfirm, UnknownProposal, record_decision  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("id")
    ap.add_argument("decision", choices=["approve", "reject"])
    ap.add_argument("note", nargs="*")
    ap.add_argument("--confirm-trade", action="store_true", help="required to approve a trade proposal")
    a = ap.parse_args()
    try:
        e = record_decision(a.id, a.decision, " ".join(a.note), confirm_trade=a.confirm_trade)
    except (UnknownProposal, TradeNeedsConfirm) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2
    print(f"Recorded: {e['decision']} {e['id']} ({e['kind']}: {e['move']}). Nothing was executed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
