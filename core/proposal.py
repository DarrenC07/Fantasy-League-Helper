"""Proposals: the only thing agents hand to the user, who makes every move manually in the ESPN app.

A proposal's id is a short sha256 of the canonical JSON of {kind, move}: the same move always
gets the same id, whatever the projections or wording say. Numbers and text can change between
runs; the id only changes when the move itself does. Action tracking
(agents/action_tracker.py) logs each id as taken or not taken by matching the user's own ESPN moves.
"""
import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime

KINDS = ("lineup", "add_drop", "ir", "trade")


def proposal_id(kind: str, move: dict) -> str:
    canon = json.dumps({"kind": kind, "move": move}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:10]


@dataclass
class Proposal:
    kind: str
    move: dict                       # the move contents, the only input to the id
    title: str                       # one line, e.g. "ADD Rudy Gobert, DROP Jalen Suggs"
    why: str
    week_fp: float | None            # projected FP impact this matchup
    ros_fp: float | None             # projected FP impact rest of season (raw)
    give_up: str
    closes_at: datetime | None       # last moment the move can still be made / is useful
    how: str = ""
    checks: list[str] = field(default_factory=list)  # game-log / news double-check lines

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown proposal kind {self.kind!r}")

    @property
    def id(self) -> str:
        return proposal_id(self.kind, self.move)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["id"] = self.id
        d["closes_at"] = self.closes_at.isoformat() if self.closes_at else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Proposal":
        d = {k: v for k, v in d.items() if k != "id"}
        if d.get("closes_at"):
            d["closes_at"] = datetime.fromisoformat(d["closes_at"])
        return cls(**d)
