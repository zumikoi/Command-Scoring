"""Add up a team's calls over the season, from every game note in a folder.

Each note is scored again from scratch, so the totals always follow the current
model. Usage::

    python -m saikaku.season            # 試合/ の今年の中日
    python -m saikaku.season 試合 2026
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .events import EventTable
from .game import (
    NOT_TAKEN,
    Game,
    GameFormatError,
    ScoredRow,
    parse_game,
    score_game,
)
from .model import WinProbabilityModel
from .tactics import TacticTable
from .winprob import DEFAULT_FOCUS

#: A game note's file name: 2026-09-27_中日-巨人.md
NOTE_NAME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})_.+\.md$")
#: Files the scorer writes next to a note.
GENERATED = ("_採点",)


def note_date(path: Path) -> date | None:
    match = NOTE_NAME.match(path.name)
    if not match or path.stem.endswith(GENERATED):
        return None
    try:
        return date(*(int(g) for g in match.groups()))
    except ValueError:
        return None


def game_notes(folder: Path, year: int | None = None, until: date | None = None) -> list[Path]:
    """Game notes in date order, optionally one year's, up to and including ``until``."""

    found = []
    for path in folder.glob("*.md"):
        day = note_date(path)
        if day is None or (year and day.year != year) or (until and day > until):
            continue
        found.append((day, path.name, path))
    return [path for _, _, path in sorted(found)]


@dataclass(frozen=True)
class ScoredGame:
    path: Path
    day: date
    game: Game
    rows: list[ScoredRow]

    def opponent(self, team: str) -> str:
        return self.game.home if self.game.away == team else self.game.away

    def total(self, team: str) -> float:
        return sum(r.value for r in self.rows if r.team == team and r.value is not None)


@dataclass
class Tally:
    """Points and verdicts for one team, over any set of calls."""

    team: str
    rows: list[ScoredRow] = field(default_factory=list)

    @property
    def scored(self) -> list[ScoredRow]:
        return [r for r in self.rows if r.value is not None]

    @property
    def total(self) -> float:
        return round(sum(r.value for r in self.scored), 1) + 0.0

    def count(self, verdict: str) -> int:
        return sum(1 for r in self.scored if r.verdict == verdict)


def load_season(
    notes: list[Path],
    team: str,
    model: WinProbabilityModel,
    table: TacticTable,
    events: EventTable,
) -> tuple[list[ScoredGame], list[str]]:
    """Score every note that involves ``team``. Returns the games and the problems."""

    games, problems = [], []
    for path in notes:
        try:
            game = parse_game(path.read_text(encoding="utf-8"), events)
        except (GameFormatError, OSError) as error:
            problems.append(f"{path.name}: 読めませんでした（{error}）")
            continue
        if team not in (game.away, game.home):
            continue
        rows = score_game(game, model, table, events)
        games.append(ScoredGame(path, note_date(path), game, rows))
    return games, problems


def call_type(row: ScoredRow) -> str:
    """送りバント and 強攻 both count as 送りバント decisions, and so on."""

    return NOT_TAKEN.get(row.row.call, row.row.call)


def team_tally(games: list[ScoredGame], team: str) -> Tally:
    return Tally(team, [r for g in games for r in g.rows if r.team == team])


def season_line(games: list[ScoredGame], team: str) -> str:
    """One line for the daily post, e.g. 今季の中日 +12.3pt（25試合）."""

    if not games:
        return ""
    return f"今季の{team} {team_tally(games, team).total:+.1f}pt（{len(games)}試合）"


def _scene(row: ScoredRow) -> str:
    from .card import describe, scene

    return f"{scene(row.row.state)} {describe(row)}"


def render(games: list[ScoredGame], team: str, year: int | None, problems: list[str]) -> str:
    tally = team_tally(games, team)
    title = f"{year}年 " if year else ""
    lines = [
        "---",
        "種類: 集計",
        f"チーム: {team}",
        f"試合数: {len(games)}",
        "---",
        "",
        f"# {title}{team}の采配採点 シーズン集計",
        "",
        "試合ノートをすべて採点し直して集計したもの。点数は判断の時点の勝率差（pt）の合計で、"
        "結果は入らない。",
        "",
        f"- 采配点の合計：**{tally.total:+.1f}pt**（{len(games)}試合、{len(tally.scored)}判断）",
    ]
    if games:
        lines.append(f"- 1試合あたり：{tally.total / len(games):+.2f}pt")
    lines += [
        f"- 好判断 {tally.count('好判断')}・互角 {tally.count('互角')}・疑問 {tally.count('疑問')}",
        "",
        "## 采配の種類ごと",
        "",
        "| 采配 | 判断数 | 合計 | 好判断 | 互角 | 疑問 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    kinds: dict[str, Tally] = {}
    for row in tally.scored:
        kinds.setdefault(call_type(row), Tally(team)).rows.append(row)
    for kind, t in sorted(kinds.items(), key=lambda kv: kv[1].total):
        lines.append(
            f"| {kind} | {len(t.scored)} | {t.total:+.1f} | {t.count('好判断')} "
            f"| {t.count('互角')} | {t.count('疑問')} |"
        )

    ranked = sorted(tally.scored, key=lambda r: r.value)
    where = {id(r): g for g in games for r in g.rows}
    for heading, picked in (("良かった判断", ranked[::-1][:5]), ("疑問の判断", ranked[:5])):
        picked = [r for r in picked if (r.value > 0) == (heading == "良かった判断") and r.value]
        lines += ["", f"## {heading}（上位5件）", ""]
        if not picked:
            lines.append("なし")
            continue
        lines += ["| 日付 | 相手 | 場面と采配 | pt |", "| --- | --- | --- | ---: |"]
        for r in picked:
            g = where[id(r)]
            lines.append(
                f"| {g.day:%m/%d} | {g.opponent(team)} | {_scene(r)} | {r.value:+.1f} |"
            )

    lines += [
        "",
        "## 試合ごと",
        "",
        f"| 日付 | 相手 | 結果 | {team} | 判断数 | 相手の采配点 |",
        "| --- | --- | --- | ---: | ---: | ---: |",
    ]
    running = 0.0
    for g in games:
        ours = team_tally([g], team)
        running += ours.total
        lines.append(
            f"| [[{g.path.stem}\\|{g.day:%m/%d}]] | {g.opponent(team)} "
            f"| {g.game.properties.get('結果', '')} | {ours.total:+.1f}（累計 {running:+.1f}） "
            f"| {len(ours.scored)} | {g.total(g.opponent(team)):+.1f} |"
        )

    opponents: dict[str, list[ScoredGame]] = {}
    for g in games:
        opponents.setdefault(g.opponent(team), []).append(g)
    lines += [
        "",
        "## 対戦相手ごと",
        "",
        f"相手の采配点は{team}戦だけのもの。",
        "",
        f"| 相手 | 試合 | {team} | 相手 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for name, played in sorted(opponents.items(), key=lambda kv: -len(kv[1])):
        lines.append(
            f"| {name} | {len(played)} | {team_tally(played, team).total:+.1f} "
            f"| {team_tally(played, name).total:+.1f} |"
        )

    unscored = [(g, r) for g in games for r in g.rows if r.team == team and r.value is None]
    if unscored or problems:
        lines += ["", "## 集計に入らなかったもの", ""]
        lines += [f"- {p}" for p in problems]
        lines += [f"- {g.day:%m/%d} #{r.row.number} {r.row.call}：{r.problem}" for g, r in unscored]

    from .retrosheet import ATTRIBUTION

    lines += ["", "---", "", ATTRIBUTION, ""]
    return "\n".join(lines)


def main() -> None:
    args = sys.argv[1:]
    if len(args) > 2:
        raise SystemExit("usage: python -m saikaku.season [試合フォルダ] [年]")
    folder = Path(args[0]) if args else Path("試合")
    year = int(args[1]) if len(args) > 1 else date.today().year
    if not folder.is_dir():
        raise SystemExit(f"{folder} がフォルダではありません")
    events = EventTable.load()
    games, problems = load_season(
        game_notes(folder, year), DEFAULT_FOCUS,
        WinProbabilityModel.load_default(), TacticTable.load(), events,
    )
    out = folder / f"_集計_{year}.md"
    out.write_text(render(games, DEFAULT_FOCUS, year, problems), encoding="utf-8")
    print(season_line(games, DEFAULT_FOCUS) or f"{year}年の{DEFAULT_FOCUS}の試合ノートがありません")
    for problem in problems:
        print(f"注意: {problem}")
    print(f"-> {out}")


if __name__ == "__main__":
    main()
