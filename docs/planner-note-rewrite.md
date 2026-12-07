# Planner の説明欄の整形（備考を 1 行形式に）— Power Automate 側の変更

起票タブの「備考の整形」は、未完了カードの説明欄を「`YYYY/MM/DD　内容　記載者`」の 1 行ずつに直し、元の文章を区切り線の下に残します。Planner の読み書きは今までどおり Power Automate（PA）が担当するため、PA のフローを 2 か所変えます。

```text
2026/11/27　〇〇の影響確認を起票　夕会
2026/12/02　修正版で再検証することに　山田

──────── 原文（整形前）────────
（元の説明欄の文章をそのまま）
```

## 1. 説明欄のエクスポート（新しいフロー、または状態エクスポートに追加）

planner_state には説明欄が入っていないので、未完了カードの説明欄を別ファイルに書き出します。

- 置き場所: `<base>/planner_state/planner_details/planner_details_<YYYY-MM-DD>.json`
- 中身: 未完了（percentComplete が 100 未満）のカードだけの配列

```json
[
  {"id": "Planner のタスク ID", "title": "タスク名", "description": "説明欄の全文"}
]
```

作り方の例:

1. トリガー: 手動（ボタン）または毎日 1 回
2. 「タスクを一覧表示する」（プラン）→ フィルター: `percentComplete` が 100 未満
3. それぞれに「タスクの詳細を取得」→ `description` を取る
4. 「配列の作成（Select）」で `id`・`title`・`description` を並べる
5. 「ファイルの作成」で上の場所に JSON を保存する（UTF-8）

## 2. 起票フロー（make_tickets の JSON 処理）に `rewrite_notes` を追加

アプリは `make_tickets/` 直下に `tickets_<日付>_notefmt_<時刻>.json` を置きます。`tasks` と `close_candidates` は空配列、新しく `rewrite_notes` が入っています。

```json
{
  "generated_at": "2026-12-07T10:00:00",
  "cycle": "notefmt",
  "tasks": [],
  "close_candidates": [],
  "rewrite_notes": [
    {"planner_task_id": "Planner のタスク ID", "title": "タスク名", "description": "新しい説明欄の全文（区切り線と原文を含む）"}
  ]
}
```

変更点:

1. 「JSON の解析」のスキーマに `rewrite_notes`（配列、要素は `planner_task_id`・`title`・`description` の文字列）を追加する。既存のファイルには無いので、必須にはしない
2. 「Apply to each」を 1 つ追加: 入力は `coalesce(body('JSON_の解析')?['rewrite_notes'], json('[]'))`
3. 中で「タスクの詳細を更新する」: タスク ID = `item()?['planner_task_id']`、説明 = `item()?['description']`（**置き換え**。既存の説明への連結はしない）
4. 改行はアプリ側で `\n` を JSON に入れているので、そのまま渡せば改行になる（`close_candidates` の連結で使っている `decodeUriComponent('%0A')` は不要）
5. ファイル名が `tickets_*.json` で始まれば今のトリガーで拾われる。拾われない場合はトリガーの条件を確認する

## 3. 変更が済んだら

`config/fleet.yaml` に 1 行足すと、アプリの「Planner に送る」ボタンが使えるようになります（それまでは送れません）。

```yaml
ticketing:
  rewrite_notes: true
```

## 安全のための決まり

- 送るのは、起票タブで確認してチェックを付けたカードだけ。一度送ったカードは送信済みとして記録し、二重に送らない
- 説明欄に区切り線（`──────── 原文（整形前）────────`）があるカードは整形済みとみなし、案を作らない
- 元の文章は区切り線の下にそのまま残るので、内容は失われない
