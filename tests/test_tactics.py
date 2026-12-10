from collections import Counter

import pytest

from saikaku.abilities import AVERAGE, EVENTS, Ability
from saikaku.decisions import Decision, score_decision
from saikaku.model import GameState
from saikaku.retrosheet import Play
from saikaku.runs import Transition
from saikaku.tactics import (
    MIN_SAMPLES,
    InsufficientData,
    Matchup,
    TacticTable,
    classify,
    evaluate,
    intentional_walk,
)

TIED_SEVENTH = dict(inning=7, half="top", home_score=3, away_score=3)
SLUGGER = Ability({**{e: 1.0 for e in EVENTS}, "HR": 3.0, "BB": 1.5, "K": 0.8}, "slugger")
WEAK = Ability({**{e: 1.0 for e in EVENTS}, "HR": 0.2, "1B": 0.6, "2B": 0.5, "BB": 0.5, "K": 1.6}, "weak")
ACE = Ability({**{e: 1.0 for e in EVENTS}, "K": 1.6, "BB": 0.6, "HR": 0.5}, "ace")


def state(outs=0, runners=(True, False, False), **changes):
    return GameState(outs=outs, runners=runners, **{**TIED_SEVENTH, **changes})


def table_with(**rows) -> TacticTable:
    """Build a table from {tactic: {(outs, bases): {(o, b, r): n}}}."""

    counts = {name: {} for name in ("bunt", "steal2", "steal3")}
    for tactic, by_state in rows.items():
        counts[tactic] = {s: Counter(c) for s, c in by_state.items()}
    return TacticTable(counts)


SURE_BUNT = table_with(bunt={(0, 1): {(1, 2, 0): 100}, (0, 3): {(1, 6, 0): 100}})


@pytest.mark.parametrize(
    "play, expected",
    [
        (Play(Transition(0, 1, 1, 2, 0), plate_appearance=True, bunt_attempt=True), "bunt"),
        (Play(Transition(0, 1, 0, 3, 0), plate_appearance=True), "swing"),
        (Play(Transition(0, 1, 0, 3, 0), plate_appearance=True, intentional_walk=True), None),
        (Play(Transition(0, 1, 0, 2, 0), steal_target=2), "steal2"),
        (Play(Transition(0, 2, 0, 4, 0), steal_target=3), "steal3"),
        (Play(Transition(0, 1, 0, 2, 0)), None),
    ],
)
def test_classify(play, expected):
    assert classify(play) == expected


@pytest.mark.parametrize(
    "bases, expected_bases, runs",
    [
        (0b000, 0b001, 0),
        (0b001, 0b011, 0),
        (0b010, 0b011, 0),
        (0b100, 0b101, 0),
        (0b011, 0b111, 0),
        (0b111, 0b111, 1),
    ],
)
def test_intentional_walk_moves_only_forced_runners(bases, expected_bases, runs):
    assert intentional_walk(1, bases) == (1, expected_bases, runs, 1.0)


def test_sparse_states_are_not_estimated():
    table = table_with(bunt={(0, 1): {(1, 2, 0): MIN_SAMPLES - 1}})

    with pytest.raises(InsufficientData):
        table.outcomes("bunt", 0, 1)


def test_matchup_pads_the_order_with_average_batters():
    assert Matchup(lineup=(SLUGGER,)).batters() == (SLUGGER, AVERAGE, AVERAGE)
    assert Matchup(lineup=(SLUGGER,)).batters(1) == (AVERAGE, AVERAGE)


def test_bunting_looks_better_in_front_of_a_weak_batter(model, events):
    weak = evaluate("送りバント", state(), model, SURE_BUNT, events, Matchup((WEAK,)))
    strong = evaluate("送りバント", state(), model, SURE_BUNT, events, Matchup((SLUGGER,)))

    assert weak.value > strong.value


def test_bunting_looks_worse_against_a_weak_pitcher_than_an_ace(model, events):
    ace = evaluate("送りバント", state(), model, SURE_BUNT, events, Matchup(pitcher=ACE))
    average = evaluate("送りバント", state(), model, SURE_BUNT, events, Matchup())

    assert ace.value > average.value


def test_a_certain_steal_beats_staying_put(model, events):
    table = table_with(steal2={(0, 1): {(0, 2, 0): 100}})

    result = evaluate("二盗", state(), model, table, events)

    assert result.alternative == "stay"
    assert result.value > 0


def test_walking_the_slugger_to_face_a_weak_hitter_pays(model, events):
    second = state(outs=1, runners=(False, True, False))
    walk_slugger = evaluate("敬遠", second, model, table_with(), events, Matchup((SLUGGER, WEAK)))
    walk_weak = evaluate("敬遠", second, model, table_with(), events, Matchup((WEAK, SLUGGER)))

    assert walk_slugger.value > walk_weak.value
    assert walk_weak.value < 0


def test_pinch_hitting_a_better_batter_helps(model, events):
    result = evaluate(
        "代打", state(), model, table_with(), events, Matchup((WEAK,), pinch_hitter=SLUGGER)
    )

    assert result.value > 0


def test_bringing_in_an_ace_helps_the_fielding_team(model, events):
    result = evaluate("継投", state(), model, table_with(), events, Matchup(reliever=ACE))

    assert result.value > 0


def test_substitutions_need_the_new_player(model, events):
    with pytest.raises(ValueError, match="代打"):
        evaluate("代打", state(), model, table_with(), events)
    with pytest.raises(ValueError, match="継投"):
        evaluate("継投", state(), model, table_with(), events)


def test_impossible_calls_are_rejected(model, events):
    with pytest.raises(ValueError):
        evaluate("送りバント", state(runners=(False, False, False)), model, table_with(), events)
    with pytest.raises(ValueError):
        evaluate("二盗", state(runners=(True, True, False)), model, table_with(), events)


def test_result_is_reported_but_not_scored(model, events):
    good = Decision("中日", "g", "送りバント", "", state(), state(outs=1, runners=(False, True, False)))
    bad = Decision("中日", "g", "送りバント", "", state(), state(outs=2, runners=(False,) * 3))

    good_score = score_decision(good, model, SURE_BUNT, events)
    bad_score = score_decision(bad, model, SURE_BUNT, events)

    assert good_score.evaluation == bad_score.evaluation
    assert good_score.result_change > bad_score.result_change


def test_json_round_trip():
    table = table_with(bunt={(0, 1): {(1, 2, 0): 3, (2, 0, 0): 1}})

    restored = TacticTable.from_json(table.to_json())

    assert restored.counts["bunt"] == table.counts["bunt"]



def test_a_fresh_reliever_beats_a_tired_starter_of_the_same_quality(model, events):
    from dataclasses import replace

    tired = {**{e: 1.0 for e in EVENTS}, "HR": 1.5, "1B": 1.2}
    table = replace(events, fatigue={"1": {e: 1.0 for e in EVENTS}, "3": tired}, _cache={})
    starter, reliever = Ability(label="先発"), Ability(label="中継ぎ")

    late = evaluate("継投", state(), model, SURE_BUNT, table,
                    Matchup(pitcher=starter, reliever=reliever, pitcher_faced=20))
    unknown = evaluate("継投", state(), model, SURE_BUNT, table,
                       Matchup(pitcher=starter, reliever=reliever))

    assert late.value > 0.5
    assert unknown.value == pytest.approx(0.0)


STEAL_TABLE = table_with(steal2={(0, 1): {(0, 2, 0): 80, (1, 0, 0): 20}})


def test_steal_success_is_read_from_the_data():
    assert STEAL_TABLE.steal_success() == pytest.approx(0.8)


def test_steal_odds_match_the_league_and_regress_the_runner():
    assert STEAL_TABLE.steal_odds() == 1.0
    league = STEAL_TABLE.steal_odds((70, 30))
    assert league == pytest.approx((0.7 / 0.3) / 4.0)

    rows = STEAL_TABLE.outcomes("steal2", 0, 1, league)
    assert dict(((o, b), p) for o, b, _, p in rows)[(0, 2)] == pytest.approx(0.7)

    fast = STEAL_TABLE.steal_odds((70, 30), (19, 1))
    assert league < fast < (0.95 / 0.05) / 4.0


def test_slower_league_makes_a_steal_worth_less(model, events):
    mlb = evaluate("二盗", state(), model, STEAL_TABLE, events)
    npb = evaluate("二盗", state(), model, STEAL_TABLE, events,
                   Matchup(steal_odds=STEAL_TABLE.steal_odds((70, 30))))

    assert npb.value < mlb.value


def test_runner_pseudo_is_small_when_records_repeat_and_large_when_they_do_not():
    from saikaku.tactics import measure_runner_pseudo

    steady = {}
    noisy = {}
    import random
    rng = random.Random(3)
    for i in range(200):
        skill = 0.95 if i % 2 else 0.55
        for season in ("2023", "2024"):
            safe = sum(rng.random() < skill for _ in range(30))
            steady[(season, f"r{i}")] = [safe, 30 - safe]
            safe = sum(rng.random() < 0.75 for _ in range(30))
            noisy[(season, f"r{i}")] = [safe, 30 - safe]

    assert measure_runner_pseudo(steady) < 30
    assert measure_runner_pseudo(noisy) > 200



def test_pinch_hitting_for_a_tired_starter_gains_a_fresh_pitcher(model, events):
    from dataclasses import replace

    from saikaku.tactics import PitcherChange

    tired = {**{e: 1.0 for e in EVENTS}, "HR": 1.6, "1B": 1.2}
    table = replace(events, fatigue={"1": {e: 1.0 for e in EVENTS}, "3": tired, "4": tired}, _cache={})
    starter, reliever = Ability(label="先発"), Ability(label="中継ぎ")
    plain = Matchup((WEAK,), pinch_hitter=AVERAGE)
    tired_starter = replace(plain, pitcher_change=PitcherChange(starter, 24, reliever))
    ace_starter = replace(plain, pitcher_change=PitcherChange(ACE, 0, WEAK_PITCHER))

    base = evaluate("代打", state(), model, SURE_BUNT, table, plain)
    for_tired = evaluate("代打", state(), model, SURE_BUNT, table, tired_starter)
    for_ace = evaluate("代打", state(), model, SURE_BUNT, table, ace_starter)

    assert for_tired.pitching_change > 0
    assert for_tired.value > base.value
    assert for_ace.pitching_change < 0


WEAK_PITCHER = Ability({**{e: 1.0 for e in EVENTS}, "K": 0.6, "BB": 1.5, "HR": 1.6}, "weak pitcher")


SPEEDY = table_with(bunt={(0, 1): {(1, 2, 0): 60, (0, 3, 0): 40}})
SPEEDY.counts["bunt_safe"] = {(0, 1): Counter({(0, 3, 0): 40})}
SPEEDY = TacticTable(SPEEDY.counts, bunt_speed=(0.15, 2.0))


def test_bunt_odds_follow_the_batters_speed_against_the_league():
    league = (100, 1000)

    assert SPEEDY.bunt_odds(None, league) == 1.0
    assert SPEEDY.bunt_odds((10, 100), None) == 1.0
    assert SPEEDY.bunt_odds((10, 100), league) == pytest.approx(1.0)
    assert SPEEDY.bunt_odds((30, 100), league) > 1.1
    assert SPEEDY.bunt_odds((0, 150), league) < 0.6
    assert TacticTable(SPEEDY.counts).bunt_odds((30, 100), league) == 1.0


def test_a_fast_bunter_reaches_more_often_and_the_bunt_is_worth_more(model, events):
    safe = {o: TacticTable.outcomes(SPEEDY, "bunt", 0, 1, bunt_odds=o) for o in (0.5, 1.0, 2.0)}
    reach = {o: sum(p for out, _, _, p in rows if out == 0) for o, rows in safe.items()}

    assert reach[1.0] == pytest.approx(0.4)
    assert reach[2.0] == pytest.approx(80 / 140)
    assert reach[0.5] < reach[1.0] < reach[2.0]
    slow, fast = (
        evaluate("送りバント", state(), model, SPEEDY, events, Matchup(bunt_odds=o)).value
        for o in (0.5, 2.0)
    )
    assert fast > slow


def test_bunt_speed_survives_json():
    again = TacticTable.from_json(SPEEDY.to_json())

    assert again.bunt_speed == (0.15, 2.0)
    assert again.counts["bunt_safe"] == SPEEDY.counts["bunt_safe"]


def test_speed_measurement_finds_an_effect_only_when_there_is_one():
    import random

    from saikaku.tactics import SpeedRecords

    def records(effect: bool) -> SpeedRecords:
        rng = random.Random(5)
        speed = SpeedRecords()
        for i in range(300):
            fast = i % 2 == 0
            player = f"p{i}"
            for season in ("2023", "2024"):
                speed.chances[(season, player)] = 60
                speed.attempts[(season, player)] = 20 if fast else 1
                for _ in range(4):
                    p = (0.55 if fast else 0.15) if effect else 0.35
                    speed.bunts.append((season, player, (0, 1), rng.random() < p))
        return speed

    assert records(True).measure_bunts()[0] > 0.3
    found = records(False).measure_bunts()
    assert found is None or found[0] < 0.1


def _pitching_plays():
    """Two games: a reliever comes in mid-7th; one comes back for the 8th."""

    plays = []
    for game, back in (("G1", True), ("G2", False)):
        for inning, pitchers in ((7, ("sp", "rp")), (8, ("rp" if back else "cl",))):
            for pitcher in pitchers:
                plays.append(Play(Transition(0, 0, 1, 0, 0), plate_appearance=True,
                                  pitcher=pitcher, game=game, inning=inning, top=True))
    return plays


def test_comebacks_count_who_pitches_the_next_inning():
    from saikaku.tactics import PitchingRecords

    records = PitchingRecords()
    for play in _pitching_plays():
        records.add(play)

    found = records.comebacks()
    assert found["relief_mid"][7] == [2, 1]
    assert found["kept"][7] == [2, 1]
    assert 8 not in found["kept"]  # no 9th inning in the data


def test_a_better_reliever_is_worth_more_when_he_may_pitch_next_inning(model, events):
    comebacks = {"relief_mid": {7: [1000, 500]}, "relief_start": {7: [1000, 200]},
                 "kept": {7: [1000, 300]}}
    table = TacticTable(SURE_BUNT.counts, comebacks=comebacks)
    matchup = Matchup(reliever=ACE)

    with_next = evaluate("継投", state(), model, table, events, matchup)
    without = evaluate("継投", state(), model, table, events, replace_next(matchup))

    assert table.comeback("relief_mid", 7) == pytest.approx(0.5)
    assert with_next.next_inning > 0
    assert with_next.value == pytest.approx(without.value + with_next.next_inning)
    again = TacticTable.from_json(table.to_json())
    assert again.comebacks == comebacks


def replace_next(matchup):
    from dataclasses import replace

    return replace(matchup, next_inning=False)
