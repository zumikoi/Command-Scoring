"""Plate-appearance outcomes by base-out state, adjusted for who is batting.

Each outcome (strikeout, walk, single and so on) has its own distribution of
next base-out states, estimated from play-by-play. The league's mix of outcomes
in a state is then reweighted for the batter and pitcher, and the result is
pushed forward through the next few batters in the order, and then through
league-average batters against the same pitcher until the half inning ends:
whoever is on the mound pitches the rest of the inning. From the next half
inning on, the league-average win-probability model takes over.

Only plate appearances are modelled here. Steals, wild pitches and balks
between pitches are left out, which slightly understates scoring in the
lookahead; every option of a decision shares that, so comparisons hold.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

from .abilities import (
    AVERAGE,
    EVENTS,
    Ability,
    StatLine,
    batter_ability,
    head_to_head_factors,
    matchup,
    pitcher_ability,
    platoon_side,
)
from .retrosheet import Play
from .runs import base_index, state_key

DEFAULT_EVENTS = Path(__file__).with_name("data") / "events.json"

#: How many named batters a decision is followed through; after them the
#: half inning is finished with league-average batters.
LINEUP_DEPTH = 3
#: The rest of the half inning stops once this little probability is left.
UNFINISHED = 1e-9
#: And after this many further batters at most.
MAX_EXTRA_BATTERS = 30

#: Player-seasons below these are too noisy to place in a profile band.
PROFILE_MIN_BATTER_PA = 300
PROFILE_MIN_PITCHER_PA = 250

#: wOBA-style run weights, used only to rank players into profile bands.
_RANK_WEIGHTS = {"BB": 0.69, "1B": 0.89, "2B": 1.27, "3B": 1.62, "HR": 2.10}

#: (lower percentile, upper percentile, batter label, pitcher label), best first.
PROFILE_BANDS = (
    (0.0, 0.1, "強打者（上位10%）", "エース級（上位10%）"),
    (0.1, 0.3, "好打者（上位10〜30%）", "好投手（上位10〜30%）"),
    (0.3, 0.7, "平均的なレギュラー", "平均的な投手"),
    (0.7, 0.9, "やや非力（下位10〜30%）", "やや不安（下位10〜30%）"),
    (0.9, 1.0, "非力（下位10%）", "不安定（下位10%）"),
)

#: Pseudo plate appearances used when the data shows no head-to-head effect.
NO_SIGNAL_PSEUDO = 1_000_000

State = tuple[int, int]
End = tuple[int, int, int]  # outs, bases, runs
#: Looks up head-to-head multipliers for a batter and pitcher, if any.
PairLookup = Callable[[Ability, Ability], Mapping[str, float] | None]

#: Batters per trip through the order, and the last trip measured separately.
#: A fourth trip is folded into the third: the starters allowed one are those
#: pitching well that day, and that selection (fewer walks by 30%) swamped the
#: fatigue it was meant to measure.
ORDER_LENGTH = 9
MAX_TRIP = 3


def trip_through_order(batters_faced: int) -> int:
    """1 for the first nine batters a pitcher faces, 2 for the next nine, 3 after."""

    return min(batters_faced // ORDER_LENGTH + 1, MAX_TRIP)


@dataclass(frozen=True)
class EventTable:
    #: League outcome counts per base-out state.
    rates: dict[State, Counter[str]]
    #: Next-state counts per outcome and base-out state.
    transitions: dict[str, dict[State, Counter[End]]]
    league: dict[str, float]
    batter_profiles: tuple[Ability, ...] = ()
    pitcher_profiles: tuple[Ability, ...] = ()
    #: Per-outcome multipliers for "same" and "opposite" handedness.
    platoon: dict[str, dict[str, float]] = field(default_factory=dict)
    #: Pseudo plate appearances that regress a head-to-head record.
    h2h_pseudo: dict[str, float] = field(default_factory=dict)
    #: How the head-to-head pseudo counts were measured, for display.
    h2h_summary: dict = field(default_factory=dict)
    #: Per-outcome multipliers by trip through the order ("1".."4"), relative
    #: to what the pitcher's own season line predicts.
    fatigue: dict[str, dict[str, float]] = field(default_factory=dict)
    #: Pseudo plate appearances that regress a player's results earlier in the
    #: same game ("today's form"), for "batter" and "pitcher".
    form_pseudo: dict[str, dict[str, float]] = field(default_factory=dict)
    form_summary: dict = field(default_factory=dict)
    source: str = ""
    _cache: dict = field(default_factory=dict, compare=False, repr=False)

    @classmethod
    def from_plays(cls, plays: Iterable[Play], source: str = "") -> "EventTable":
        rates: dict[State, Counter[str]] = defaultdict(Counter)
        transitions: dict[str, dict[State, Counter[End]]] = {e: defaultdict(Counter) for e in EVENTS}
        batters: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
        pitchers: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
        sides: dict[str, Counter[str]] = defaultdict(Counter)
        pairs: dict[tuple[str, str, str, str], Counter[str]] = defaultdict(Counter)
        faced: Counter[tuple[str, str]] = Counter()
        by_trip: list[tuple[str, str, str, int, str | None, str, str]] = []
        for play in plays:
            if play.plate_appearance:
                key = (play.game, play.pitcher)
                trip = trip_through_order(faced[key])
                faced[key] += 1
                if play.event is not None:
                    side = platoon_side(play.bat_hand, play.pit_hand)
                    by_trip.append(
                        (play.season, play.batter, play.pitcher, trip, side, play.event, play.game)
                    )
            if play.event is None:
                continue
            t = play.transition
            start = (t.outs_pre, t.bases_pre)
            rates[start][play.event] += 1
            transitions[play.event][start][
                (t.outs_post, 0 if t.outs_post == 3 else t.bases_post, t.runs)
            ] += 1
            batters[(play.season, play.batter)][play.event] += 1
            pitchers[(play.season, play.pitcher)][play.event] += 1
            side = platoon_side(play.bat_hand, play.pit_hand)
            if side:
                sides[side][play.event] += 1
                pairs[(play.season, play.batter, play.pitcher, side)][play.event] += 1

        totals = Counter()
        for counter in rates.values():
            totals.update(counter)
        n = sum(totals.values())
        league = {e: totals[e] / n for e in EVENTS}
        platoon = {
            side: {e: counter[e] / sum(counter.values()) / league[e] for e in EVENTS}
            for side, counter in sides.items()
        }
        h2h_pseudo, h2h_summary = measure_head_to_head(pairs)
        fatigue = measure_fatigue(by_trip, batters, pitchers, league, platoon)
        form_pseudo, form_summary = measure_form(by_trip, batters, pitchers, league, platoon, fatigue)
        return cls(
            rates={s: Counter(c) for s, c in rates.items()},
            transitions={e: {s: Counter(c) for s, c in by.items()} for e, by in transitions.items()},
            league=league,
            batter_profiles=_profiles(batters.values(), league, batting=True),
            pitcher_profiles=_profiles(pitchers.values(), league, batting=False),
            platoon=platoon,
            h2h_pseudo=h2h_pseudo,
            h2h_summary=h2h_summary,
            fatigue=fatigue,
            form_pseudo=form_pseudo,
            form_summary=form_summary,
            source=source,
        )

    def samples(self, outs: int, bases: int) -> int:
        return sum(self.rates.get((outs, bases), Counter()).values())

    def pair_expectation(self, batter: Ability, pitcher: Ability) -> dict[str, float]:
        """What the two players' abilities predict for each other, any state."""

        return matchup(self.league, batter, pitcher, self.platoon)

    def pair_factors(self, batter: Ability, pitcher: Ability, record: StatLine) -> dict[str, float]:
        """Head-to-head multipliers for a record between these two players."""

        return head_to_head_factors(
            record, self.pair_expectation(batter, pitcher), self.h2h_pseudo
        )

    def pa_outcomes(
        self,
        outs: int,
        bases: int,
        batter: Ability = AVERAGE,
        pitcher: Ability = AVERAGE,
        pair: Mapping[str, float] | None = None,
    ) -> dict[End, float]:
        """Next-state distribution of one plate appearance."""

        key = (outs, bases, id(batter), id(pitcher), id(pair))
        cached = self._cache.get(key)
        if cached is not None:
            return cached[0]
        counts = self.rates.get((outs, bases))
        if not counts:
            raise LookupError(f"no plate appearances observed from {state_key(outs, bases)}")
        total = sum(counts.values())
        probabilities = matchup(
            {e: counts[e] / total for e in EVENTS}, batter, pitcher, self.platoon, pair
        )
        result: dict[End, float] = defaultdict(float)
        covered = 0.0
        for event, p in probabilities.items():
            ends = self.transitions[event].get((outs, bases))
            if not ends or p == 0.0:
                continue
            covered += p
            n = sum(ends.values())
            for end, count in ends.items():
                result[end] += p * count / n
        result = {end: p / covered for end, p in result.items()}
        self._cache[key] = (result, batter, pitcher, pair)  # keep keys alive for id()
        return result

    def _multipliers(
        self, pair: Mapping[str, float] | None, batters_faced: int | None
    ) -> Mapping[str, float] | None:
        """Head-to-head and fatigue multipliers combined, one object per combination."""

        trip = None if batters_faced is None else str(trip_through_order(batters_faced))
        tired = self.fatigue.get(trip) if trip else None
        if tired is None:
            return pair
        key = ("multipliers", id(pair), trip)
        cached = self._cache.get(key)
        if cached is None:
            combined = {e: (pair or {}).get(e, 1.0) * tired.get(e, 1.0) for e in EVENTS}
            cached = self._cache[key] = (combined, pair)
        return cached[0]

    def forward(
        self,
        outs: int,
        bases: int,
        lineup: Sequence[Ability],
        pitcher: Ability = AVERAGE,
        pairs: PairLookup | None = None,
        batters_faced: int | None = None,
        finish_inning: bool = False,
    ) -> dict[End, float]:
        """Distribution of (outs, bases, runs) after the given batters have batted.

        The half inning may end before the lineup is used up; a third out is
        absorbing. ``batters_faced`` is how many batters the pitcher has faced
        this game before the first of these; when known, each plate appearance
        is adjusted for the pitcher's trip through the order. With
        ``finish_inning``, league-average batters follow the lineup until the
        half inning is over.
        """

        current: dict[End, float] = {(outs, bases, 0): 1.0}
        order = list(lineup)
        if finish_inning:
            order += [AVERAGE] * MAX_EXTRA_BATTERS
        for i, batter in enumerate(order):
            if i >= len(lineup) and sum(p for (o, _, _), p in current.items() if o < 3) < UNFINISHED:
                break
            pair = self._multipliers(
                pairs(batter, pitcher) if pairs else None,
                None if batters_faced is None else batters_faced + i,
            )
            following: dict[End, float] = defaultdict(float)
            for (o, b, r), p in current.items():
                if o == 3:
                    following[(o, b, r)] += p
                    continue
                for (o2, b2, r2), q in self.pa_outcomes(o, b, batter, pitcher, pair).items():
                    following[(o2, b2, r + r2)] += p * q
            current = following
        return dict(current)

    def to_json(self) -> str:
        return json.dumps(
            {
                "source": self.source,
                "league": self.league,
                "rates": {state_key(*s): dict(c) for s, c in sorted(self.rates.items())},
                "transitions": {
                    e: {
                        state_key(*s): [[o, b, r, n] for (o, b, r), n in sorted(c.items())]
                        for s, c in sorted(by.items())
                    }
                    for e, by in self.transitions.items()
                },
                "profiles": {
                    "batter": [{"label": a.label, "ratios": dict(a.ratios)} for a in self.batter_profiles],
                    "pitcher": [{"label": a.label, "ratios": dict(a.ratios)} for a in self.pitcher_profiles],
                },
                "platoon": self.platoon,
                "h2h_pseudo": self.h2h_pseudo,
                "h2h_summary": self.h2h_summary,
                "fatigue": self.fatigue,
                "form_pseudo": self.form_pseudo,
                "form_summary": self.form_summary,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, text: str) -> "EventTable":
        raw = json.loads(text)
        return cls(
            rates={_state(k): Counter(v) for k, v in raw["rates"].items()},
            transitions={
                e: {_state(k): Counter({(o, b, r): n for o, b, r, n in rows}) for k, rows in by.items()}
                for e, by in raw["transitions"].items()
            },
            league=raw["league"],
            batter_profiles=tuple(Ability(p["ratios"], p["label"]) for p in raw["profiles"]["batter"]),
            pitcher_profiles=tuple(Ability(p["ratios"], p["label"]) for p in raw["profiles"]["pitcher"]),
            platoon=raw.get("platoon", {}),
            h2h_pseudo=raw.get("h2h_pseudo", {}),
            h2h_summary=raw.get("h2h_summary", {}),
            fatigue=raw.get("fatigue", {}),
            form_pseudo=raw.get("form_pseudo", {}),
            form_summary=raw.get("form_summary", {}),
            source=raw.get("source", ""),
        )

    @classmethod
    def load(cls, path: str | Path = DEFAULT_EVENTS) -> "EventTable":
        return cls.from_json(Path(path).read_text(encoding="utf-8"))

    def profile(self, label: str, batting: bool) -> Ability:
        if label == AVERAGE.label:
            return AVERAGE
        for ability in self.batter_profiles if batting else self.pitcher_profiles:
            if ability.label == label:
                return ability
        raise KeyError(f"unknown profile: {label}")


def _state(key: str) -> State:
    outs, mask = key.split("-")
    return (int(outs), base_index(tuple(char == "1" for char in mask)))


def _line(counts: Mapping[str, int], batting: bool) -> StatLine:
    hits = counts["1B"] + counts["2B"] + counts["3B"] + counts["HR"]
    return StatLine(
        pa=sum(counts.values()),
        h=hits,
        hr=counts["HR"],
        bb=counts["BB"],
        hbp=0,
        so=counts["K"],
        doubles=counts["2B"] if batting else None,
        triples=counts["3B"] if batting else None,
    )


def _profiles(
    players: Iterable[Counter[str]], league: Mapping[str, float], batting: bool
) -> tuple[Ability, ...]:
    """Average the regressed abilities of player-seasons in each quality band."""

    minimum = PROFILE_MIN_BATTER_PA if batting else PROFILE_MIN_PITCHER_PA
    estimate = batter_ability if batting else pitcher_ability
    abilities = [
        estimate(_line(counts, batting), league)
        for counts in players
        if sum(counts.values()) >= minimum
    ]
    if not abilities:
        return ()

    def quality(ability: Ability) -> float:
        return sum(w * league[e] * ability.ratio(e) for e, w in _RANK_WEIGHTS.items())

    # Best first: high quality for batters, low quality allowed for pitchers.
    ranked = sorted(abilities, key=quality, reverse=batting)
    profiles = []
    for low, high, batter_label, pitcher_label in PROFILE_BANDS:
        band = ranked[int(low * len(ranked)) : max(int(high * len(ranked)), int(low * len(ranked)) + 1)]
        ratios = {e: sum(a.ratio(e) for a in band) / len(band) for e in EVENTS}
        profiles.append(Ability(ratios, batter_label if batting else pitcher_label))
    return tuple(profiles)


#: Outcome groups measured for head-to-head effects. Doubles and triples are
#: too rare to measure alone, so hits on balls in play are measured together.
H2H_GROUPS = {"K": ("K",), "BB": ("BB",), "HR": ("HR",), "H": ("1B", "2B", "3B")}


def measure_head_to_head(
    pairs: Mapping[tuple[str, str, str, str], Counter[str]],
) -> tuple[dict[str, float], dict]:
    """Find how far a batter-pitcher record should move a prediction.

    The latest season is held out. For every pair that met both before and in
    it, the earlier seasons give the expectation (both players' abilities and
    the platoon effect) and the pair's own earlier record. The pseudo plate
    appearances that best predict the held-out plate appearances, by log loss,
    are the answer. If no amount of the record beats ignoring it, there is no
    head-to-head effect to use.
    """

    seasons = sorted({season for season, *_ in pairs})
    no_signal = {e: float(NO_SIGNAL_PSEUDO) for e in EVENTS}
    if len(seasons) < 2:
        return no_signal, {"note": "対戦成績の効きを測るには2シーズン以上が必要"}
    test_season = seasons[-1]

    train: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    test: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    batter_totals: dict[str, Counter[str]] = defaultdict(Counter)
    pitcher_totals: dict[str, Counter[str]] = defaultdict(Counter)
    side_totals: dict[str, Counter[str]] = defaultdict(Counter)
    for (season, batter, pitcher, side), counts in pairs.items():
        if season == test_season:
            test[(batter, pitcher, side)].update(counts)
            continue
        train[(batter, pitcher, side)].update(counts)
        batter_totals[batter].update(counts)
        pitcher_totals[pitcher].update(counts)
        side_totals[side].update(counts)

    totals = sum(side_totals.values(), Counter())
    n = sum(totals.values())
    league = {e: totals[e] / n for e in EVENTS}
    platoon = {
        side: {e: c[e] / sum(c.values()) / league[e] for e in EVENTS}
        for side, c in side_totals.items()
    }

    batter_cache: dict[str, Ability] = {}
    pitcher_cache: dict[str, Ability] = {}
    cases = []  # (expected rate, earlier count, earlier PA, held-out count, held-out PA) per group
    for key, held_out in test.items():
        earlier = train.get(key)
        if not earlier:
            continue
        batter, pitcher, side = key
        if batter not in batter_cache:
            batter_cache[batter] = batter_ability(_line(batter_totals[batter], True), league)
        if pitcher not in pitcher_cache:
            pitcher_cache[pitcher] = pitcher_ability(_line(pitcher_totals[pitcher], False), league)
        expected = matchup(
            league, batter_cache[batter], pitcher_cache[pitcher], head_to_head=platoon.get(side)
        )
        m, t_n = sum(earlier.values()), sum(held_out.values())
        cases.append({
            group: (
                sum(expected[e] for e in events),
                sum(earlier[e] for e in events),
                m,
                sum(held_out[e] for e in events),
                t_n,
            )
            for group, events in H2H_GROUPS.items()
        })

    def loss(group: str, k: float | None) -> float:
        total = 0.0
        for case in cases:
            mu, x, m, y, t_n = case[group]
            q = mu if k is None else (x + k * mu) / (m + k)
            q = min(max(q, 1e-9), 1 - 1e-9)
            total -= y * math.log(q) + (t_n - y) * math.log(1 - q)
        return total

    pseudo: dict[str, float] = {}
    gains: dict[str, float] = {}
    for group, events in H2H_GROUPS.items():
        baseline = loss(group, None)
        # Golden-section search on log10(k) over 1 .. 1,000,000.
        low, high = 0.0, math.log10(NO_SIGNAL_PSEUDO)
        ratio = (math.sqrt(5) - 1) / 2
        a, b = high - ratio * (high - low), low + ratio * (high - low)
        fa, fb = loss(group, 10 ** a), loss(group, 10 ** b)
        for _ in range(40):
            if fa < fb:
                high, b, fb = b, a, fa
                a = high - ratio * (high - low)
                fa = loss(group, 10 ** a)
            else:
                low, a, fa = a, b, fb
                b = low + ratio * (high - low)
                fb = loss(group, 10 ** b)
        best = 10 ** ((low + high) / 2)
        best_loss = loss(group, best)
        if best_loss >= baseline:
            best, best_loss = float(NO_SIGNAL_PSEUDO), baseline
        for e in events:
            pseudo[e] = best
        gains[group] = baseline - best_loss
    pseudo["OUT"] = float(NO_SIGNAL_PSEUDO)  # derived, never regressed directly

    summary = {
        "held_out_season": test_season,
        "pairs": len(cases),
        "held_out_pa": sum(case["K"][4] for case in cases),
        "log_loss_gain": gains,
    }
    return pseudo, summary


def measure_fatigue(
    plays: Iterable[tuple[str, str, str, int, str | None, str]],
    batters: Mapping[tuple[str, str], Counter[str]],
    pitchers: Mapping[tuple[str, str], Counter[str]],
    league: Mapping[str, float],
    platoon: Mapping[str, Mapping[str, float]],
) -> dict[str, dict[str, float]]:
    """How each outcome shifts with the pitcher's trip through the order.

    Every plate appearance is compared with what the batter's and pitcher's
    season lines (and their hands) predict for each other. The ratio of what
    happened to what was predicted, per trip, is the multiplier: a pitcher's
    own quality is already in the prediction, so the ratio isolates the trip.
    """

    batter_cache: dict[tuple[str, str], Ability] = {}
    pitcher_cache: dict[tuple[str, str], Ability] = {}
    observed: dict[int, Counter[str]] = defaultdict(Counter)
    expected: dict[int, Counter[str]] = defaultdict(Counter)
    for season, batter, pitcher, trip, side, event, *_ in plays:
        b_key, p_key = (season, batter), (season, pitcher)
        try:
            if b_key not in batter_cache:
                batter_cache[b_key] = batter_ability(_line(batters[b_key], True), league)
            if p_key not in pitcher_cache:
                pitcher_cache[p_key] = pitcher_ability(_line(pitchers[p_key], False), league)
        except ValueError:
            continue  # a line that cannot be estimated (only in degenerate leagues)
        rates = matchup(
            league, batter_cache[b_key], pitcher_cache[p_key],
            head_to_head=platoon.get(side) if side else None,
        )
        observed[trip][event] += 1
        for e in EVENTS:
            expected[trip][e] += rates[e]
    return {
        str(trip): {e: observed[trip][e] / expected[trip][e] for e in EVENTS if expected[trip][e]}
        for trip in sorted(observed)
    }


#: Candidate pseudo plate appearances for today's form; the last means none.
_FORM_GRID = (5, 10, 20, 40, 80, 160, 320, 640, 1280, 2560, NO_SIGNAL_PSEUDO)


def measure_form(
    plays: list[tuple[str, str, str, int, str | None, str, str]],
    batters: Mapping[tuple[str, str], Counter[str]],
    pitchers: Mapping[tuple[str, str], Counter[str]],
    league: Mapping[str, float],
    platoon: Mapping[str, Mapping[str, float]],
    fatigue: Mapping[str, Mapping[str, float]],
) -> tuple[dict[str, dict[str, float]], dict]:
    """How far a player's earlier plate appearances today should move the next one.

    Every plate appearance is predicted from the two players' season lines,
    their hands and the pitcher's trip through the order. The batter's (and
    separately the pitcher's) earlier results in the same game are then mixed
    in with k pseudo plate appearances at that prediction, and the k with the
    lowest log loss over the season is kept. A k at the top of the grid means
    earlier results today say nothing the season line did not.
    """

    batter_cache: dict[tuple[str, str], Ability] = {}
    pitcher_cache: dict[tuple[str, str], Ability] = {}
    loss = {role: {g: [0.0] * len(_FORM_GRID) for g in H2H_GROUPS} for role in ("batter", "pitcher")}
    seen = {"batter": defaultdict(lambda: [0, Counter()]), "pitcher": defaultdict(lambda: [0, Counter()])}
    group_of = {e: g for g, events in H2H_GROUPS.items() for e in events}
    counted = 0
    for season, batter, pitcher, trip, side, event, game in plays:
        b_key, p_key = (season, batter), (season, pitcher)
        try:
            if b_key not in batter_cache:
                batter_cache[b_key] = batter_ability(_line(batters[b_key], True), league)
            if p_key not in pitcher_cache:
                pitcher_cache[p_key] = pitcher_ability(_line(pitchers[p_key], False), league)
        except ValueError:
            continue
        extra = {e: (platoon.get(side, {}) if side else {}).get(e, 1.0)
                 * fatigue.get(str(trip), {}).get(e, 1.0) for e in EVENTS}
        rates = matchup(league, batter_cache[b_key], pitcher_cache[p_key], head_to_head=extra)
        outcome = group_of.get(event)
        counted += 1
        for role, key in (("batter", (game, batter)), ("pitcher", (game, pitcher))):
            m, before = seen[role][key]
            if m:
                for group in H2H_GROUPS:
                    mu = sum(rates[e] for e in H2H_GROUPS[group])
                    x = before[group]
                    hit = outcome == group
                    row = loss[role][group]
                    for i, k in enumerate(_FORM_GRID):
                        q = (x + k * mu) / (m + k)
                        q = min(max(q, 1e-9), 1 - 1e-9)
                        row[i] -= math.log(q) if hit else math.log(1 - q)
            seen[role][key][0] += 1
            if outcome:
                seen[role][key][1][outcome] += 1

    pseudo: dict[str, dict[str, float]] = {}
    gains: dict[str, dict[str, float]] = {}
    for role in loss:
        pseudo[role], gains[role] = {}, {}
        for group, row in loss[role].items():
            best = min(range(len(_FORM_GRID)), key=row.__getitem__)
            for e in H2H_GROUPS[group]:
                pseudo[role][e] = float(_FORM_GRID[best])
            gains[role][group] = row[-1] - row[best]
        pseudo[role]["OUT"] = float(NO_SIGNAL_PSEUDO)
    return pseudo, {"plate_appearances": counted, "log_loss_gain": gains}
