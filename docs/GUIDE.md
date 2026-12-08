# Nakama 使い方ガイド

このページは、ダッシュボードの「使い方」タブと同じ内容です。

> 📰 **元にした記事**: Anthropic「[日本の Anthropic BDR が Claude Managed Agents を活用して日々の業務をどのように運営しているか](https://claude.com/ja/resources/articles/how-an-anthropic-japan-business-development-representative-runs-his-day)」
> このワークフロー（複数エージェントが毎日決まった時刻に動き、人は下書きを読んで判断する）を自分の PC / NAS で再現したのがこのアプリです。

## 1. 全体像

エージェントが **フォルダの中のファイルを読んで、別のフォルダに下書きを書く**。仕組みはこれだけです。

```
[あなたの PC の中]
  workspace/（業務データ）  ⇄  エージェント（決まった時刻に起動）  ⇄  knowledge/（ノウハウ）
                                  ⇅
[外]                          Anthropic API（＋設定した場合のみ Slack / MCP）
```

- 成果物はすべて **下書き** です。メールを送るのも確定するのも、あなた自身です。
- データベースは使っていません。全部ただのファイル（Markdown / JSON）なので、エディタで開いて読めます。

## 2. 毎日の使い方

| タイミング | やること | 画面のタブ |
|---|---|---|
| 朝 | 振り分け結果と、初回メールの下書きを確認する | 割り当て / 下書き |
| 日中 | 返信の下書きを確認し、「本文をコピー」してメーラーから送る | 下書き |
| 随時 | 人の判断が必要な案件を片付け、status を `done` にする | 要対応 |
| 気になったとき | 「〇〇をこう変えて」と依頼する（15 分以内に反映） | 変更依頼 |
| 改善してほしいとき | 要望を書く。スクリーンショット（PNG / JPEG / WebP / GIF、1 枚 5 MB・5 枚まで）も添付できる（オーナーだけが見られ、Claude や devbox には渡さない。要望の削除機能はない） | 要望 |
| 送ったあと | 送信したメールを `workspace/mail/sent/` に置く（`draft_id:` 付き）。Nokori が下書きとの差分を学習する | — |

起動は `python -m nakama ui`（画面だけ）か `python -m nakama serve --ui`（スケジューラも一緒）です。開くアドレスは http://localhost:8765 です。`--open` を付けるとブラウザも自動で開きます。Windows（タスクスケジューラ）と macOS（launchd）の常駐スクリプトは、最初から `--open` 付きで登録されるので、ログオンすると画面が開きます。

## 3. データの保存場所

| 場所 | 中身 | 形式 | 書くのは | git |
|---|---|---|---|---|
| `workspace/crm/` | リード・商談 | JSON | Furiwake / Sabaki / Shoudan | 管理外 |
| `workspace/mail/inbox/` | 受信メール | Markdown | あなた or メールのコネクタ | 管理外 |
| `workspace/mail/drafts/` | 下書き | Markdown | Sabaki / Henji / Nokori | 管理外 |
| `workspace/mail/sent/` | 実際に送ったメール（学習用） | Markdown | あなた | 管理外 |
| `workspace/calendar/<日付>/` | 会議メモ・文字起こし | Markdown | あなた or カレンダーのコネクタ | 管理外 |
| `workspace/action_items/` | 要対応（人の判断待ち） | Markdown | 全エージェント | 管理外 |
| `workspace/reports/` | 毎回の実行レポート | Markdown | ランナー | 管理外 |
| `workspace/requests/` | 変更依頼 | Markdown | あなた（画面 / `request`） | 管理外 |
| `knowledge/` | ルール・文体・製品情報・学び | Markdown | あなた＋エージェント | 管理外 |
| `agents/<名前>/LOCAL.md` | あなた用のチューニング | Markdown | あなた＋Coordinator | 管理外 |
| `agents/<名前>/versions/` | LOCAL.md の過去の版 | Markdown | 自動 | 管理外 |
| `logs/runs/<日付>/` | 1 回ごとの全やり取り（トレース） | JSONL | 自動 | 管理外 |
| `logs/costs.jsonl` / `state.json` | コスト・最終成功時刻 | JSON | 自動 | 管理外 |
| `config/` と `.env` | 設定・API キー・トークン | YAML / env | あなた | 管理外 |

- **git で共有されるのは仕組みと雛形だけです。** 上の表のデータはすべて `.gitignore` で除外しています。
- **エージェントが読めるのは `agents/`・`knowledge/`・`workspace/` だけです。** `.env` と `config/` は読めません。書き込みはエージェントごとに許可したフォルダに限ります（設定は `config/fleet.yaml` の `writes:`、実際に止める処理は `nakama/guard.py`）。
- **バックアップ** は `workspace/`・`knowledge/`・`agents/*/LOCAL.md`・`agents/*/versions/`・`config/` の 5 か所をコピーすれば十分です。`.env` には秘密情報が入っているので、別に保管してください。
- **自動では消えません。** `logs/runs/` にはメール本文も含めて全部残るので、ときどき古い日付のフォルダを消してください。
- Claude Code CLI は通常 `~/.claude/projects/` にも会話を保存しますが、Nakama はこれを止めています（`--no-session-persistence`）。記録は `logs/runs/` の 1 か所だけです。

## 4. データの送り先

外に出ていくのは次の 3 つだけです。

| 送り先 | 何が送られるか | いつ |
|---|---|---|
| **Anthropic**（Claude） | 指示文、エージェントが読んだファイルの中身、書こうとした内容 | エージェントの実行中、毎回 |
| **Slack**（任意） | 実行レポートと要対応の通知 | `.env` に `SLACK_WEBHOOK_URL` があるときだけ |
| **MCP サーバー**（任意） | エージェントが呼んだツールの入力（検索条件など） | `connectors` を `mcp:...` にしたときだけ |

**Anthropic 側でのデータの扱い**（出典: [Claude Code Data usage](https://code.claude.com/docs/en/data-usage)）

| 認証方式 | 学習への利用 | 保存期間 |
|---|---|---|
| API キー（`auth: api_key`） | 使われない（商用規約） | 30 日 |
| サブスクリプション（`auth: subscription`） | [プライバシー設定](https://claude.ai/settings/data-privacy-controls) 次第 | 設定オフで 30 日、オンで 5 年 |

業務データを扱うなら、API キーを使うか、サブスクの「モデル改善に協力」をオフにしてください。会社の Team / Enterprise プランは商用規約が適用されるので、API キーと同じ扱い（学習なし・30日）になります。

### サブスクのトークンを発行する
```powershell
# Claude Code CLI が無い場合は、SDK に同梱されている CLI を使える
.\.venv\Lib\site-packages\claude_agent_sdk\_bundled\claude.exe setup-token
# → ブラウザが開くので、使いたいアカウント（会社のプランならその組織）でログインする
# → 表示されたトークン（有効期間1年）を .env に貼る:
#    CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
.\.venv\Scripts\python -m nakama run furiwake --dry-run   # 最終行が auth=subscription なら OK
```
- トークンは画面に一度だけ表示され、どこにも保存されません。`.env` 以外に書かないでください。
- 1 年で失効します。失効したら同じ手順で発行し直してください。
- 会社のプランで使う前に、自動実行や業務データの扱いが社内ルールで許されているか確認してください。

## 5. 1 回の実行で起きること

例として、Henji が毎時 :05 に起動したときの流れです。

| # | 処理 | 担当するコード |
|---|---|---|
| 1 | 時刻になったら起動する | `nakama/scheduler.py` |
| 2 | 次のどれかに当たれば **API を呼ばずに終了**: 無効 / 日次予算超過 / 前回の成功以降 `trigger_paths` のファイルが増えていない | `nakama/runner.py` |
| 3 | 指示文を組み立てる: `COMMON.md` → `AGENT.md` → `LOCAL.md` ＋ 今日の日付・書き込み可能なパス・新着ファイル | `nakama/prompt.py` |
| 4 | 認証方式を決める（API キー or サブスク） | `runner.resolve_auth()` |
| 5 | Claude を起動する。エージェントは Read / Write などのツールでファイルを読み書きする | Claude Agent SDK |
| 6 | ツールを使うたびに場所をチェックし、許可外なら拒否する | `nakama/guard.py` |
| 7 | 全やり取りを `logs/runs/` に記録し、レポートを `workspace/reports/` に保存し、コストを記録する。Slack が設定されていれば通知する | `runner.py` / `state.py` / `notify.py` |

Coordinator の実行後は、LOCAL.md の変更が `versions/vNNN.md` として自動保存されます（`nakama/versioning.py`）。

## 6. 自分のデータをつなぐ

### ナレッジ（いちばん効果が大きい）
`knowledge/` の Markdown を自分の業務に合わせて書き換えます。長い指示文より、ここに書いた内容の方が効きます。

| ファイル | 書くこと |
|---|---|
| `rulebook.md` | 振り分けルール、エスカレーションの条件、やってはいけないこと |
| `style-guide.md` | 文体・署名・言い回し（JA / EN） |
| `product-facts.md` | 製品・価格・よくある質問（**確認済みの事実だけ**） |
| `accounts.md` | 主要な顧客ごとの注意点 |
| `learnings.md` | 自動で増える学びのログ（手で直してもよい） |

新しいファイル（例: `knowledge/competitors.md`）を足すときは、`rulebook.md` に「〇〇のときは competitors.md を見る」と 1 行書いてください。エージェントは毎回 rulebook と style-guide を読むので、そこから辿ってもらえます。

### エージェントへの追加指示（LOCAL.md）と research の調査手法
エージェントの指示は 2 層です。**全マシン共通の土台は Git、自分向けのカスタムは LOCAL.md** に書きます。

| 層 | 場所 | 共有 | 書くこと |
|---|---|---|---|
| 基本の指示 | `agents/<名前>/AGENT.md` | Git（全マシン共通） | 役割・手順・ルール。PR で直す |
| research の調査手法 | `agents/research/methods/*.md` | Git（全マシン共通） | テーマごとの調べ方（見る順・返す形・注意）。1 テーマ 1 ファイル、書き方は同じフォルダの README |
| 追加指示 | `agents/<名前>/LOCAL.md` | このマシンだけ | 好み・細かい調整。AGENT.md より優先。呼び出された（例: グルメ → research）ときにも効く |

LOCAL.md は画面から直せます。**エージェント** タブでエージェントを選び、「📝 追加指示（LOCAL.md）」のカードを使います。

- **そのまま追記**: 何気ない一言（例:「出典は公式サイトを優先して」）を `## ひとこと指示` の下に日付付きで 1 行足します。すぐ効きます。
- **コーディネーターに頼む**: 一言を変更依頼（`workspace/requests/`）にして、Coordinator が既存の指示と突き合わせて書き換えます（重複・矛盾を整理。15 分おきの巡回で反映）。Coordinator が有効で、`fleet.yaml` の `coordinator.writes` にその `agents/<名前>/LOCAL.md` が入っているときだけ押せます。
- **全文を編集**: LOCAL.md をまるごと書き換えます。設定タブの「エージェントの個別チューニング」からも同じファイルを開けます（まだ無いエージェントの分も並び、保存すると作られます）。

**お金の相談役（Personal）**: 株リサーチ `kabu` と家計・FP `kakei` は、AGENT.md には汎用の役割だけを書き、保有株・ウォッチリスト・売買ルール（kabu）や家計の現状・方針・タスク（kakei）は **LOCAL.md に置きます**（Git に入らない私的なデータ）。最新の株価・決算・制度は `research` に依頼しますが、依頼文に保有数・資産額・収入などの個人の数字は入れません。数字が動いたら「そのまま追記」で一言足すか、全文を編集して更新してください。

どの方法でも、保存前の版は `logs/settings-backup/` に、変更履歴は `agents/<名前>/versions/` に残ります。ひとこと指示が溜まってきたら、ときどき「コーディネーターに頼む」で整理してもらうか、全員に効く内容なら AGENT.md / `methods/` に移して PR にすると、ほかのマシンにも行き渡ります。

### メール：2 つの方法

**方法 A：ファイルを置く（簡単・外部連携なし）**
受信メールを `workspace/mail/inbox/<id>.md` として保存します。形式は次のとおりです。
```markdown
---
id: M-0101
thread_id: T-0101
from: someone@example.com
subject: 見積もりについて
date: 2026-11-26T10:00:00+09:00
lang: ja
status: new
---
本文
```
メーラーの書き出し機能や、自作の小さなスクリプトで作れば十分です。

**方法 B：MCP サーバーでつなぐ（自動）** 次の「7. コネクタを追加する」を参照してください。

**方法 D：Teams のメッセージ（Work・Power Automate）** 対応 > Teams。Power Automate が 1 メッセージ 1 ファイルを OneDrive に書き、それを取り込んでメールと同じく判定します。手順は [teams-import.md](teams-import.md)（Teams タブにも表示）。

**方法 C：Windows の Outlook（従来版）から取り込む（Work・自動）** 対応 > 受信 の「📥 Outlook から取り込む」。

仕組み:
```
Outlook（従来版 OUTLOOK.EXE・起動中のもの）
  │ COM（pywin32: GetActiveObject("Outlook.Application") → MAPI）で読む
  │   送信・移動・削除はしない。書き戻すのは設定したときの「既読」と「分類」だけ
  │   Outlook が起動していなければ何もしない（勝手に起動もしない）
  ▼ 10 分ごと（＋ボタン）: nakama/work/outlookmail.py
workspace/mail/inbox/M-xxxx.md（front matter ＋ 本文。EntryID で二重取り込みなし）
  ▼ nakama/work/mailtriage.py（Claude・ツールなし・1 通 1 回）
要約・返信要否・急ぎ・理由 → 返信が要るものは「要返信」で一覧の上に、返信案は workspace/mail/drafts/D-M-xxxx.md
  ▼ 受信タブでオーナーが直す
返信不要／返信が必要／返信案の添削／返信した／メモ → workspace/mail/feedback.jsonl
  ▼ 5 件たまるごとに Claude が「学習したルール」（workspace/mail/learned.md）を書き直す → 次の判定から効く
```
- **対象のフォルダ**: `folders: ["*"]` はメールボックスのメールフォルダ全部（仕分けルールで受信トレイを通らずに入るフォルダも）。送信済み・削除済み・下書き・迷惑メール・同期の問題・送信トレイ・RSS と、メール以外（予定表・連絡先など）は読みません。`exclude_folders` で更に外せます。過去 `days` 日分。
- **監視メール**（`monitor_folders` に書いたフォルダ）: 返信の判定はせず、件名から数字・ID・日付と `[External]`・`Re:` を除いたものを「種類」として数えます。受信タブに「種類 × 1 時間ごと」の表（同じ種類が 1 時間に 5 通以上で 🔥）、種類ごとの Claude の要約（1 種類 1 回）、**同じ種類の過去のメール に書いたメモ**（前回は何が原因だったか）を出します。`monitor_days` 日前までさかのぼります。
- **Outlook への書き戻し（任意）**: `mark_read: true` で「返信不要」「返信した」を押すと Outlook でも既読に。`reply_category: 要返信` で Claude（またはオーナー）が返信が必要としたメールに Outlook の分類「要返信」（赤。なければ作る）を付け、返信不要・返信したで外します。Outlook が閉じている・メールが移動済みのときは何もしません（アプリ側の判定はそのまま）。
- **フォルダ別に見る**: 受信タブの一覧の上に Outlook のフォルダごとのボタン（件数つき）。監視フォルダを押すと、そのフォルダの監視メールだけ出ます。
- **要対応への起票**: Claude は返信要否に加えて `action`（reply = 返信 / check = 返信は要らないが確認・申込・期限対応が要る / none）と「やること」「期限」を返します。reply と check は `workspace/action_items/mail-M-xxxx.md`（要対応タブ・ダッシュボードの「要対応（open）」）に起票し、返信案があれば添えます。読んだ・返信不要・返信したで閉じ、「返信が必要」に直すと起票します。Planner のタスクには自動では起票しません。
- **ボタン**: 一覧の各メールに「✓ 読んだ」「返信不要」（要返信は「✓ 返信した」）、メールを開くと全部のボタンとメモ欄。監視メールは「✓ 読んだ」だけ（監視の表には残る）。
- **返信不要は隠す**: Claude が返信不要と判定したもの・自分で読んだ／返信不要／返信したにしたものは一覧から隠れます（「返信不要・完了も表示」で出す）。
- **Outlook で開く／返信**: メールを開くと「📨 Outlook で開く」「↩ Outlook で返信」。返信は Outlook の返信画面に返信案を差し込んで開くだけで、送信は Outlook で自分が押します。
- **メモ**: メールごとのメモは「御用聞き」（`nakama/goyoukiki.py`）が受け取ります。メモはその場で `workspace/goyoukiki/shared.md` に載り、**全エージェントの実行プロンプト**（「オーナーからの共有メモ」）とメールの判定に入ります。続けて Claude が読み、全体に伝えるべきこと・このアプリへの要望（要望タブに起票）・メールの扱い方（仕分けルールとして学習）に分けます。
- **データ**: すべて `workspace/` の下（git 管理外）。本文は判定のとき Claude に渡ります（ツールなし・1 回の問い合わせ）。渡したくないときは `triage: false`（取り込むだけ）。
- **新しい Outlook（olk.exe）では動きません**（COM がないため）。従来版 Outlook に切り替えて使ってください。

```yaml
outlook:                    # config/fleet.yaml（git 管理外）
  enabled: true
  folders: ["*"]
  exclude_folders: [アーカイブ]
  monitor_folders: [ALERTS@example.com]   # システム監視のフォルダ名
  monitor_days: 14
  days: 3
  interval_minutes: 10
  triage: true
  model: claude-sonnet-5-5
  mark_read: true           # 返信不要 / 返信した -> Outlook でも既読
  reply_category: 要返信     # 返信が必要なメールに Outlook の分類（赤）
```

### 勤怠（Teams / Loop との二重管理をやめる）

**自分の勤怠は Nakama の `workspace/attendance/mine.md` を正とします。** Teams と Loop には、Kintai が作る文面を貼るだけにします。

1. ダッシュボード「勤怠」タブで、自分の予定を追加します（mine.md に 1 行ずつ追記されます）。
2. 同じタブに、Teams のスレッドや Loop の表をコピーして貼り付け、保存します（`sources/` に保存）。
3. Kintai が次の実行で、かぶり・当番の穴・Teams と Loop のズレ・自分の予定の未反映をチェックします。結果は `outbox/<日付>.md` に出ます。
4. outbox を開いて「Teams 投稿文をコピー」「Loop 貼り付け用をコピー」を押し、それぞれに貼ります。

最初に `knowledge/attendance-rules.md` を自分のチームに合わせて書き換えてください。メンバー、別名、グループ、判定ルール、投稿書式を書くファイルです。

**自動取得するなら**（未検証。テナントの設定しだい）
- **Teams**: Power Automate で、チャネルのメッセージを OneDrive のファイルに書き出します。そのフォルダを同期して `workspace/attendance/sources/` に届くようにします。ファイル先頭に `source: teams` の front matter を付けてください。返信まで取得できるかはトリガー次第なので、実際に試して確認する必要があります。
- **Microsoft Graph API** でも取得できます（[返信一覧 API](https://learn.microsoft.com/en-us/graph/api/chatmessage-list-replies)）。ただし `ChannelMessage.Read.All` に管理者の同意が必要です。
- **Loop**: 公開された書き込み API が見当たらないので、貼り付けで運用します。

同僚の不在理由（体調など）は個人情報です。Kintai は出力に理由を書かない指示になっています。それでも貼り付けた原文は Anthropic に送られるので、社内ルールで問題ないか確認してください。

### 勤務表（実働・残業の実績と予測）

勤怠 > **勤務表** に、勤務表（半月分）のスクショを **Ctrl+V で貼り付け**（またはファイルを選ぶ）ると、Claude が集計行とチャージコードごとの時間を読みます（20〜60 秒・1 回 数円〜十数円）。

- 読むのは日ごとの Working Hours・Work Schedule・Daily Overtime・休暇・祝日の時間と、チャージコードごとの時間です。保存先は `workspace/attendance/timesheet.json`（Git 対象外・この PC の中だけ）。
- 同じ日をもう一度取り込むと新しい方で上書き。「↩ 最後の取り込みを取り消す」で元に戻せます。
- **勤務表サイトから直接読む（任意）**: `fleet.yaml` の `timesheet.reader.command` に、勤務表サイトを読むローカルのコマンドを書くと、取り込み欄にピリオドの選択と読み取りボタンが出ます（スクショ不要・Claude の料金なし）。選べるのは今のピリオド・前のピリオド・未取り込みのピリオド。Nakama はコマンドの末尾に `--period YYYY-MM-DD`（ピリオドの最終日）を付けて実行し、標準出力の最後の JSON 行（スクショの読み取りと同じ形: `{"from", "to", "days": [{date, working, schedule, overtime, leave, holiday}], "codes": [{code, name, kind, hours}], "notes"}`、失敗は `{"error", "message"}`）を取り込みます。今日より先の日と、所定がある日なのに時間が 1 つも入っていない日（サイトでまだ未入力）は取り込まず予測のまま。ピリオドに時間が 1 つも無ければ取り込みません。同時に 2 つは走らせません。
- **月別の実績と予測**: 勤務表に入っていない営業日は「所定（既定 8 時間）＋ 直近 3 か月（データのある月）の 1 日あたり平均残業」で予測します。Kintai の勤怠カレンダーで自分が休み（終日）の日は 0、半休は半分、時間休（例 有休 16:00-19:00）はその時間（昼休みを除く）を引きます。
  - グラフは勤務（実働 − 残業）と残業の積み上げ棒（濃い色＝実績、点線の薄い色＝予測）。点線で各帯の上端をつなぎ、棒に時間を表示。最初に取り込んだ月から 3 か月先まで全部（横スクロール）。「15P / 30P に分けて表示」で半月ごとの棒に。
  - 棒・表の行・タイルにカーソルを当てると予測の計算根拠（どの月の何日・何時間の平均か）。スマホは「計算根拠」を開く。
  - **報告用の 1 行**（例「12月 実働見込み 180.0h（勤務 160.0h＋残業 20.0h）」）を 📋 でコピー。
  - **未取り込みのピリオド**: 期間が終わったのに勤務表にない半月（15P = 1〜15 日、30P = 16 日〜末日）を一覧と ⚠ で表示。
  - **日別**は月のプルダウンで切り替え。その下に**チャージコード別**（実績と、予測を直近 3 か月の比率で振り分けた時間）。コード別はこの機能より前に取り込んだ月には無いので、必要ならスクショを取り込み直す。
- **給与** タブ: 残業代の見込み（実績分・予測込み）。
  - 残業代: 月給 ÷ 月の所定時間 × 割増率（既定 1.25。月 60 時間を超えた分は 1.5、労働基準法 37 条）。
- **Excel**: 「📊 Excel に出力」で `workspace/attendance/勤務表.xlsx`（集計シート＋月ごとのシート）。Excel で開いたままだと上書きできません。
- **休暇の入れ忘れ**: Kintai で休みの日（前後 2〜3 週間）に、勤務表の休暇がまだ入っていないとエスカレ欄に出ます（🤖 相談 も使えます）。勤務表に入れてスクショを取り込み直すと消えます。

```yaml
# config/fleet.yaml
timesheet:
  member: "表示名"          # 勤怠カレンダー（Kintai）での自分の名前（無ければ team.yaml の me / owner.name）
  monthly_salary: 300000   # 残業単価の元になる月額（円）。書かなければ金額は出さない
  standard_hours: 160      # 月の所定労働時間（時給 = 月給 ÷ これ）
  overtime_rate: 1.25
  over60_rate: 1.5
  daily_hours: 8
```

### 作業フォルダの Claude Code と作業メモ（タスク > WBS の下）

「仕事を投げる」で作った作業フォルダ（WBS の Excel があるフォルダ）は、WBS のページの下で Claude Code に頼めます。
- **VS Code でそのフォルダを開いて Claude Code を使うのと同じ**です。作業フォルダを cwd にして、`~/.claude`・フォルダの `CLAUDE.md`・`.claude/` の設定を読みます。会話は Claude Code 自身が `~/.claude/projects/` に残すので、VS Code で始めた会話もここに出て続きができ、ここで始めた会話も VS Code の履歴から再開できます。
- 1 回のやり取りは別のプロセス（`python -m nakama folder-turn`）で動くので、画面を離れたりアプリを再起動したりしても会話は消えません。
- **作業メモ**（フォルダの `作業メモ.md`）はオーナーも Claude も書き込みます。Claude は作業の区切りで「決まったこと・やったこと・次にやること・確認待ち」を足します（`CLAUDE.md` にも書くので VS Code の会話でも同じ）。
- 書き込めるのは作業フォルダの中だけ（相対パスはそのフォルダから）。モデルは `folder_chat.model`（既定 Opus）。
- **コマンド（PowerShell / Bash）**: `~/.claude/settings.json` などで許可済みのものは VS Code と同じくそのまま実行。それ以外は画面に「🖥 確認待ち」で出るので「▶ 実行する」「やめる」（理由を書くと Claude に伝わる）。15 分で取り消し。`folder_chat.allow_bash: true` で全部確認なし。
- **WBS の Excel**: Claude は `mcp__wbs__wbs_rows` / `wbs_set` で日付・状態・担当・備考を変える。Excel を直接は書き換えず、画面の「未転記」（黄色の枠）に入り、アプリがいつもどおり Excel に転記して変更履歴を残す（取り消しも同じ）。

### ルーティンの担当と手順書（タスク > ルーティン）

- **担当**: 表の作業名の下のプルダウンで変える。「担当の変更はこの月だけ」をオンにするとその月だけ（月ごとの記録）、オフなら以後ずっと（routines.json）。自分が担当かどうかで「自分の作業」に出るかが決まる
- **手順書**: 作業名を押した詳細に「📖 手順書」。紐づけた手順書と、作業名に似た名前の候補（検索もできる）。👁 プレビュー（md・txt・html・Excel・Word・PowerPoint・PDF）、📂 場所を開く、📋 パスをコピー、📎 紐づける／✕ 外す。タスク一覧のルーティンの行にも 📖 の数
- 手順書のフォルダは fleet.yaml の `procedure_docs.roots`（中身は読むだけ）

### 定例資料の準備（定例 > 定例資料）

毎週の定例資料を、前回のフォルダから **「📁 資料を作成」1 回**で用意します（Windows + PowerPoint。1 分ほど）。

1. `<dir>/YYYYMMDD`（前回）を今週の開催日の名前でコピーし、ファイル名の日付も直す
2. 毎回新しく作るファイル（議事メモなど）はテンプレートから作り直す
3. パワポ: 2 週前以前の日付セクションを削除 → 前回セクションの EOF 以降を Appendix へ → 前回セクションを複製（前が今週・後ろが過去断面）→ 表紙の「YYYY年M月D日」を更新 → 前回の議事メモの「■ToDo」（最終的に残った ToDo）だけで「前回の ToDo 確認」の表を作り直し（備考は先週のスライドから引き継いで更新・Claude）→ 「実施時期」列のある表で今回が該当する行（毎月最終週・奇数月第1週・毎月第2・4週・毎年3月 など。週＝その月の何回目の開催曜日か）に色付け。変えたスライドには黄色の「更新済み」、手作業が残るスライドには「要対応」のワッペン（会議の前に 🧽 で外す）。埋め込みオブジェクトも壊さないよう PowerPoint 本体で操作します
4. 画面に残りの手作業のチェックリスト、前回の議事メモの ToDo、Teams 投稿の文面（📋 コピー）。**投稿はしません**（自分で）

用意する曜日（`prep_weekday`）から開催日まで、まだ作っていなければダッシュボードのリマインドに出ます。

**月一の定例**（`monthly: true`）は、作成ボタンを押すと「今月はいつ開催ですか？」と聞きます（既定は `meeting_nth` 番目の `meeting_weekday`。例: 第 3 木曜）。延期で別の日にしたときは、その日のフォルダができた時点でそちらが今月の開催日になります。`copy: latest_deck` で前回フォルダの最新版の資料（rN.N）だけを `<日付>_r1.0_…` としてコピー、`current_section: "本編"` で今回分のセクション名が固定の資料にも対応。表紙の「26年11月度」も今月に直します。`mail_text` を書くとメールの文面も出ます（`{agenda}` に資料のアジェンダ）。

```yaml
# config/fleet.yaml
deck_prep:
  - id: weekly
    name: "定例"
    dir: "C:/path/to/meeting decks"     # 開催日ごとの YYYYMMDD フォルダが並ぶ場所
    meeting_weekday: 4                  # 0=月 … 4=金
    prep_weekday: 1                     # 用意する曜日（リマインド）
    fresh_from_template: {"議事メモ": "YYYYMMDD_議事メモ_テンプレート.docx"}  # 名前の一部 → dir にあるテンプレート
    checklist: ["WBS を貼り替える", "前回 ToDo を更新する"]
    teams_text: ["{date_slash} {name}", "", "{date_slash}の{name}の資料を格納しました。", "{deck}"]  # 1 行ずつ。{date_slash}=2026/12/04(金) {date_jp}=12/4（金） {deck}=資料のファイル名 {folder}
```

### スライド作成の依頼（定例 > スライド作成・Zuhan）

「作ってほしいスライド」を書いて **依頼する** を押すと、エージェント Zuhan が既存の資料のスライドを手本に、**別ファイルで 1 枚**作ります（今はスケジュール＝ガント型）。

- 入力: 依頼文、手本の資料とスライド（定例フォルダの資料から選ぶ）、元データ（WBS タブで見つかる Excel／Planner のタスク一覧などの貼り付け）、添削に使う定例
- 流れ: 手本を画像と図形で調べる → WBS を Excel で読む（数式の日付も計算） → 作成 → 画像で見直し（はみ出し・重なり） → 検査 → Tensaku の添削 → 確実に直せる指摘を反映 → 経過レポート
- 元の資料は読むだけ（コピーで作業し、前後でハッシュを確認）。出力は `workspace/deckprep/out/`（pptx・png・spec）。本体への差し込みは人がコピー＆貼り付け
- Zuhan はシェルを使わず、決まった道具（`helpers: [slides]`）だけで PowerPoint / Excel を操作する。読めるのは定例フォルダの資料と WBS タブの Excel だけ

### Planner 起票パイプライン（Kihyo・任意）

議事メモから Planner のタスクを起票する仕組みを、Claude アプリを立ち上げずに Nakama のサブスクトークンで回せます。

- `config/fleet.yaml` に次を書きます。
  - `ticketing.base`: tickets/・planner_state/ などがある同期フォルダ
  - `ticketing.owner_id`: roster.json の自分の id
  - `agents.kihyo` の `instructions_files`: 手順書（SKILL.md）のパス。手順書は Nakama にコピーせず、実行のたびにそのファイルを読みます。
- Kihyo にシェルは渡しません。代わりに、BASE の外に出られない専用ツールを使います。
  - `ensure_readable`: OneDrive を待つ
  - `planner_state_summary` / `planner_state_grep`: open の抽出と、完了済みカードの逆引き
  - `archive_ticket`: 退避
  - `promote_ticket`: 昇格。検証してから、BOM なしで新規作成だけを行う
- 書き込めるのは `tickets/draft/` と `logs/` だけです。PA を起動する `tickets/` 直下には `promote_ticket` だけが書けます。
- 「タスク」タブには、起票履歴のうち自分が担当のものを最新の planner_state と照合して表示します。planner_state に担当者の情報が無いため、Planner で手作りしたカードは出ません。
- 別の仕組み（Claude アプリのルーチンなど）と同時に動かすと二重起票になります。移行したら、古いほうは止めてください。
- **手動起票**（「起票」タブ）: テキストを貼ると、Kihyo が昇格できない「レビューモード」で draft を作ります。続いて Nakama がコードで次を検証し、あなたがチェックを入れた項目だけを昇格させます。
  - 形式、期日・優先度、roster にない担当者、planner_state にない Close 対象、draft 内での重複 → ✗（昇格不可）
  - 未完了の同名カード、完了済みの同名カード、直近 7 日の起票、未割当 → ⚠（既定では外す）
  - `tickets/` 直下に未処理のファイルがある間は昇格しません。PA が処理したかは、次に書き出される planner_state で確かめます。
- 「今日の am/pm を再現（昇格なし）」は検証専用です。結果を定時の draft と並べて比べられます。

### プライベートの Gmail / カレンダー連携（MCP・任意）

> **仕事用アカウント・仕事用 PC では有効化しないでください。** この連携は自宅（プライベート）の環境と個人のアカウント専用です。仕事のメール・予定は対象外です。
> **仕事側で MCP を繋ぐかどうかは自分の判断で、このアプリは自動では繋ぎません。** 仕事の環境に `fleet.yaml` を流用しても、下の 3 つがそろわない限り有効になりません（既定はオフ）。

- 有効になる条件（すべて必要。1 つでも欠けると接続せず、「無効：理由」が「概要」に 1 行で出ます。判定でエラーが出たときも無効です）
  1. `config/fleet.yaml` の `private_mcp.enabled: true`
  2. `config/private-mcp.yaml`（git 管理外）に `private: true` がある（この環境は私用、という明示）
  3. トークンファイル（既定 `private-mcp/token.json`、`private_mcp.token_path` で変更可）の `account` が、`config/private-mcp.yaml` の `allowed_accounts`（許可リスト）に入っている
- 読み取り専用です。トークンに読み取り専用以外の権限が入っていると、接続せず警告します。メールの送信・削除・下書き作成、予定の作成はしません。
- 「概要」には件数と、直近のメール件名・差出人、今日の予定の題名と時刻だけを出します（本文は取得しても捨てます）。ログ・Slack 通知・チャット・エージェントのプロンプトには出しません。オーナーだけが見られ、家族（ゲスト）ログインには出ません。取得結果はメモリ上に最大 1 分だけ持ち、ファイルには残しません。
- 今回エージェントには MCP を付けていません（ダッシュボードのカード専用の経路）。トークンと設定ファイルはエージェントからも読めません。
- 手順
  1. オーナーの PC のブラウザで、読み取り専用の権限だけで Google の認可を行う（コンテナ内ではブラウザ認可をしません）。
  2. できたトークンファイルを NAS の専用フォルダへ置き、コンテナにマウントする（`compose.override.example.yaml` の例）。
  3. `config/private-mcp.yaml` を `config/private-mcp.example.yaml` から作り、`private: true`・`allowed_accounts`・MCP サーバーの起動コマンドと一覧を取るツールを書く（Gmail / カレンダーごとに `command` / `args` / `tool` / `arguments`。`arguments` では `{today_start}` `{today_end}` が使えます）。トークン JSON には `"account": "<許可リストと同じアカウント>"` を足します。`mcp` パッケージは任意の依存で、無くても本体は動きます。
  4. `fleet.yaml` に `private_mcp: {enabled: true, services: [gmail, calendar]}` を書く。
- 無効にするには `enabled: false` にする（または `private-mcp.yaml` かトークンを消す）。

### スペース（Work / Personal / Family）

画面のいちばん上で **Work・Personal・Family** の 3 つに分かれ、その下にそれぞれのタブが並びます。

| スペース | 主な中身 | 動かす場所 |
|---|---|---|
| 💼 Work | タスク・WBS・定例・勤怠・営業・記録 | 会社 PC |
| 🌱 Personal | 自分のタスク（Work と同じ仕組み・データは別）・論語・プライベートのメール/予定 | 自宅 NAS |
| 🏡 Family | 家事ボード・クレジット精算 | 自宅 NAS（Personal と同じコンテナ） |

設定・要望・使い方はどのスペースにも出ます。

- **どのスペースを出すか**は `config/fleet.yaml` の `space:` で決めます（環境変数 `NAKAMA_SPACE=personal,family` でも可。こちらが優先）。**書かなければ全スペースを表示**します（分ける前と同じ動き）。
- 出していないスペースのタブ・通知（残業・定例・WBS など）・定期実行は出ません。
- 出しているスペースのあいだは、上の切り替えでその場で移れます。別のサーバーで動いているスペースは、URL を `space_links` に書くと切り替えから開けます。

  ```yaml
  # 会社 PC
  space: work
  # 自宅 NAS（1 つのコンテナで Personal と Family）
  space: [personal, family]
  space_links:
    work: https://work-pc.example:8765   # 届く場所にあるときだけ
  ```

- 家族は今までどおり**ゲスト用パスワード**でログインします。見えるのは `NAKAMA_UI_GUEST_TABS` のタブ（例: `kaji,credit`）だけで、ほかの API はサーバーが断ります（下の「家族などに画面を見せる」）。
- コードも同じ分け方です: `nakama/work/`・`nakama/personal/`・`nakama/family/` に各スペースだけの機能、`nakama/` 直下は共通部分（タスク・ノート・通知・チャット・画面など）。

### Personal タブ（個人用の機能・任意）

Personal スペースのホーム（「概要」タブ）には、使う人ごとに好きな機能を持たせられます。`config/fleet.yaml` で機能を有効にするとタブが増えます。

1. `config/fleet.yaml` に機能名のブロックを書き、`enabled: true` にする。

   ```yaml
   <機能名>:          # 機能ごとのキー（各機能のコードが読む）
     enabled: true    # 必須。false か未記入ならタブは出ない
     # 機能固有の設定はここに
   ```

2. Nakama を再起動すると、その機能のスペース（論語は Personal、家事・精算は Family）にタブが出ます。

- 個人データは `workspace/` の下（Git 対象外）に置かれます。設定ファイル `config/fleet.yaml` もコミットされません。
- 新しい機能を足すときは、コードを `nakama/<スペース>/` に置き、画面の `TABS` に `feature: "<機能名>"` を付けたタブを追加して、そのスペースのグループ（`g-personal` / `g-family` など）に並べます。サーバー側は `nakama/spaces.py` の `FEATURE_SPACE` に機能名とスペースを足します。

#### 家の計画（`house`・Family）

Family に **家の計画** タブを足します。NAS の書類フォルダ（契約書・見積・図面など）を見ながら、2 人で予定・ToDo とメモを管理します。

- **書類**：フォルダをツリーで表示します。PDF と画像は画面の中で開き、それ以外はダウンロードします。フォルダは**読み取り専用**でマウントし、アプリから書類を変えることはありません。フォルダの外のファイル（`..`・シンボリックリンク・隠しファイル）は開けません。
- **ToDo**：やること・期日・担当（家事ボードの 2 人、または 2 人）・状態・関連する書類・メモ。期日を過ぎたもの・7 日以内のものを上に出します。
- **メモ**：全体へのメモと、書類ごとのメモ。
- **🤖 書類から ToDo を整理**：書類の一覧で**チェックを入れた書類だけ**を Claude が読み（PDF・画像、1 回 10 件まで。画像はサーバーで長い辺 1600px に縮めてから送ります）、期限・担当・根拠の書類つきの ToDo 候補を出します。候補はまだ保存されず、チェックしたものだけ「ToDo に追加」で入ります。チェックしていない書類は送りません。書類に書かれた日付だけを期日にします。費用はコストタブに「house-organize」で記録（モデルは `house.ai_model`、既定は Opus）。2 人とも使えます。
- 誰がいつ変えたかは、ログインから自動で記録します（`workspace/house/history.jsonl`）。データは `workspace/house/board.json`（Git 対象外）。
- 家族のログインで使うには、`.env` の `NAKAMA_UI_GUEST_TABS` に `house` を足します。

```bash
# .env（パスに空白や記号があるときは " で囲む）
NAKAMA_HOUSE_DOCS_DIR="/volume1/share_drive/<共有フォルダ>/<物件名>"
NAKAMA_UI_GUEST_TABS=credit,rongo,devreq,kaji,house
```

```yaml
# config/fleet.yaml
house:
  enabled: true
  # label: "家の計画"      # タブの見出し
```

`.env` を変えたあとは `sudo docker compose up -d` で作り直します（マウントが増えるため）。

#### MTG Tracker（`mtg`）

Personal の「ホーム」に **MTG** タブを足し、NAS で別に動かしている MTG Tracker をこの画面の中（iframe）で開きます。オーナーだけに出ます（家族のログインにはタブも URL も出ません。`/api/mtg` は 403）。nakama は中身を中継せず、ブラウザが直接 MTG Tracker を読みます。

```yaml
# config/fleet.yaml
mtg:
  enabled: true
  url: "https://<NAS名>.<tailnet名>.ts.net:8443/"
```

- URL は **https** にしてください。https で開いた nakama の中に http のページは表示できません（ブラウザが mixed content として止めます。そのときは「新しいタブで開く」だけ出ます）。
- MTG Tracker を https で出すには、NAS で `sudo /var/packages/Tailscale/target/bin/tailscale serve --bg --https=8443 http://127.0.0.1:8088`（443 は DSM が使っているので 8443）。自分の端末（NAS 本体の Tailscale）からだけ届き、家族用の `family` 端末からは届きません。
- MTG Tracker にはログインがありません。守っているのは Tailscale だけなので、家族用の入口（home-gateway）には足さないでください。

#### NAS の状態（`sysmon`）

Personal の「概要」に、NAS の CPU・メモリ・ディスク・LAN（上り/下り）のグラフと、NAS で動かしているサービスのリンク一覧を出します（オーナーだけ。家族のログインには出ません）。`fleet.yaml` に `sysmon: {enabled: true}` を書くと有効になり、`interval`（採取間隔の秒）・`disks`・`net_interface`・`proc_root` で調整できます（`config/fleet.example.yaml` 参照）。値は標準ライブラリで `/proc` から取り、メモリ上に直近の履歴だけ保持します。Docker のままではコンテナ自身の値になるため、`compose.override.example.yaml` のとおり `/proc` と `/` を読み取り専用でマウントして `proc_root` / `disks` を指定してください。サービスは `config/services.json`（Git 対象外。`config/services.example.json` が見本）に `name` / `description` / `url` / `check`（`host:port`。入れると稼働中/停止を表示）を書きます。登録に誤りがある行は「不明」になり、画面全体は壊れません。docker.sock は使いません。

#### 家事ボード（`kaji`）

家のホワイトボード（行＝家事、列＝月〜日、右端に Done 列）を画面に再現し、同じ動きで計画と実績をつけます。

1. **計画する**: 人（例: kei / yuka）を選び、🧲 計画 でマスを押して磁石を置く（数字＝見込みの分）。
2. **やったら**: その磁石を右の **Done 列へドラッグ**。マスに K / Y が書かれ、磁石は Done 列に移ります。磁石をタップすると「やった人（ふたりも可）・日・実際の分」を変えて完了にできます。別の日のマスへドラッグすると予定の変更です。
3. **予定外にやった分**は ✏️ 書く でマスに K / Y を直接書きます。
4. 🧽 消す で印・磁石を消せます。Done 列の磁石を消すと「完了の取り消し」になり、計画に戻ります。
5. **新しい週**は「＋ 週を追加」で作ります。前週に残った磁石（やらなかった計画）は持ち越されます（点線の枠で表示）。「前週の計画をすべてコピー」「空で始める」も選べます。

- **証跡**: 記入と磁石のひとつずつに「誰が・いつ」が残ります（ログインしたユーザー名をサーバーが付ける。画面から書き換えることはできません）。マウスを乗せると表示されます。週ごとの「更新履歴」には、誰が・いつ・何をしたか（計画・完了・変更・取り消し・写真のアップなど）が追記されていきます。週を削除しても履歴は残ります。
- 入力は少し後に自動で保存されます。2 人が同時に直したときは、あとから保存した側に「読み込み直して」と出ます（上書きで消えないように）。
- 下に、その週と累計（計画の達成率・回数・時間・家事ごとの割合・週ごとの推移）が出ます。時間は Done 列に移った磁石の合計です（ふたりでやった分は半分ずつ）。
- **実物のボードの写真**も使えます。「📷 写真」で上げ（ブラウザで約 1800px の JPEG に縮めて送ります）、「🤖 写真から読み取る」を押すと、Claude が写真を読んでボードに書き込みます（30〜60 秒。API 換算の費用はコストタブに「kaji」として記録）。マスの磁石は計画、Done 列の磁石は完了として読みます。「↩ 読み取り前に戻す」で元に戻せます。
- データは `workspace/kaji/weeks/<月曜日>.json`、写真は `workspace/kaji/photos/`、履歴は `workspace/kaji/history/<月曜日>.jsonl`。週の削除はオーナーだけができます。
- 家族にも使ってもらうには、`.env` の `NAKAMA_UI_GUEST_TABS` に `kaji` を足します（下の「ゲスト用パスワード」）。

#### 今朝のサマリー（`morning`・Personal のホーム）
毎朝 asa が、Personal のエージェントの「朝のチェック」と MTG Tracker の数字をまとめて、Personal ホームのいちばん上に出します。

1. asa が `morning.agents`（既定: kabu・kakei・gakusha）に、それぞれの AGENT.md の「## 毎朝のチェック」を頼みます。各エージェントは必要なら research に検索を依頼します（依頼文に個人の数字は入れません）。
2. MTG Tracker のフォルダ（`.env` の `NAKAMA_MTG_DIR`。読み取り専用でマウント）から、コレクション評価額、持っているカードの大きな値動き（±5% 以上・¥300 以上）、自分のデッキのフォーマットのメタの変化、デッキ／コレクションへのアドバイス、未読の共有記事、最近の大会を拾います（Claude は使いません）。
3. asa が 1〜2 行の「ひとこと」と、株・家計・論文・MTG の要点（全体 20 行以内）にまとめます。各エージェントの元の答えは、カードの下に折りたたんで見られます。

```yaml
morning:
  enabled: true
  schedule: "30 6 * * *"
  agents: [kabu, kakei, gakusha]
  mtg: true
  monthly_budget_usd: 15     # 超えたらその月は作らない（費用は costs.jsonl に morning-<名前> で記録）
```

- 「今すぐ作る」でいつでも作り直せます（1〜3 分）。結果は `workspace/morning/<日付>.json`。
- 朝のチェックの中身は各エージェントの AGENT.md の「## 毎朝のチェック」、まとめ方は `agents/asa/AGENT.md` の「## Personal の朝のサマリー」です。好みは各 LOCAL.md に書けば反映されます。
- **株価**：kabu の朝のチェックの前に、サーバーが Yahoo Finance の chart API（キー不要・非公式）から株価を取り、表にして kabu に渡します。銘柄は `agents/kabu/LOCAL.md` の表の `9434.jp` / `nvda.us` / `(PEP)` から拾います（絞りたいときは `## 株価を取る銘柄` に並べる）。外に出るのは銘柄コードだけで、保有数・取得単価は出ません。取れなかった銘柄は「取得できなかった銘柄」として kabu に伝わります。
- 学者（gakusha）は `agents/gakusha/LOCAL.md` に興味のあるテーマ・自分の背景・読んだ論文を書くと、毎日 1 本選んで解説します。

### 家族などに画面を見せる（Tailscale の入口の後ろに置く・任意）

画面を Tailscale 経由でほかの人に使ってもらうときは、Nakama のコンテナはそのままにします。そのうえで、**共有用の Tailscale の入口（別のコンテナ）**から、ホストに公開しているポートへ転送します。入口だけを相手に共有すれば、相手からは入口に並べたアプリしか見えません。ホストやほかのサービスには届きません。

Nakama 側でやることは 2 つだけです。

1. ホストのポートを、`0.0.0.0` に公開する（`compose.override.example.yaml` の `ports: "8766:8765"`）。`127.0.0.1:` で公開しているポートには、ほかのコンテナから届きません。
2. `.env` の `NAKAMA_UI_ALLOW_HOSTS` に、入口の名前（`<入口>.<tailnet名>.ts.net`）と `host.docker.internal` を足して、`docker compose up -d` を実行する。足さないと、画面が 403（host not allowed）を返します。

入口が Tailscale でつないでくるので、画面のパスワードは今までどおり必要です。

**相手に一部のタブだけ見せる（ゲスト用パスワード）**: `.env` に `NAKAMA_UI_GUEST_PASSWORD`（自分のパスワードとは別のもの）と、見せるタブ `NAKAMA_UI_GUEST_TABS`（カンマ区切り。既定は `credit`。使えるのは `credit`・`rongo`・`devreq`・`kaji`）を書いて、`docker compose up -d --force-recreate` を実行します。

- このパスワードでログインした人には、指定したタブだけが表示されます。ナビ、チャット、メモは出ません。
- サーバーも、ほかの API をすべて 403 で拒否します。なので、URL を書き換えても見られません。
- 相手にはゲスト用のパスワードを伝えてください。
- ログインは画面のログインページで行い、その端末では 90 日間ログインしたままになります。右上の名前を押すとログアウトできます。`.env` のパスワードを変えると、そのパスワードでログインしていた端末はすべてログアウトされます。
- 右上には、ログインのときに入力したユーザー名が出ます。色と、まだ一度もログインしていない人の表示名は、`config/fleet.yaml` で変えられます（書かなくても動きます）。
  ```yaml
  ui_users:
    owner: {name: "自分の名前", color: blue}     # blue | pink | green | orange | purple | gray
    guest: {name: "相手の名前", color: pink}
  ```
  Family に「要望」タブを出したいときだけ、`owner` に `family_devreq: true` を足します（書かないと Family には出ません）。
- ゲスト用のパスワードがあるときは、クレジット精算の月を確定するのに、2 人とも「承認する」を押す必要があります。承認のあとで振り分けが変わると承認は外れるので、もう一度押してください。

### 自動テストと自動デプロイ（NAS・任意）

- **自動テスト（CI）**：PR と `main` へのプッシュのたびに、GitHub Actions が `pytest` を回します（`.github/workflows/ci.yml`）。結果は PR の画面に出ます。
- **自動デプロイ（CD）**：NAS が数分おきに `scripts/nas-autodeploy.sh` を実行し、`main` に新しいコミットがあって GitHub のテストがすべて通っていれば、取り込んで作り直します（`docker compose up -d --build`）。
  - GitHub から NAS に入る道は作らず、秘密情報も GitHub に預けません。NAS から GitHub を見に行くだけです。
  - テストが失敗・実行中のコミットは反映しません。NAS 側でファイルを直接変更していたら反映しません。作り直しに失敗したら直前のコミットに戻し、同じコミットは繰り返しません。
  - `.env`・`config/`・`workspace/` には触れません。記録は `logs/autodeploy.log` です。
  - Synology の Docker はマウント先のフォルダを自動で作らず、無いとコンテナが起動しません。そのため毎回の実行と作り直しの直前に、`compose.yaml` のマウント先で足りないフォルダ（NAS のボリューム内・リポジトリ内のみ）を、リポジトリの所有者で作ります。作ったときは `created missing bind-mount folder …` とログに出ます。ファイルのマウント（名前に `.` を含むもの）は作らず、ログに出すだけです。

Synology での設定（1 回だけ）:

1. DSM の **コントロールパネル > タスクスケジューラ > 作成 > 予約タスク > ユーザー定義のスクリプト**
2. 全般：タスク名は自由（例 `auto-workflow-deploy`。スクリプトは名前を見ません）、ユーザー **root**、「有効」にチェック
3. スケジュール：**毎日実行**、時間は 最初の実行時間 `00:00`・頻度 **5 分ごと**・最後の実行時間 `23:55`
4. タスク設定 > ユーザー定義のスクリプト：
   ```
   sh /volume1/docker/auto_workflow/scripts/nas-autodeploy.sh
   ```
5. OK で保存（root で実行する警告は OK。docker をパスワードなしで動かすのに root が必要です）。一覧で選んで **実行** を押し、`logs/autodeploy.log` を確認する（新しいコミットがなければ何も書かれません）

反映されたかの確かめ方:

- 画面の一番下に「版 <コミットの先頭 7 文字>・反映 <時刻>」が出ます。GitHub の `main` の最新コミットと同じなら反映済みです（手で作り直した直後は「版 手動ビルド」と出ます）。
- マージしてから反映までは、テストの時間（1〜2 分）と、次にタスクが動くまで（最大 5 分）がかかります。
- ログ: `tail -n 20 /volume1/docker/auto_workflow/logs/autodeploy.log`。`deploying A -> B` のあと `deployed B` が出ていれば成功です。反映しなかったときは、その理由（テスト失敗・NAS 側の変更・作り直しの失敗）が書かれます。

止めたいときは、タスクスケジューラでこのタスクを無効にします。

**リポジトリを非公開（private）にするとき**: 公開リポジトリならトークンなしで動きますが、非公開にすると、NAS が GitHub を読むのにトークンが要ります。**先にトークンを置いてから**非公開にしてください（逆にすると自動デプロイが止まり、直すのに NAS で手作業が要ります）。

1. GitHub の Settings > Developer settings > **Fine-grained tokens** で作る。Repository access は **このリポジトリだけ**、権限は **Contents / Metadata / Checks / Pull requests を Read-only**（書き込みは付けない）。
2. NAS の `.env` に `GITHUB_READ_TOKEN=<トークン>` を書き、`sudo docker compose up -d --force-recreate`（要望タブの「PR がマージされたか」の確認に使う）。
3. 自動デプロイは同じ `.env` から読みます（`scripts/git-credential-env.sh` 経由で git に、標準入力で curl に渡すので、コマンドライン（ps）には出ません）。設定は不要です。
4. GitHub で非公開に切り替え、次の自動デプロイの記録（`logs/autodeploy.log`）にエラーが出ていないか確かめる。
5. devbox（要望の実装）は `secrets/github-token` で clone もします。このトークンに **Contents: Read and write** と **Pull requests: Read and write** が付いていれば、そのまま動きます。

- GitHub Free のまま非公開にすると、`main` のブランチ保護（PR 必須など）は効かなくなり、Actions も月 2,000 分の無料枠の対象になります（公式: GitHub Docs「About protected branches」「About billing for GitHub Actions」）。

### 要望の要件定義（Claude が定期的に読む・任意）

要望タブの要望を、Claude が朝・昼・夜に読んで、要件（対応案・規模・決めてほしいこと・やること・受け入れ条件）を書きます。コードには触りません。

```yaml
# config/fleet.yaml
devreq:
  triage:
    enabled: true
    # schedule: "0 * * * *"   # 既定: 毎時 0 分
    # max_per_run: 5                 # 1 回に読む件数の上限
    # model: claude-sonnet-5-5
```

設定したら `sudo docker compose restart` します（スケジュールは起動時に読み込まれます）。

- 読むのは、状態が「オープン・一部対応・要相談」で、まだ読んでいない要望か、要望文や「指示」が前回から変わった要望だけです。
- 決めてほしいことがあれば、状態を「要相談」にします。「指示」欄に答えると、次の回で要件を書き直し、質問がなくなれば「オープン」に戻します。
- 要件に納得したら、状態を「**着手OK**」にします（オーナーだけ）。将来の実装エージェントは、着手OK の要望だけを扱う予定です。
- Claude に渡すのは、その要望 1 件の文章と「指示」、それにアプリの構成（公開コードのタブ名・モジュール名）だけです。ほかの要望やデータは渡しません。
- 要望タブの「今すぐ設計」ボタンで、要件定義（設計）をすぐに実行することもできます。

### 改善ループ（設定 > 改善ループ）

- タブを開くたびに、日時・スペース・タブ id だけを `workspace/usage/YYYY-MM.jsonl`（機械向け）と `YYYY-MM.md`（読む用）に残します。中身や検索語は残しません。どちらも git の管理外です。
- 3 日ごと（毎日 9:00 に確認）に、Claude が直近の利用回数・時間帯・よくあるタブ移動と、過去の評価を読んで改善案を 3〜5 件作ります。最初の 1 回は、履歴が 3 日分たまってから作ります。
- 案ができると、エスカレ欄の「要対応」に評価の依頼が出ます。各案を ★1〜5・採用／見送り・コメントで評価し、ループ自体（★・注文・間隔 1〜14 日）も評価します。
- 「採用」にした案は要望に起票され、要件定義（上記）の流れに乗ります。評価とコメントは次の案づくりに渡し、間隔は利用者の指定（空欄なら Claude の提案）に合わせます。
- 止めるときは fleet.yaml に `improve: {enabled: false}` と書きます。

### 要望の実装（devbox が下書き PR を作る・任意）

「着手OK」にした要望を、別コンテナ（devbox）の Claude が実装し、テストとレビューを通してから **下書き PR** を出します。マージはいつも人が行います。

```
要望 → 要件定義（Claude・朝昼夜） → オーナーが「着手OK」 → devbox: 実装 → テスト → レビュー → 下書き PR → オーナーがマージ → 自動デプロイ
```

- 実行は毎晩 1:20（`devreq.implement.schedule`）。要望の行の「実装する」ボタンですぐに渡すこともできます。
- devbox には家計などのデータ・`config/`・`.env` を入れません。見えるのは、受け渡し用のフォルダ（`workspace/devq/`）、自分用のリポジトリのクローン（`devbox/`）、`secrets/` だけです。
- Claude は権限のないユーザーで動き、使えるのはファイルの読み書きと `pytest`・`git diff` だけです。GitHub トークンは root だけが読めるファイルに置き、push と PR 作成は devbox の本体（Claude ではない）が行います。
- `.github/` と `scripts/nas-autodeploy.sh` は変更させません。`Dockerfile` などの変更は、PR に「慎重に見てほしいファイル」として出します。
- `secrets/forbidden.txt` に書いた語（名前・口座・ブランドなど、1 行 1 語）が差分や PR の文面に入っていたら、出しません。
- テストかレビューが通らなければ、指摘を Claude に戻して直させます（既定 3 回まで）。それでも駄目なら要望を「要相談」に戻し、理由をメモに書きます。
- main はブランチ保護（PR 必須・CI 必須）にしておいてください。トークンでも main には直接書けなくなります。

**GitHub トークン**：Fine-grained token、リポジトリはこのリポジトリだけ、権限は Contents と Pull requests の Read and write だけ（期限は最長 1 年）。

**NAS での設定（1 回だけ）**

```bash
cd /volume1/docker/auto_workflow
mkdir -p secrets workspace/devq devbox                 # sudo なしで（Synology はマウント先を自動で作らない）
sudo sh -c 'umask 077; cat > secrets/github-token'     # トークンを貼って Enter、Ctrl+D
sudo sh -c 'umask 077; cat > secrets/forbidden.txt'    # 出してはいけない語を 1 行ずつ、Ctrl+D（任意だが推奨）
sudo chown root:root secrets/github-token secrets/forbidden.txt
echo 'COMPOSE_PROFILES=devbox' >> .env
sed -i '/^devreq:/a\  implement:\n    enabled: true' config/fleet.yaml   # devreq: の下に implement を足す
grep -A5 '^devreq:' config/fleet.yaml                  # triage と implement が並んでいれば OK
sudo docker compose up -d --build
sudo docker compose logs devbox --tail 20              # "waiting for jobs" が出れば準備完了
```

Synology では、`compose.override.yaml` の devbox にも `group_add: ["101"]` を足してください（アプリと同じ。ないと「could not create work tree dir '/work/repo': Permission denied」で失敗します。`compose.override.example.yaml` 参照）。`cat >` の 2 行は 1 行ずつ実行し、入力のあと Ctrl+D で終えます（まとめて貼ると、後ろの行までファイルに入ってしまいます）。要望タブに「devbox: 待機中」と出れば動いています。`fleet.yaml` の `devreq.implement` では `schedule`・`model`・`budget_usd`（1 件あたりの上限）・`rounds`（直す回数）を変えられます。

## 7. コネクタを追加する

コネクタは「エージェントがどこからデータを取るか」の切り替えスイッチです。既定は全部 `local`（`workspace/` のファイル）です。

**手順（例：メールを Gmail の MCP サーバーにする）**

1. **サーバーを登録する**: `config/mcp.json` に追加します。秘密の値は `${VAR}` と書いて、実際の値は `.env` に置きます。
   ```json
   { "mcpServers": {
       "gmail": { "type": "stdio", "command": "npx", "args": ["-y", "<使う MCP パッケージ>"],
                  "env": { "GMAIL_OAUTH_TOKEN": "${GMAIL_OAUTH_TOKEN}" } } } }
   ```
2. **切り替える**: `config/fleet.yaml` を `connectors: { mail: mcp:gmail }` にします。
3. **送信を塞ぐ**: メールを扱うエージェントに `disallowed_tools: ["mcp__gmail__send_email"]` を足します。ツール名はサーバーによって違うので、`logs/runs/` のトレースで確認してください。
4. **確認する**: `python -m nakama run henji --dry-run` を実行し、`mcp=['gmail']` と表示されれば OK です。

- MCP サーバーは、そのコネクタを使うエージェントにだけ渡されます（Henji には mail だけ、Furiwake には crm だけ）。
- `npx` で起動するサーバーには Node.js が必要です（Docker イメージには入っています）。
- サブスクのトークン（`setup-token`）では、claude.ai 側のコネクタは使えません。自分で MCP サーバーを用意してください。

## 画面に浮かぶ 3 つのボタン

どの画面でも右下に 🔄 更新・Claude 風アイコンのチャット・📝 メモの 3 つが浮かびます（下部ナビより上）。

- ドラッグで好きな場所へ動かせます。位置はこの端末だけに保存されます。弾くとまっすぐ進み、画面の端で跳ね返って、徐々に止まります（「視差・動きを減らす」設定の端末では跳ね返らず端で止まります）。
- 更新: いまのタブを読み直します。
- チャット / メモ: 利用者は 3 種類で、会話とメモは互いに見えません。オーナー（オーナーのパスワード）、家族（ゲスト用パスワードのログイン。どの端末でも同じ履歴）、ゲスト（ログインなしで `/guest` を開いた人。初回にサーバーが端末ごとの ID を Cookie（HttpOnly）で発行し、localStorage にも控えます。履歴は端末に紐づき、Cookie を消すと元の履歴には戻れません）。ゲスト画面にはチャットとメモのボタンしか出ません。
- どれも暗号化して保存され、90 日で自動削除されます。オーナーの画面からは見られません。チャットはリポジトリや仕事のデータを読めず、使い方と一般的な相談だけに答えます。1 日の回数は `NAKAMA_GUESTCHAT_DAILY`（初期 30、利用者ごと）、全体の上限は `NAKAMA_GUESTCHAT_GLOBAL_DAILY`（初期 300）、接続元 IP ごとの上限は `NAKAMA_GUESTCHAT_IP_DAILY`（初期 100/日）と `NAKAMA_GUESTCHAT_IP_PER_MIN`（初期 10/分）で変えられます。
- 暗号化の鍵は初回に自動生成されます（既定 `userkey/userstore.key`、権限 600、git 管理外）。バックアップ対象から外すため、`.env` の `NAKAMA_USERKEY_DIR` に、バックアップ・同期の対象外で、リポジトリの外にある NAS のフォルダを指定してください。
- 暗号方式: 依存を増やさない方針のため標準ライブラリだけで実装しています（HMAC-SHA256 のカウンタ式ストリーム＋ encrypt-then-MAC。改ざんされたファイルは読みません）。`cryptography` パッケージが使えるようになれば AES-GCM に置き換えるのが望ましいです。

## 8. 困ったとき

| 症状 | 確認すること |
|---|---|
| 何も起きない | 画面の「最終成功」の時刻。`trigger_paths` に新しいファイルがなければスキップされるのは正常です |
| `auth=... (未設定)` | `.env` の `ANTHROPIC_API_KEY` か `CLAUDE_CODE_OAUTH_TOKEN` |
| `organization requires remote managed settings` | 会社が Claude Code を一括管理しています。個人のキーでは動かない可能性が高いので、情シスに相談するか、家の PC / NAS で動かしてください |
| 書き込みが拒否される | `config/fleet.yaml` のそのエージェントの `writes:` |
| 下書きの質がいまいち | まず `knowledge/` を充実させる → それでもダメなら変更依頼 |
| 詳しく知りたい | `logs/nakama.log`（全体）と `logs/runs/<日付>/*.jsonl`（1 回分の全やり取り） |
