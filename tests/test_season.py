from datetime import date

from saikaku.season import game_notes, load_season, note_date, render, season_line
from tests.test_game import GAME
from tests.test_tactics import SURE_BUNT


def _note(folder, name, day, away="中日", home="チームB"):
    text = (GAME.replace("2026-09-27", day).replace("チームA", "<away>")
            .replace("チームB", "<home>").replace("<away>", away).replace("<home>", home))
    (folder / name).write_text(text, encoding="utf-8")


def test_only_dated_notes_are_games(tmp_path):
    for name in ("_テンプレート.md", "2026-04-01_中日-巨人_採点.md", "メモ.md"):
        (tmp_path / name).write_text("", encoding="utf-8")
    _note(tmp_path, "2026-04-02_中日-巨人.md", "2026-04-02")
    _note(tmp_path, "2026-03-29_中日-巨人.md", "2026-03-29")
    _note(tmp_path, "2025-09-30_中日-巨人.md", "2025-09-30")

    assert [p.name for p in game_notes(tmp_path, 2026)] == [
        "2026-03-29_中日-巨人.md", "2026-04-02_中日-巨人.md",
    ]
    assert len(game_notes(tmp_path, 2026, date(2026, 3, 31))) == 1
    assert note_date(tmp_path / "2026-04-01_中日-巨人_採点.md") is None


def test_season_adds_up_the_team_over_its_games(tmp_path, model, events):
    from dataclasses import replace

    from tests.test_game import STRONG

    table = replace(events, batter_profiles=(STRONG,), pitcher_profiles=(), _cache={})
    _note(tmp_path, "2026-04-01_中日-チームB.md", "2026-04-01")
    _note(tmp_path, "2026-04-02_チームB-中日.md", "2026-04-02", "チームB", "中日")
    _note(tmp_path, "2026-04-03_阪神-巨人.md", "2026-04-03", "阪神", "巨人")

    games, problems = load_season(game_notes(tmp_path), "中日", model, SURE_BUNT, table)

    assert problems == [] and len(games) == 2
    total = sum(g.total("中日") for g in games)
    assert season_line(games, "中日") == f"今季の中日 {total:+.1f}pt（2試合）"
    report = render(games, "中日", 2026, problems)
    assert "## 采配の種類ごと" in report and "| チームB | 2 |" in report
    assert "Retrosheet" in report
