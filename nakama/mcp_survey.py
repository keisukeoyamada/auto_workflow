"""The MCP survey memo for the 「メルカリ等の MCP」 request, saved into that request's `research` (owner only).

No MCP is installed or configured by this; it only stores text. Sources are the maintainers' repositories as the
author remembers them: this memo was written WITHOUT network access, so nothing below was re-checked online.
"""
from __future__ import annotations

from . import devreq

MEMO = """\
# MCP 調査メモ（メルカリ＋既存連携）
状態: 【未確認】作成時は外部へ接続できず、下の名前・提供元は記憶ベース。最終更新日・現在の保守状況は未確認。組み込む前に各取得先（GitHub）で確認すること。MCP の導入・設定変更はしていない。

## 結論（メルカリ）
- 使える MCP は「確認できていない」。公式 MCP・公開 API は把握しておらず、出典（リポジトリ URL）を示せる非公式 MCP も、今回は見つけられていない。
- 取得先の探し方: GitHub で「mercari mcp」を検索 / github.com/modelcontextprotocol/servers の一覧 / 各 MCP レジストリ。
- もし非公式のブラウザ自動操作型があっても、ログイン情報の預け入れ・規約違反・アカウント停止のリスクが大きく、おすすめしない。

## 一覧
| サービス | MCP 名（提供元／取得先） | 最終更新 | できること | 認証 | 規約・リスク | Docker | おすすめ |
|---|---|---|---|---|---|---|---|
| メルカリ | 確認できず（出典なし） | - | 非公式のみ想定：閲覧・出品・コメント | ログイン預け入れ／セッション流用 | 規約違反・停止・乗っ取りの恐れ大 | Node＋ブラウザ必要 | 見送り |
| Gmail | google_workspace_mcp（taylorwilsdon／GitHub）ほか。要確認 | 未確認 | 読み取り・下書き・送信 | OAuth | API 範囲内。送信権限は絞る | Python/Node 追加 | 条件付き（読み取り＋下書きのみ） |
| Google カレンダー | 上と同じ google_workspace_mcp ほか。要確認 | 未確認 | 予定の読み取り・作成 | OAuth | 小さい | 同上 | 条件付き（読み取り中心） |
| Slack | Slack 公式の MCP サーバー（Slack 提供）／旧 modelcontextprotocol/servers の slack。要確認 | 未確認 | 読み取り・投稿 | Bot トークン（OAuth） | 投稿は公開に当たる | Node | 条件付き（work 側のみ） |
| Planner | ms-365-mcp-server（Softeria／GitHub）。要確認 | 未確認 | タスクの読み取り・更新 | Microsoft Entra OAuth | 組織の許可が必要 | Node | 条件付き（許可しだい） |
| Obsidian | mcp-obsidian（MarkusPfundstein／GitHub）。要確認 | 未確認 | ノートの読み書き | プラグイン用キー | 外部送信なし。低い | 既存の保管庫連携で足りるなら不要 | 組み込む（先に既存連携で足りるか確認） |

## 追加サービス
- 質問への回答でサービス名が増えたら、この表に行を足す。現時点で追加はなし。

## 設定の扱い
- 切替は既存の mcp_gui.py（work / private 別の git 管理外ファイル）で行える形。仕事用と私用は混ぜない。
- 認証情報は git 管理外の設定にだけ置き、ここにも書かない。

## 書き込み系の運用案（下書き → 本人確認 → 実行）
- メルカリの出品文・コメント返信案、メール、Slack 投稿は、このアプリでは下書きタブに保存するところまで。
- 本人が内容を確認し、公開・送信は本人が各サービス上で行う。アプリ自身は外部へ書き込まない。

## 次の一手
- 組み込みたいものを選び、別要望として起票する。家族（ゲスト）画面には出さない。
"""

def find_request(rows: list[dict] | None = None) -> dict | None:
    """The request that mentions メルカリ and MCP (エムシーピー counts as MCP)."""
    for r in devreq.load() if rows is None else rows:
        t = str(r.get("text", "")).lower()
        if "メルカリ" in t and ("mcp" in t or "エムシーピー" in t):
            return r
    return None


def save(rid: str | None = None) -> dict | None:
    """Store the memo on the request (found by its text when no id is given). Idempotent; None if no such request."""
    if rid is None:
        row = find_request()
        if row is None:
            return None
        rid = row["id"]
    return devreq.set_research(rid, MEMO)
