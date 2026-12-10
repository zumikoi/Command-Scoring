# 采配採点 — 引き継ぎ

作業再開用のメモ。ユーザー向けの説明は `README.md`、残作業は `TODO.md`。

## ゴール

当面は**中日の試合だけ**（2026-10-16 決定）。シーズンが始まったら**Xで毎日更新する**（2026-12-10 決定、投稿は手動）。NPBの**特定の試合の、特定の場面の判断**を、その時点の勝利確率で1つずつ採点し、試合ごとに監督（チーム）の采配点を出す。一般論の分析が目的ではない（2026-10-09 ユーザーの言葉）。できる範囲でやる。

## 守ること

- 利用条件で**明示的に許可された**データだけを使う。候補と不採用理由は `DATA_SOURCES.md`。購入・問い合わせはしない（2026-09-27 ユーザー決定）
- NPB.jpやSPAIAなどから**ツール（コード）で**自動取得しない
- 試合ノートの選手成績は、Claudeが公開ページを読んで書き写してよい（2026-10-14 ユーザー決定。ユーザーは自分では入力しない）。出どころを試合ノートに書き、数字そのものは投稿に出さない
- Retrosheet由来の数値を出すときは帰属表示を必ず付ける（`retrosheet.ATTRIBUTION`）
- 外部への投稿、課金、規約への同意はユーザーの確認を取ってから

## 構成

| ファイル | 役割 |
| --- | --- |
| `src/saikaku/runs.py` | 状態遷移の集計と、半イニングの残り得点分布（マルコフ連鎖） |
| `src/saikaku/model.py` | `GameState`、NPBルールの勝率モデル。`probability_with_half` は次の打席の回だけ別の得点分布にした勝率 |
| `src/saikaku/retrosheet.py` | Retrosheet `<年>plays.zip` の読み込み |
| `src/saikaku/fit.py` | `src/saikaku/data/` の `run_distribution.json`・`tactics.json`・`events.json` を作る |
| `src/saikaku/abilities.py` | 打者・投手の力（リーグ比）、成績からの推定と平均への寄せ、log5、左右、対戦成績の補正 |
| `src/saikaku/events.py` | 打席結果7種ごとの遷移（`events.json`）、選手の型、左右の係数、対戦成績の寄せの測定（最終シーズンを予測して決める）、投手の疲れ（打順の巡目ごとの係数）、打順3人先まで＋その回の残り（平均打者×いまの投手）の前向き計算 |
| `src/saikaku/tactics.py` | 作戦ごとの結果の分布（`tactics.json`）、盗塁成功率の補正（リーグ・走者、走者の寄せは翌年予測で測定）、送りバントの打者の足（出塁あたりの盗塁企図、翌年予測で測定）、継投・続投の次の回（同じ投手が次の回も投げる割合 `comebacks`）、選んだ作戦と代替案の比較 |
| `src/saikaku/gamelog.py` | 試合ノートの「試合経過」：判断前の当日成績、投手の打者数、試合後の成績からこの試合を差し引く |
| `src/saikaku/winprob.py` | 試合経過（プレー後のアウト・走者・得点）からプレーごとの勝率、山場、選手のWPA、推移グラフ `〜_勝率.png` |
| `src/saikaku/game.py` | **主な入口。** 試合ノート（Obsidianの表）を読み、判断ごとに採点してチーム合計のレポート `〜_採点.md` を書く |
| `src/saikaku/season.py` | フォルダ内の試合ノートを全部採点し直して中日のシーズン集計 `_集計_<年>.md` を書く。投稿本文の「今季の中日」の行もここ |
| `src/saikaku/card.py` | X投稿用の画像（原則1枚）と定型本文。書式の決まりは `POST_FORMAT.md`。game から自動で呼ばれる |
| `試合/` | ユーザーの試合ノート置き場。テンプレート以外は git 対象外 |
| `src/saikaku/decisions.py`, `cli.py`, `report.py` | 采配1件の採点と表示（JSON入力） |
| `src/saikaku/demo.py`, `demo_template.html` | 単一HTMLのデモ。勝率表は事前計算、選手を含む評価はJSで再計算し、Python版の基準値と読み込み時に照合する（`demo/` は生成物で git 対象外）。tactics/events の計算を変えたらテンプレートのJSも直すこと |

## データの置き場所

生データはVaultの外に置く（OneDrive同期とObsidianの索引を汚さないため）。

- `%LOCALAPPDATA%\Saikaku\retrosheet\<年>plays.zip`（1年あたり約7MB）
- 派生した得点分布のJSON（小さい）だけをリポジトリにコミットする

## 実行

```
$env:PYTHONPATH = "src"
python -m saikaku.fit "$env:LOCALAPPDATA\Saikaku\retrosheet\2024plays.zip"
python -m saikaku.game samples/game.md
python -m saikaku.season 試合 2026
python -m saikaku.cli samples/decision.json
python -m saikaku.demo   # プレビューは .claude/launch.json の demo
python -m pytest
```

pytestはキャッシュを作らない設定にしてある（`pyproject.toml`）。
