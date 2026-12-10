"""What each tactic tends to produce, and what a decision was worth.

A decision is judged before its result is known. The chosen tactic and its
alternative each start from a distribution of base-out states, which is then
pushed through the next batters in the order against the pitcher on the mound
(see :mod:`saikaku.events`), and the expected win probabilities are compared.
The actual result plays no part.

Bunts and steals start from their observed outcomes. An intentional walk needs
no data, since the batter always takes first and only forced runners move.
Swinging away, a pinch hitter and a pitching change all start from the current
state and differ only in who bats or pitches.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable

from .abilities import AVERAGE, Ability, StatLine
from .events import LINEUP_DEPTH, EventTable, PairLookup
from .model import GameState, WinProbabilityModel
from .retrosheet import Play
from .runs import base_index, state_key

DEFAULT_TACTICS = Path(__file__).with_name("data") / "tactics.json"

#: Fewer observations than this and an estimate is reported as unavailable.
MIN_SAMPLES = 50

TACTIC_NAMES = {
    "swing": "通常打撃",
    "bunt": "送りバント",
    "steal2": "二盗",
    "steal3": "三盗",
    "stay": "自重",
    "ibb": "敬遠",
    "pinch": "代打",
    "keep_batter": "そのまま",
    "relief": "継投",
    "keep_pitcher": "続投",
}

#: Tactics whose starting outcomes come from data.
ESTIMATED = ("bunt", "steal2", "steal3")
STEALS = ("steal2", "steal3")
#: The bunts, among ``bunt``, on which the batter reached base or scored.
BUNT_SAFE = "bunt_safe"


def _always(outs: int, bases: int) -> bool:
    return True


@dataclass(frozen=True)
class DecisionType:
    chosen: str
    alternative: str
    #: The side that made the call; its perspective sets the sign of the score.
    by_offense: bool
    #: Whether the call makes sense from a base-out state at all.
    applies: Callable[[int, int], bool] = _always
    #: Whether the chosen tactic uses up the current batter's plate appearance.
    ends_plate_appearance: bool = False


DECISION_TYPES = {
    "送りバント": DecisionType(
        "bunt", "swing", True, lambda outs, bases: outs < 2 and bases != 0, True
    ),
    "二盗": DecisionType("steal2", "stay", True, lambda outs, bases: bases & 0b011 == 0b001),
    "三盗": DecisionType("steal3", "stay", True, lambda outs, bases: bases & 0b110 == 0b010),
    "敬遠": DecisionType("ibb", "swing", False, ends_plate_appearance=True),
    "代打": DecisionType("pinch", "keep_batter", True),
    "継投": DecisionType("relief", "keep_pitcher", False),
}


@dataclass(frozen=True)
class PitcherChange:
    """A pinch hitter for the team's own pitcher means a new pitcher next inning."""

    staying: Ability
    #: Batters the pitcher being hit for has faced this game, if known.
    staying_faced: int | None
    replacement: Ability


@dataclass(frozen=True)
class Matchup:
    """Who is involved: the order from the current batter on, and the pitchers."""

    lineup: tuple[Ability, ...] = ()
    pitcher: Ability = AVERAGE
    pinch_hitter: Ability | None = None
    reliever: Ability | None = None
    #: Head-to-head records as (batter, pitcher, record), matched by identity.
    head_to_head: tuple[tuple[Ability, Ability, StatLine], ...] = ()
    #: Batters the pitcher on the mound has faced this game before this
    #: moment. None leaves fatigue out; a reliever always starts fresh.
    pitcher_faced: int | None = None
    #: Odds multiplier for a steal succeeding (see TacticTable.steal_odds).
    steal_odds: float = 1.0
    #: Set when the batter being hit for is the team's pitcher.
    pitcher_change: PitcherChange | None = None
    #: Odds multiplier for a bunting batter reaching base (TacticTable.bunt_odds).
    bunt_odds: float = 1.0

    def pair_lookup(self, events: EventTable) -> PairLookup | None:
        if not self.head_to_head:
            return None
        factors = {
            (id(batter), id(pitcher)): events.pair_factors(batter, pitcher, record)
            for batter, pitcher, record in self.head_to_head
        }
        return lambda batter, pitcher: factors.get((id(batter), id(pitcher)))

    def batters(self, start: int = 0) -> tuple[Ability, ...]:
        """Batters ``start`` .. ``LINEUP_DEPTH - 1``, unknown ones league average."""

        padded = tuple(self.lineup) + (AVERAGE,) * LINEUP_DEPTH
        return padded[start:LINEUP_DEPTH]


class InsufficientData(LookupError):
    """Raised when a tactic was seldom tried from a state to estimate it."""


Outcome = tuple[int, int, int, float]  # outs, bases, runs, probability


@dataclass(frozen=True)
class TacticTable:
    """Observed outcome counts per tactic and base-out state."""

    counts: dict[str, dict[tuple[int, int], Counter[tuple[int, int, int]]]]
    source: str = ""
    #: Pseudo attempts at the league rate that regress a runner's steal record,
    #: measured by predicting the final season from the earlier ones.
    runner_pseudo: float = 20.0
    #: How a batter's speed moves his chance of reaching on a bunt:
    #: (slope on the log of his speed relative to the league, pseudo
    #: opportunities at the league rate). None leaves bunts unadjusted.
    bunt_speed: tuple[float, float] | None = None

    @classmethod
    def from_plays(cls, plays: Iterable[Play], source: str = "") -> "TacticTable":
        counts: dict[str, dict[tuple[int, int], Counter]] = {
            name: {} for name in (*ESTIMATED, BUNT_SAFE)
        }
        runners: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
        speed = SpeedRecords()
        for play in plays:
            speed.add(play)
            tactic = classify(play)
            if tactic not in ESTIMATED:
                continue
            t = play.transition
            bases_post = 0 if t.outs_post == 3 else t.bases_post
            end = (t.outs_post, bases_post, t.runs)
            counts[tactic].setdefault((t.outs_pre, t.bases_pre), Counter())[end] += 1
            if tactic == "bunt" and play.batter_safe:
                counts[BUNT_SAFE].setdefault((t.outs_pre, t.bases_pre), Counter())[end] += 1
            if tactic in STEALS and play.runner:
                record = runners[(play.season, play.runner)]
                record[0 if t.outs_post == t.outs_pre else 1] += 1
        return cls(counts, source, measure_runner_pseudo(runners), speed.measure_bunts())

    def samples(self, tactic: str, outs: int, bases: int) -> int:
        if tactic not in self.counts:
            return 0
        return sum(self.counts[tactic].get((outs, bases), Counter()).values())

    def steal_success(self) -> float:
        """The share of steal attempts in the data that ended without an out."""

        safe = caught = 0
        for tactic in STEALS:
            for (outs, _), counter in self.counts.get(tactic, {}).items():
                for (o, _, _), n in counter.items():
                    if o == outs:
                        safe += n
                    else:
                        caught += n
        return safe / (safe + caught) if safe + caught else 0.0

    def steal_odds(
        self, league: tuple[int, int] | None = None, runner: tuple[int, int] | None = None
    ) -> float:
        """Multiplier on the odds of a steal succeeding, relative to the data.

        ``league`` and ``runner`` are (stolen bases, caught stealing). The
        runner's record is regressed to the league rate with
        :attr:`runner_pseudo` attempts; with neither, nothing changes.
        """

        base = self.steal_success()
        if not 0 < base < 1:
            return 1.0
        rate = base
        if league and sum(league) > 0:
            rate = league[0] / sum(league)
        if runner and sum(runner) > 0:
            rate = (runner[0] + self.runner_pseudo * rate) / (sum(runner) + self.runner_pseudo)
        rate = min(max(rate, 0.01), 0.99)
        return (rate / (1 - rate)) / (base / (1 - base))

    def bunt_odds(
        self, batter: tuple[int, int] | None, league: tuple[int, int] | None
    ) -> float:
        """Multiplier on the odds of a bunting batter reaching base.

        ``batter`` and ``league`` are (steal attempts, times on first by a
        single, walk or hit by pitch). The batter's rate is regressed toward
        the league's and compared with it; without both, nothing changes.
        """

        if self.bunt_speed is None or not batter or not league or min(league) <= 0:
            return 1.0
        slope, pseudo = self.bunt_speed
        rate = league[0] / league[1]
        own = (batter[0] + pseudo * rate) / (batter[1] + pseudo)
        return math.exp(slope * math.log(own / rate))

    def outcomes(
        self,
        tactic: str,
        outs: int,
        bases: int,
        steal_odds: float = 1.0,
        bunt_odds: float = 1.0,
    ) -> list[Outcome]:
        if tactic == "stay":
            return [(outs, bases, 0, 1.0)]
        if tactic == "ibb":
            return [intentional_walk(outs, bases)]
        counter = self.counts[tactic].get((outs, bases), Counter())
        total = sum(counter.values())
        if total < MIN_SAMPLES:
            raise InsufficientData(
                f"{TACTIC_NAMES[tactic]} from {state_key(outs, bases)}: {total} samples"
            )
        weights = {
            end: n * (steal_odds if tactic in STEALS and end[0] == outs else 1.0)
            for end, n in counter.items()
        }
        if tactic == "bunt" and bunt_odds != 1.0:
            safe = self.counts.get(BUNT_SAFE, {}).get((outs, bases), Counter())
            weights = {
                end: n + safe[end] * (bunt_odds - 1.0) for end, n in counter.items()
            }
        weight = sum(weights.values())
        return sorted(
            ((o, b, r, w / weight) for (o, b, r), w in weights.items()),
            key=lambda outcome: -outcome[3],
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "source": self.source,
                "runner_pseudo": self.runner_pseudo,
                "bunt_speed": self.bunt_speed,
                "tactics": {
                    tactic: {
                        state_key(*state): [[o, b, r, n] for (o, b, r), n in sorted(c.items())]
                        for state, c in sorted(by_state.items())
                    }
                    for tactic, by_state in self.counts.items()
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, text: str) -> "TacticTable":
        raw = json.loads(text)
        counts = {}
        for tactic, by_state in raw["tactics"].items():
            counts[tactic] = {}
            for key, rows in by_state.items():
                outs, mask = key.split("-")
                state = (int(outs), base_index(tuple(char == "1" for char in mask)))
                counts[tactic][state] = Counter({(o, b, r): n for o, b, r, n in rows})
        speed = raw.get("bunt_speed")
        return cls(
            counts, raw.get("source", ""), raw.get("runner_pseudo", 20.0),
            tuple(speed) if speed else None,
        )

    @classmethod
    def load(cls, path: str | Path = DEFAULT_TACTICS) -> "TacticTable":
        return cls.from_json(Path(path).read_text(encoding="utf-8"))


def classify(play: Play) -> str | None:
    """Name the tactic a play represents, or None if it isolates no choice."""

    if play.steal_target == 2:
        return "steal2"
    if play.steal_target == 3:
        return "steal3"
    if not play.plate_appearance or play.intentional_walk:
        return None
    return "bunt" if play.bunt_attempt else "swing"


def intentional_walk(outs: int, bases: int) -> Outcome:
    """The batter takes first; each runner moves only if forced."""

    first, second, third = bases & 1, bases >> 1 & 1, bases >> 2 & 1
    runs = 0
    if first:
        if second:
            if third:
                runs = 1
            third = 1
        second = 1
    return (outs, 1 | second << 1 | third << 2, runs, 1.0)


def after(state: GameState, outs: int, bases: int, runs: int) -> GameState:
    runners = (bool(bases & 1), bool(bases & 2), bool(bases & 4))
    moved = replace(state, outs=outs, runners=runners)
    if state.batting_team_is_home:
        return replace(moved, home_score=state.home_score + runs)
    return replace(moved, away_score=state.away_score + runs)


def expected_probability(
    model: WinProbabilityModel,
    state: GameState,
    start: list[Outcome],
    events: EventTable,
    lineup: tuple[Ability, ...],
    pitcher: Ability,
    pairs: PairLookup | None = None,
    batters_faced: int | None = None,
) -> float:
    """The batting team's win probability after ``start`` and then ``lineup``."""

    total = 0.0
    for o, b, r, p in start:
        if o == 3:
            total += p * model.probability(after(state, o, b, r))
            continue
        for (o2, b2, r2), q in events.forward(
            o, b, lineup, pitcher, pairs, batters_faced
        ).items():
            total += p * q * model.probability(after(state, o2, b2, r + r2))
    return total


@dataclass(frozen=True)
class Evaluation:
    decision_type: str
    chosen: str
    alternative: str
    #: Win probabilities from the deciding team's side, 0-1.
    chosen_probability: float
    alternative_probability: float
    chosen_samples: int
    alternative_samples: int
    #: Part of the chosen side's probability that comes from changing pitchers
    #: next inning (pinch hitting for the pitcher), in points.
    pitching_change: float = 0.0

    @property
    def value(self) -> float:
        """Chosen minus alternative, in percentage points."""

        return (self.chosen_probability - self.alternative_probability) * 100


def evaluate(
    decision_type: str,
    state: GameState,
    model: WinProbabilityModel,
    table: TacticTable,
    events: EventTable,
    matchup: Matchup = Matchup(),
) -> Evaluation:
    kind = DECISION_TYPES[decision_type]
    bases = base_index(state.runners)
    if state.outs > 2 or not kind.applies(state.outs, bases):
        raise ValueError(f"{decision_type} is not possible from {state_key(state.outs, bases)}")
    if kind.chosen == "pinch" and matchup.pinch_hitter is None:
        raise ValueError("代打の評価には代打の打者の能力が必要です")
    if kind.chosen == "relief" and matchup.reliever is None:
        raise ValueError("継投の評価には交代する投手の能力が必要です")

    stay = [(state.outs, bases, 0, 1.0)]
    current = matchup.batters()
    if kind.chosen == "pinch":
        chosen_lineup = (matchup.pinch_hitter,) + current[1:]
    elif kind.ends_plate_appearance:
        chosen_lineup = matchup.batters(1)
    else:
        chosen_lineup = current
    chosen_pitcher = matchup.reliever if kind.chosen == "relief" else matchup.pitcher
    if kind.chosen in ESTIMATED or kind.chosen == "ibb":
        chosen_start = table.outcomes(
            kind.chosen, state.outs, bases, matchup.steal_odds, matchup.bunt_odds
        )
    else:
        chosen_start = stay

    def side(probability: float) -> float:
        return probability if kind.by_offense else 1.0 - probability

    pairs = matchup.pair_lookup(events)
    faced = matchup.pitcher_faced
    if kind.chosen == "relief":
        chosen_faced = None if faced is None else 0
    elif faced is not None and kind.ends_plate_appearance:
        chosen_faced = faced + 1
    else:
        chosen_faced = faced
    chosen = expected_probability(
        model, state, chosen_start, events, chosen_lineup, chosen_pitcher, pairs, chosen_faced
    )
    alternative = expected_probability(
        model, state, stay, events, current, matchup.pitcher, pairs, faced
    )
    change = 0.0
    if kind.chosen == "pinch" and matchup.pitcher_change is not None:
        change = next_inning_pitching_gain(model, state, events, matchup.pitcher_change)
        chosen += change
    return Evaluation(
        decision_type=decision_type,
        chosen=kind.chosen,
        alternative=kind.alternative,
        chosen_probability=side(chosen),
        alternative_probability=side(alternative),
        chosen_samples=table.samples(kind.chosen, state.outs, bases),
        alternative_samples=events.samples(state.outs, bases),
        pitching_change=change * 100,
    )


def next_inning_pitching_gain(
    model: WinProbabilityModel, state: GameState, events: EventTable, change: PitcherChange
) -> float:
    """What a fresh pitcher next half inning is worth over keeping the current one.

    Measured for the team now batting, at the start of the next half inning
    with the score as it stands; the opponent's batters there are unknown and
    taken as league average. Positive when the replacement is the better bet,
    for instance against a starter going through the order a third time.
    """

    next_half = state.next_half_inning()
    start = [(0, 0, 0, 1.0)]
    batters = (AVERAGE,) * LINEUP_DEPTH
    fresh = None if change.staying_faced is None else 0
    opponent_keep = expected_probability(
        model, next_half, start, events, batters, change.staying, None, change.staying_faced
    )
    opponent_new = expected_probability(
        model, next_half, start, events, batters, change.replacement, None, fresh
    )
    return opponent_keep - opponent_new


def measure_runner_pseudo(runners: dict[tuple[str, str], list[int]]) -> float:
    """Pseudo attempts that make earlier seasons best predict the last one.

    ``runners`` maps (season, runner) to [safe, caught]. Each runner's earlier
    record, regressed toward the earlier league rate with k attempts, predicts
    his steals in the held-out season; the k with the lowest log loss wins.
    """

    seasons = sorted({season for season, _ in runners})
    if len(seasons) < 2:
        return 20.0
    test_season = seasons[-1]
    earlier: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    later: dict[str, list[int]] = {}
    for (season, runner), (safe, caught) in runners.items():
        if season == test_season:
            later[runner] = [safe, caught]
        else:
            earlier[runner][0] += safe
            earlier[runner][1] += caught
    safe_all = sum(s for s, _ in earlier.values())
    league = safe_all / max(sum(s + c for s, c in earlier.values()), 1)
    cases = [(earlier[r], later[r]) for r in later if r in earlier]

    def loss(k: float) -> float:
        total = 0.0
        for (s0, c0), (s1, c1) in cases:
            q = (s0 + k * league) / (s0 + c0 + k)
            q = min(max(q, 1e-9), 1 - 1e-9)
            total -= s1 * math.log(q) + c1 * math.log(1 - q)
        return total

    candidates = [2 ** (i / 4) for i in range(0, 41)]  # 1 .. 1024
    return min(candidates, key=loss)


class SpeedRecords:
    """What the data says about speed: steal attempts per time on first.

    A batter's steal attempts per single, walk or hit by pitch stands for his
    speed. Bunts are kept with the batter's season and whether he reached.
    """

    def __init__(self) -> None:
        self.attempts: Counter[tuple[str, str]] = Counter()
        self.chances: Counter[tuple[str, str]] = Counter()
        self.bunts: list[tuple[str, str, tuple[int, int], bool]] = []

    def add(self, play: Play) -> None:
        for runner in play.stealers:
            self.attempts[(play.season, runner)] += 1
        if play.event in ("1B", "BB") and play.batter:
            self.chances[(play.season, play.batter)] += 1
        t = play.transition
        if play.bunt_attempt and play.batter and t.outs_pre < 2 and t.bases_pre:
            self.bunts.append(
                (play.season, play.batter, (t.outs_pre, t.bases_pre), play.batter_safe)
            )

    def speed(self, seasons: set[str], pseudo: float) -> Callable[[str], float]:
        """log(player's regressed rate / league rate), from the given seasons."""

        attempts: Counter[str] = Counter()
        chances: Counter[str] = Counter()
        for (season, player), n in self.attempts.items():
            if season in seasons:
                attempts[player] += n
        for (season, player), n in self.chances.items():
            if season in seasons:
                chances[player] += n
        league = sum(attempts.values()) / max(sum(chances.values()), 1)
        if league <= 0:
            return lambda player: 0.0
        return lambda player: math.log(
            (attempts[player] + pseudo * league) / (chances[player] + pseudo) / league
        )

    def measure_bunts(self) -> tuple[float, float] | None:
        """Fit how speed moves a bunter's chance of reaching, out of sample.

        Each season's bunts after the first are predicted from the batter's
        speed in the seasons before it, with the reach rate per base-out state
        held fixed; the slope and the regression that predict best win.
        """

        seasons = sorted({season for season, *_ in self.bunts})
        if len(seasons) < 2:
            return None
        states: dict[tuple[int, int], list[int]] = defaultdict(lambda: [0, 0])
        for _, _, state, safe in self.bunts:
            states[state][0] += 1
            states[state][1] += safe
        overall = sum(s for _, s in states.values()) / len(self.bunts)
        base = {k: (s + 10 * overall) / (n + 10) for k, (n, s) in states.items()}

        best: tuple[float, float, float] | None = None
        for pseudo in (2 ** (i / 2) for i in range(0, 13)):  # 1 .. 64
            speeds = {
                s: self.speed(set(seasons[:i]), pseudo) for i, s in enumerate(seasons) if i
            }
            cases = [
                (base[state], speeds[season](batter), safe)
                for season, batter, state, safe in self.bunts
                if season in speeds
            ]
            for slope in (i / 40 for i in range(0, 41)):  # 0 .. 1
                total = 0.0
                for p0, z, safe in cases:
                    odds = p0 / (1 - p0) * math.exp(slope * z)
                    p = odds / (1 + odds)
                    total += math.log(p if safe else 1 - p)
                if best is None or total > best[0]:
                    best = (total, slope, pseudo)
        if best is None or best[1] == 0:
            return None
        return best[1], best[2]
