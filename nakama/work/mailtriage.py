"""Mail triage for the Outlook import: every mail gets a summary, a needs-reply judgement and (when needed) a draft.

Flow (Work only; the Outlook side stays read-only):
  outlookmail.fetch() writes inbox files with `status: triage`
  -> triage() asks Claude once per mail (no tools) -> front matter gets summary / needs_reply / priority / reason,
     status `reply` (needs a reply, draft in workspace/mail/drafts/D-<id>.md) or `info` (no reply needed)
  -> the owner corrects it in the 受信 tab: 返信不要 / 返信が必要 / edits the draft / 返信した
  -> each correction is a feedback event (workspace/mail/feedback.jsonl); every LEARN_EVERY events Claude rewrites
     the learned rules (workspace/mail/learned.md). Rules + the latest events go into every triage prompt.
Alert mail (outlook.monitor_folders) comes in as `status: monitor`: no reply judgement. Each one is indexed by
its kind (subject without numbers / ids) into workspace/mail/monitor_kinds.json -> counts per hour, bursts, and
the memos written on earlier mails of the same kind ("what was it last time"); Claude summarises each kind once.
A memo on any mail goes to the 御用聞き (nakama/goyoukiki.py), which shares it with every agent.
Everything here is under workspace/ (git-ignored): mail text never goes into the repository.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import WORKSPACE_DIR, load_fleet

log = logging.getLogger(__name__)

MAIL_DIR = WORKSPACE_DIR / "mail"
INBOX = MAIL_DIR / "inbox"
DRAFTS = MAIL_DIR / "drafts"
FEEDBACK = MAIL_DIR / "feedback.jsonl"
LEARNED = MAIL_DIR / "learned.md"
LEARN_STATE = MAIL_DIR / "learned_state.json"  # how many feedback events the rules already include
MONITOR = MAIL_DIR / "monitor_kinds.json"      # alert kind -> summary, occurrences, memos
MONITOR_HIDDEN = MAIL_DIR / "monitor_hidden.json"  # {"tags": [...], "kinds": [...]} left off the alert board
MONITOR_TAGS = MAIL_DIR / "monitor_tags.json"      # [{"tag": "ウォッチしない", "match": "Developer script exception"}]
NO_WATCH = "ウォッチしない"                          # a tag that is hidden as soon as it is given
TAG_RE = re.compile(r"^\s*(?:\[([^\]]{1,40})\]|【([^】]{1,40})】)")
BURST = 5            # this many of one kind within an hour = a burst (highlighted)
KIND_SUMMARIES = 15  # Claude summaries of new alert kinds per run (the first import can bring dozens of kinds)
DEFAULT_MODEL = "claude-opus-5-5"  # Work: Opus by default
LEARN_EVERY = 5      # rewrite the learned rules after this many new feedback events
EXAMPLES = 8         # latest raw feedback events shown to Claude next to the rules
BODY_MAX = 8000
PENDING = ("triage", "hold")  # hold = imported before triage existed

MONITOR_PROMPT = """あなたはシステム運用の監視担当です。監視・アラートのメール 1 通（同じ種類の代表）を読み、
JSON だけを返します: {"summary": "何のアラートか・考えられる原因・まず確認すること（2〜3 文）"}
同じ種類の過去のメモ（オーナーが書いた原因・対応）があれば、それを踏まえて書く。"""
_lock = threading.Lock()

SYSTEM_PROMPT = """あなたは業務メールの一次仕分け担当です。1 通のメールを読み、JSON だけを返します（前後に文章を書かない）。
{"summary": "2〜3 文の要約（誰が・何を・いつまでに）", "needs_reply": true/false, "priority": "high|normal|low",
 "reason": "返信要否の理由（1 文）", "draft": "返信の本文（action が reply なら必ず。check でも返事をすると話が早いとき（受領・確認中・質問）は書く。none なら空。署名・件名は不要）",
 "action": "reply|check|none", "todo": "オーナーがやること（1 文。action が none なら空）", "due": "YYYY-MM-DD（期限が読み取れるときだけ。なければ空）",
 "escalate": null または {"title": "タスク名（20 字程度）", "ask": "誰に何を頼まれているか", "why": "なぜオーナーの作業になるか", "impact": "放置したときの影響", "next": "最初の一手"}}
escalate の目安（返信だけでは終わらず、オーナーの作業が生まれるときだけ。迷ったら null）:
- 作業・調査・資料作成・設定変更の依頼、障害やトラブルの対応、承認や判断のための準備
action の目安:
- reply: 返信が必要（needs_reply が true なら必ず reply）
- check: 返信は要らないが、オーナーが何か確かめる・登録する・期限までに対応する必要がある（締切のある申込・承認依頼・障害の確認・会議の準備など）
- none: 読めば済む（通知・お知らせ・広告・共有だけ）
判断の目安:
- 返信が必要: 自分（宛先の本人）に質問・依頼・確認・日程調整が来ている、返事を待たれている
- 不要: 通知・広告・メルマガ・自動送信・一斉配信・CC で共有されただけ・お礼だけ
- priority high: 期限が近い、上長や取引先からの依頼、障害・トラブル
返信案は日本語のメールなら日本語、英語なら英語。丁寧で短く、確約できない事（金額・日程の確定など）は確認する形にする。
「学習したルール」と「最近の修正例」があれば、それを最優先で守る（オーナーが直した判断・文面の傾向）。"""

LEARN_PROMPT = """あなたはメール仕分けの改善担当です。オーナーが AI の判断や返信案をどう直したかの記録から、
次回以降に守るべきルールを箇条書きで作り直してください。出力は Markdown の箇条書きだけ（最大 30 行）。
- 「〜からのメールは返信不要」「〜には返信が必要」「返信案は〜のように書く（結論を先に、等）」のように具体的に
- 既存のルールと矛盾する新しい記録があれば、新しい記録を優先して書き換える
- 個人名・メールアドレスはそのまま使ってよい（この出力は手元の PC にだけ保存される）"""


def settings() -> dict[str, Any]:
    raw = dict(getattr(load_fleet(), "outlook", None) or {})
    return {"enabled": raw.get("triage", True) is not False, "model": str(raw.get("model") or DEFAULT_MODEL)}


# ---------- front matter (own tiny parser: values written by outlookmail are JSON-quoted) ----------

def read(path: Path) -> tuple[dict[str, str], str]:
    return _split(path.read_text(encoding="utf-8"))


def read_head(path: Path) -> dict[str, str]:
    """Only the front matter (stops at the closing ---): for scans over every mail, which need no body."""
    lines = []
    with path.open(encoding="utf-8") as f:
        if f.readline().strip() != "---":
            return {}
        for ln in f:
            if ln.strip() == "---":
                break
            lines.append(ln)
    return _split("---\n" + "".join(lines) + "---\n")[0]


def _split(text: str) -> tuple[dict[str, str], str]:
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", text, re.S)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip()
        if v.startswith('"'):
            try:
                v = json.loads(v)
            except ValueError:
                v = v.strip('"')
        meta[k.strip()] = v
    return meta, text[m.end():]


def _q(s: str) -> str:
    # one quoted line; the dashboard's list parser cuts at " #" and strips quotes, so keep those out
    s = str(s).replace("\r", " ").replace("\n", " ").replace('"', "”").replace(" #", " ＃")
    return json.dumps(s, ensure_ascii=False)


def update(path: Path, **fields: str) -> None:
    meta, body = read(path)
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", text, re.S)
    lines = m.group(1).splitlines() if m else []
    for k, v in fields.items():
        val = v if k in ("status", "needs_reply", "priority") else _q(v)  # free text is always quoted
        new = f"{k}: {val}"
        idx = next((i for i, ln in enumerate(lines) if ln.split(":", 1)[0].strip() == k), None)
        if idx is None:
            lines.append(new)
        else:
            lines[idx] = new
    path.write_text("---\n" + "\n".join(lines) + "\n---\n" + body, encoding="utf-8")


def mail_path(mid: str) -> Path:
    if not re.fullmatch(r"M-\d{1,6}", mid or ""):
        raise ValueError("メールの id が不正です")
    p = INBOX / f"{mid}.md"
    if not p.exists():
        raise FileNotFoundError(mid)
    return p


def draft_path(mid: str) -> Path:
    return DRAFTS / f"D-{mid}.md"


# ---------- learning ----------

def _events() -> list[dict[str, Any]]:
    try:
        return [json.loads(ln) for ln in FEEDBACK.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, ValueError):
        return []


def record(kind: str, meta: dict[str, str], **extra: Any) -> None:
    """One correction by the owner: no_reply / needs_reply / edit / replied."""
    MAIL_DIR.mkdir(parents=True, exist_ok=True)
    ev = {"at": datetime.now().isoformat(timespec="seconds"), "type": kind, "from": meta.get("from", ""),
          "from_name": meta.get("from_name", ""), "subject": meta.get("subject", ""),
          "ai_needs_reply": meta.get("needs_reply", ""), "ai_reason": meta.get("reason", "")} | extra
    with FEEDBACK.open("a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def _describe(ev: dict[str, Any]) -> str:
    who = f"{ev.get('from_name') or ''} <{ev.get('from') or ''}>「{ev.get('subject') or ''}」"
    if ev["type"] == "no_reply":
        return f"- {who}: AI は返信が必要と判断 → オーナーは返信不要にした（AI の理由: {ev.get('ai_reason', '')}）"
    if ev["type"] == "needs_reply":
        return f"- {who}: AI は返信不要と判断 → オーナーは返信が必要にした"
    if ev["type"] == "edit":
        return f"- {who}: 返信案を直した\n  AI の案: {ev.get('before', '')[:600]}\n  直した後: {ev.get('after', '')[:600]}"
    if ev["type"] == "replied":
        return f"- {who}: 返信した（AI の判断どおり）"
    if ev["type"] == "escalation":
        made = "AI が作った" if ev.get("by") == "ai" else "オーナーが頼んだ"
        did = "タスクにした" if ev.get("decision") == "task" else "タスクにしなかった"
        return f"- {who}: {made}エスカレ「{ev.get('title', '')}」→ オーナーは{did}"
    if ev["type"] == "rule":
        return f"- ルール（オーナーのメモから・{who}）: {ev.get('rule', '')}"
    return ""


def learned_rules() -> str:
    try:
        return LEARNED.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _ask(prompt: str, system: str) -> str:
    from ..devtriage import _ask_claude

    text, _cost = asyncio.run(_ask_claude(prompt, system_prompt=system, model=settings()["model"]))
    return text


def learn(force: bool = False, ask=None) -> bool:
    """Rewrite learned.md when LEARN_EVERY new events came in since the last rewrite."""
    events = _events()
    try:
        done = int(json.loads(LEARN_STATE.read_text(encoding="utf-8")).get("events", 0))
    except (OSError, ValueError):
        done = 0
    if not events or (not force and len(events) - done < LEARN_EVERY):
        return False
    prompt = (f"## 今のルール\n{learned_rules() or '（まだない）'}\n\n## オーナーの修正の記録（新しい順に最大 40 件）\n"
              + "\n".join(_describe(e) for e in reversed(events[-40:])))
    rules = (ask or _ask)(prompt, LEARN_PROMPT).strip()
    if rules:
        LEARNED.write_text(rules + "\n", encoding="utf-8")
        LEARN_STATE.write_text(json.dumps({"events": len(events), "at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
    return bool(rules)


# ---------- triage ----------

def _prompt(meta: dict[str, str], body: str) -> str:
    from .. import goyoukiki

    rules = learned_rules()
    recent = [d for d in (_describe(e) for e in _events()[-EXAMPLES:]) if d]
    shared = goyoukiki.shared_block(20)
    return (f"## 学習したルール\n{rules or '（まだない）'}\n\n## 最近の修正例\n{chr(10).join(recent) or '（まだない）'}\n\n"
            + (f"## オーナーからの共有メモ（御用聞き）\n{shared}\n\n" if shared else "")
            + ("## これは Teams のチャットメッセージです。返信案はチャット向けに短く（宛名・署名・定型のあいさつなし）\n\n"
               if meta.get("source") == "teams" else "")
            + f"## メール\n差出人: {meta.get('from_name', '')} <{meta.get('from', '')}>\n宛先: {meta.get('to', '')}\n"
            f"CC: {meta.get('cc', '')}\n件名: {meta.get('subject', '')}\n日時: {meta.get('date', '')}\n\n{body[:BODY_MAX]}")


def parse_json(text: str) -> Any:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("Claude の答えに JSON がありません")
    return json.loads(m.group(0))


def parse_answer(text: str) -> dict[str, Any]:
    d = parse_json(text)
    return {"summary": str(d.get("summary") or "").strip(), "needs_reply": bool(d.get("needs_reply")),
            "priority": str(d.get("priority") or "normal") if d.get("priority") in ("high", "normal", "low") else "normal",
            "reason": str(d.get("reason") or "").strip(), "draft": str(d.get("draft") or "").strip(),
            "action": "reply" if d.get("needs_reply") else (d.get("action") if d.get("action") in ("check", "none") else "none"),
            "todo": str(d.get("todo") or "").strip(), "escalate": _clean_esc(d.get("escalate")),
            "due": str(d.get("due") or "").strip() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(d.get("due") or "").strip()) else ""}


def write_draft(mid: str, meta: dict[str, str], summary: str, draft: str) -> Path:
    DRAFTS.mkdir(parents=True, exist_ok=True)
    subj = meta.get("subject", "")
    head = ["---", f"id: D-{mid}", f"thread_id: {meta.get('thread_id', '')}", "agent: mailtriage", f"in_reply_to: {mid}",
            f"to: {_q(meta.get('from', ''))}", f"subject: {_q(subj if subj.lower().startswith('re:') else 'Re: ' + subj)}", "---"]
    p = draft_path(mid)
    p.write_text("\n".join(head) + f"\n> **要約（送信しない）**\n> {summary}\n\n{draft}\n", encoding="utf-8")
    return p


def draft_text(mid: str) -> str:
    """The reply body of a draft (without the summary block)."""
    try:
        text = draft_path(mid).read_text(encoding="utf-8")
    except OSError:
        return ""
    body = re.sub(r"^---\r?\n.*?\r?\n---\r?\n?", "", text, count=1, flags=re.S)
    return re.sub(r"^(>.*\n)+\n?", "", body).strip()


def triage_one(path: Path, ask=None) -> dict[str, Any]:
    meta, body = read(path)
    ans = parse_answer((ask or _ask)(_prompt(meta, body), SYSTEM_PROMPT))
    mid = path.stem
    if ans["draft"] and ans["action"] in ("reply", "check"):  # check mail gets a draft too when Claude wrote one
        write_draft(mid, meta, ans["summary"], ans["draft"])
    status = {"reply": "reply", "check": "check"}.get(ans["action"], "info")
    update(path, summary=ans["summary"], needs_reply="yes" if ans["needs_reply"] else "no", priority=ans["priority"],
           reason=ans["reason"], status=status)
    if ans["action"] in ("reply", "check"):
        raise_action(mid, ans["action"], ans["todo"] or ans["summary"], ans["due"], ans["priority"])
    if ans["needs_reply"]:
        _write_back(mid, meta, "reply")
    if ans["escalate"] and not esc_path(mid).exists():  # never overwrite one the owner already decided
        write_escalation(mid, {**ans["escalate"], "due": ans["due"]}, by="ai")
    try:
        report_draft(mid, ask, meta=meta, body=body)  # notices asking for a report about one day (q202)
    except Exception:  # noqa: BLE001 - the judgement above stands; the button can retry
        pass
    return {"id": mid, **{k: ans[k] for k in ("needs_reply", "priority")}}


ACTION_ITEMS = WORKSPACE_DIR / "action_items"
ACTION_LABEL = {"reply": "返信", "check": "要確認"}


def action_path(mid: str) -> Path:
    return ACTION_ITEMS / f"mail-{mid}.md"


def raise_action(mid: str, action: str, todo: str, due: str = "", priority: str = "normal") -> Path:
    """Put the mail on 要対応 (workspace/action_items): open until the owner reads / answers it."""
    meta, _ = read(mail_path(mid))
    ACTION_ITEMS.mkdir(parents=True, exist_ok=True)
    p = action_path(mid)
    draft = f"workspace/mail/drafts/{draft_path(mid).name}" if draft_path(mid).exists() else ""
    head = ["---", "status: open", f"owner_action: {'reply' if action == 'reply' else 'check'}",
            f"remind_on: {due or datetime.now().date().isoformat()}", "source: mailtriage", f"priority: {priority}",
            f"related: {mid} / workspace/mail/inbox/{mid}.md{' / ' + draft if draft else ''}", "---"]
    body = [f"# 【{ACTION_LABEL[action]}】{meta.get('subject', '')}", "",
            f"- やること: {todo}", f"- 差出人: {meta.get('from_name', '')} <{meta.get('from', '')}>",
            f"- 受信: {meta.get('date', '')[:16].replace('T', ' ')}" + (f"／期限: {due}" if due else ""),
            f"- 要約: {meta.get('summary', '')}"]
    if draft:
        body.append(f"- 返信案: `{draft}`（受信タブで直して Outlook で返信）")
    p.write_text("\n".join(head + body) + "\n", encoding="utf-8")
    update(mail_path(mid), action_item=p.name, todo=todo)
    return p


# ---------- escalation: a mail that makes work for the owner -> the owner decides whether it becomes a task ----------
ESC_DIR = MAIL_DIR / "escalations"
ESC_FIELDS = ("title", "ask", "why", "impact", "next")
ESC_PROMPT = """あなたは業務メールからエスカレ（オーナーへの作業の持ち込み）を作る担当です。JSON だけを返します。
{"title": "タスク名（20 字程度。動詞で終える）", "ask": "誰に何を頼まれているか", "why": "なぜオーナーの作業になるか",
 "impact": "放置したときの影響", "next": "最初の一手（具体的に）", "due": "YYYY-MM-DD（期限が読み取れるときだけ。なければ空）"}
作業が読み取れないメールでも、確かめるべきことを title にして必ず 1 件作る。日本語で短く。"""


def esc_path(mid: str) -> Path:
    return ESC_DIR / f"{mid}.json"


def _clean_esc(d: Any) -> dict[str, str] | None:
    if not isinstance(d, dict) or not str(d.get("title") or "").strip():
        return None
    out = {k: " ".join(str(d.get(k) or "").split())[:300] for k in ESC_FIELDS}
    out["title"] = out["title"][:80]
    due = str(d.get("due") or "").strip()
    out["due"] = due if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due) else ""
    return out


def load_escalation(mid: str) -> dict[str, Any] | None:
    try:
        return json.loads(esc_path(mid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _esc_action_path(mid: str) -> Path:
    return ACTION_ITEMS / f"mail-{mid}-esc.md"


def write_escalation(mid: str, esc: dict[str, str], by: str) -> dict[str, Any]:
    """Save the escalation (pending until the owner decides) and put it on 要対応 as 【エスカレ】."""
    meta, _ = read(mail_path(mid))
    ESC_DIR.mkdir(parents=True, exist_ok=True)
    data = {**esc, "id": mid, "by": by, "status": "pending", "at": datetime.now().isoformat(timespec="seconds")}
    esc_path(mid).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    ACTION_ITEMS.mkdir(parents=True, exist_ok=True)
    head = ["---", "status: open", "owner_action: escalate", f"remind_on: {esc.get('due') or datetime.now().date().isoformat()}",
            "source: mailtriage", f"related: {mid} / workspace/mail/inbox/{mid}.md", "---"]
    body = [f"# 【エスカレ】{esc['title']}", "", f"- 依頼: {esc.get('ask', '')}", f"- 理由: {esc.get('why', '')}",
            f"- 放置したときの影響: {esc.get('impact', '')}", f"- 最初の一手: {esc.get('next', '')}",
            f"- 元のメール: {meta.get('subject', '')}（{meta.get('from_name', '')}・{meta.get('date', '')[:16].replace('T', ' ')}）",
            "- 受信タブのこのメールで「タスクにする / タスクにしない」を選んでください"]
    _esc_action_path(mid).write_text("\n".join(head + body) + "\n", encoding="utf-8")
    return data


def escalate(mid: str, ask=None) -> dict[str, Any]:
    """⚡ エスカレを作る: ask Claude for one escalation from this mail (the owner asked, so one is always made)."""
    meta, body = read(mail_path(mid))
    esc = _clean_esc(parse_json((ask or _ask)(_prompt(meta, body), ESC_PROMPT)))
    if not esc:
        raise ValueError("エスカレを作れませんでした（Claude の答えにタスク名がありません）。もう一度どうぞ")
    write_escalation(mid, esc, by="owner")
    return detail(mid)


def decide_escalation(mid: str, decision: str, title: str = "", due: str = "") -> dict[str, Any]:
    """The owner's call: task -> one line on the handwritten note (📅 due), dismiss -> closed. Both are learned."""
    esc = load_escalation(mid)
    if not esc:
        raise ValueError("このメールにエスカレはありません")
    if esc.get("status") != "pending":
        raise ValueError("このエスカレはもう判断済みです")
    if decision not in ("task", "dismiss"):
        raise ValueError("decision は task / dismiss")
    meta, _ = read(mail_path(mid))
    title = " ".join((title or esc["title"]).split())[:200]
    if due and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
        raise ValueError("期日は YYYY-MM-DD で")
    if decision == "task":
        from .. import todo_note

        try:
            added = todo_note.add_item(f"{title}（メール「{meta.get('subject', '')[:40]}」から）")
            if due:
                todo_note.set_due(added["line"], added["raw"], due)
        except todo_note.NoteError as exc:  # e.g. todo_note.path not set: nothing is marked decided
            raise ValueError(f"タスクにできませんでした: {exc}") from exc
        esc["task"] = {"section": added.get("section", ""), "due": due}
    esc.update(status=decision, title=title, decided_at=datetime.now().isoformat(timespec="seconds"))
    esc_path(mid).write_text(json.dumps(esc, ensure_ascii=False, indent=1), encoding="utf-8")
    ap = _esc_action_path(mid)
    if ap.exists():
        ap.write_text(re.sub(r"^status: open$", "status: done", ap.read_text(encoding="utf-8"), count=1, flags=re.M), encoding="utf-8")
    record("escalation", meta, decision=decision, title=title, by=esc.get("by", ""))
    return detail(mid)


def report_draft(mid: str, ask=None, meta: dict[str, str] | None = None, body: str | None = None) -> dict[str, Any] | None:
    """If the mail is a notice that asks for a report (outlook.report_assist), draft that report from the day's
    tasks / notes / timesheet and put it where the reply draft goes; it is on 要対応 as 要確認. None = not such a mail."""
    from . import reportassist

    path = mail_path(mid)
    if meta is None or body is None:
        meta, body = read(path)
    rule = reportassist.rule_for(meta, body)
    if not rule:
        return None
    rep = reportassist.draft(meta, body, rule, ask or _ask)
    if not rep["text"]:
        raise ValueError("文面案を作れませんでした")
    write_draft(mid, meta, f"{rule['title']}（対象日 {rep['day']}）の文面案", rep["text"])
    status = read(path)[0].get("status")
    update(path, report=rule["title"], report_day=rep["day"],
           todo=f"{rule['title']}（{rep['day']}）を出す（文面案あり）", **({} if status in ("reply", "done", "skipped", "read") else {"status": "check"}))
    raise_action(mid, "reply" if status == "reply" else "check", f"{rule['title']}（{rep['day']}）を出す。文面案は受信の返信案欄",
                 "", read(path)[0].get("priority") or "normal")
    return {"day": rep["day"], "title": rule["title"], "text": rep["text"]}


def close_action(mid: str) -> None:
    """The owner handled the mail: its 要対応 item is done."""
    p = action_path(mid)
    if p.exists():
        text = p.read_text(encoding="utf-8")
        p.write_text(re.sub(r"^status: open$", "status: done", text, count=1, flags=re.M), encoding="utf-8")


def _write_back(mid: str, meta: dict[str, Any], status: str) -> None:
    """Mirror the decision in Outlook when fleet.yaml asks for it (outlook.mark_read / outlook.reply_category)."""
    if meta.get("source") != "outlook":
        return
    from . import outlookmail

    s = outlookmail.settings()
    cat = s["reply_category"]
    if status == "reply" and cat:
        outlookmail.mark_in_outlook(mid, add_category=cat)
    elif status in ("skipped", "done", "read"):
        outlookmail.mark_in_outlook(mid, read=s["mark_read"], remove_category=cat)


# ---------- alert mail (monitor folders) ----------

def _kinds() -> dict[str, Any]:
    try:
        return json.loads(MONITOR.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_kinds(k: dict[str, Any]) -> None:
    MAIL_DIR.mkdir(parents=True, exist_ok=True)
    tmp = MONITOR.with_suffix(".tmp")
    tmp.write_text(json.dumps(k, ensure_ascii=False), encoding="utf-8")
    tmp.replace(MONITOR)


def index_monitor(ask=None) -> int:
    """New alert mails -> their kind's occurrence list (status monitor -> alert); one Claude summary per new kind.
    Each occurrence also keeps the body variant (outlookmail.alert_variant), which splits a kind by the actual error."""
    from .outlookmail import alert_variant

    kinds, n, asked = _kinds(), 0, 0
    n += _backfill_variants(kinds, alert_variant)
    for p in sorted(INBOX.glob("M-*.md")):
        meta, body = read(p)
        if meta.get("status") != "monitor":
            continue
        k = meta.get("kind") or "(件名なし)"
        row = kinds.setdefault(k, {"summary": "", "folder": meta.get("folder", ""), "seen": [], "memos": []})
        variant = alert_variant(body)
        row["seen"].append([meta.get("date", ""), p.stem, variant])
        row["seen"] = row["seen"][-2000:]
        if not row["summary"] and asked < KIND_SUMMARIES:
            asked += 1
            memos = "\n".join(f"- {m['at']}: {m['text']}" for m in row["memos"][-5:])
            try:
                ans = (ask or _ask)(f"## 過去のメモ\n{memos or '（なし）'}\n\n## メール\n件名: {meta.get('subject', '')}\n"
                                    f"差出人: {meta.get('from', '')}\n日時: {meta.get('date', '')}\n\n{body[:4000]}", MONITOR_PROMPT)
                row["summary"] = parse_answer(ans)["summary"]
            except Exception:  # noqa: BLE001 - leave it for the next run
                pass
        update(p, status="alert", summary=row["summary"], variant=variant)
        n += 1
    if n:
        _save_kinds(kinds)
    return n


def _backfill_variants(kinds: dict[str, Any], alert_variant) -> int:
    """Occurrences indexed before variants existed ([date, mid]) get theirs from the mail body."""
    n = 0
    for row in kinds.values():
        for occ in row.get("seen", []):
            if len(occ) >= 3:
                continue
            try:
                meta, body = read(mail_path(occ[1]))
            except (OSError, ValueError):
                occ.append("")
                continue
            occ.append(meta.get("variant") or alert_variant(body))
            n += 1
    return n


def kind_tags(kind: str) -> list[str]:
    """The bracket tags a kind starts with: "[SYS-IF:ALERT][WARN]..." -> ["SYS-IF", "WARN"] (":ALERT" etc. dropped,
    so an alert and its recovery share the system tag). Numbers were already replaced by # in the kind."""
    tags, rest = [], kind
    while (m := TAG_RE.match(rest)):
        tag = (m.group(1) or m.group(2) or "").split(":")[0].strip()
        if tag and tag not in tags:
            tags.append(tag)
        rest = rest[m.end():]
    return tags


def _tag_rules() -> list[dict[str, str]]:
    try:
        d = json.loads(MONITOR_TAGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [{"tag": str(r.get("tag", "")), "match": str(r.get("match", ""))} for r in d if r.get("tag") and r.get("match")]


def user_tags(kind: str, rules: list[dict[str, str]] | None = None) -> list[dict[str, str]]:
    """The owner's own tags on a kind: every rule whose `match` text is in the kind name (case ignored)."""
    low, out = kind.lower(), []
    for r in _tag_rules() if rules is None else rules:
        if r["match"].lower() in low and r["tag"] not in [x["tag"] for x in out]:
            out.append(r)
    return out


def all_tags(kind: str, rules: list[dict[str, str]] | None = None) -> list[str]:
    """Subject tags + the owner's tags: what the board's tag filter and the bulk delete go by."""
    tags = kind_tags(kind)
    return tags + [r["tag"] for r in user_tags(kind, rules) if r["tag"] not in tags]


def tag_rule(tag: str, match: str, remove: bool = False) -> dict[str, Any]:
    """Give / take back an owner's tag on every kind whose name contains `match` (also future kinds).
    Tag 「ウォッチしない」 is hidden on the board right away."""
    tag, match = " ".join(str(tag or "").split())[:30], " ".join(str(match or "").split())[:300]
    if not tag or (not match and not remove):
        raise ValueError("タグ名と、付ける件名（の一部）を入れてください")
    rules = _tag_rules()
    if remove:
        rules = [r for r in rules if not (r["tag"] == tag and (not match or r["match"] == match))]
    elif not any(r["tag"] == tag and r["match"] == match for r in rules):
        rules.append({"tag": tag, "match": match})
    MAIL_DIR.mkdir(parents=True, exist_ok=True)
    MONITOR_TAGS.write_text(json.dumps(rules, ensure_ascii=False, indent=1), encoding="utf-8")
    if tag == NO_WATCH and not remove:
        set_hidden(tag=tag)
    n = sum(1 for k in _kinds() if match and match.lower() in k.lower())
    return {"rules": rules, "kinds": n, "hidden": tag == NO_WATCH and not remove}


def _hidden() -> dict[str, list[str]]:
    try:
        d = json.loads(MONITOR_HIDDEN.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {"tags": [str(x) for x in d.get("tags") or []], "kinds": [str(x) for x in d.get("kinds") or []]}


def set_hidden(tag: str = "", kind: str = "", hide: bool = True) -> dict[str, list[str]]:
    """Hide / show one tag (every kind carrying it) or one kind on the alert board. Mail is not touched."""
    if not tag and not kind:
        raise ValueError("tag か kind を指定してください")
    d = _hidden()
    for key, val in (("tags", tag), ("kinds", kind)):
        if not val:
            continue
        if hide and val not in d[key]:
            d[key].append(val)
        elif not hide and val in d[key]:
            d[key].remove(val)
    MAIL_DIR.mkdir(parents=True, exist_ok=True)
    MONITOR_HIDDEN.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    return d


def kind_memo(kind: str, text: str, variant: str = "") -> dict[str, Any]:
    """A judgement memo on an alert kind (or one error text of it), e.g. "これは夜間バッチの既知事象。翌朝の再実行で解消".
    Shown on the board and on every mail of the kind; it also goes into the summary prompt of the kind."""
    text = " ".join(str(text or "").split())[:1000]
    if not text:
        raise ValueError("メモが空です")
    kinds = _kinds()
    row = kinds.get(kind)
    if row is None:
        raise ValueError("そのアラートの種類が見つかりません")
    row.setdefault("memos", []).append({"at": datetime.now().isoformat(timespec="minutes"), "mid": "", "text": text,
                                        "variant": variant})
    _save_kinds(kinds)
    try:
        from .. import goyoukiki
        goyoukiki.hear(text, f"監視アラート「{kind[:40]}」", f"アラートの種類: {kind}\n本文のパターン: {variant}")
    except Exception:  # noqa: BLE001 - the memo is kept on the kind anyway
        pass
    return {"kind": kind, "memos": row["memos"][-3:][::-1]}


ALERT_TRASH = MAIL_DIR / "_deleted_alerts"  # purged alert files (kept on disk, out of the inbox)


def _alerts(days: int, now: datetime | None = None) -> list[tuple[Path, dict[str, str], list[str], bool]]:
    """Every alert mail (status alert / monitor), oldest first: (path, meta, subject tags, older than `days`).
    days=0 counts every alert as old (no age limit)."""
    cutoff = (now or datetime.now().astimezone()) - timedelta(days=days)
    out, rules = [], _tag_rules()
    for p in INBOX.glob("M-*.md"):
        meta = read_head(p)
        if meta.get("status") not in ("alert", "monitor"):
            continue
        try:
            t = datetime.fromisoformat(meta.get("date", ""))
        except ValueError:
            continue
        if t.tzinfo is None:
            t = t.astimezone()
        out.append((p, meta, all_tags(meta.get("kind", ""), rules), days <= 0 or t < cutoff))
    out.sort(key=lambda x: x[1].get("date", ""))
    return out


def purge_alerts(days: int = 30, tags: list[str] | None = None, untagged: bool = False, limit: int = 0,
                 dry_run: bool = True, outlook: bool = True, now: datetime | None = None, app=None,
                 kinds: list[str] | None = None, keyword: str = "") -> dict[str, Any]:
    """Bulk-delete old alert mails: older than `days` (0 = any age) and matching any of: a subject tag in `tags`,
    no tag (`untagged`), a kind in `kinds` (alerts without tags, e.g. "Developer script exception from ..."), or
    `keyword` in the subject. No condition at all = every old alert. dry_run only counts, with the picker's lists
    (counts over every alert, so tags show even when none is old yet).
    Otherwise the mails are deleted in Outlook too (-> 削除済みアイテム), the files move to _deleted_alerts/ and
    their occurrences leave the board. Kind summaries and judgement memos stay for the next alert of the kind."""
    days = int(days)
    if days < 0:
        raise ValueError("日数は 0 以上で指定してください（0 = 期間を問わず）")
    every = _alerts(days, now)
    tag_n: dict[str, list[int]] = {}
    kind_n: dict[str, list[int]] = {}
    untag = [0, 0]
    for _, meta, tg, old in every:
        for t in tg:
            c = tag_n.setdefault(t, [0, 0])
            c[0] += old
            c[1] += 1
        if not tg:
            untag[0] += old
            untag[1] += 1
            c = kind_n.setdefault(meta.get("kind") or "(件名なし)", [0, 0])
            c[0] += old
            c[1] += 1
    want_t, want_k, kw = set(tags or []), set(kinds or []), (keyword or "").strip().lower()
    any_cond = tags is not None or kinds is not None or untagged or kw

    def hit(meta: dict[str, str], tg: list[str]) -> bool:
        if not any_cond:
            return True
        return bool(want_t.intersection(tg) or (untagged and not tg) or (meta.get("kind") or "(件名なし)") in want_k
                    or (kw and kw in str(meta.get("subject", "")).lower()))

    sel = [c for c in every if c[3] and hit(c[1], c[2])]
    if limit and int(limit) > 0:
        sel = sel[:int(limit)]
    res: dict[str, Any] = {
        "days": days, "count": len(sel), "kinds": len({c[1].get("kind", "") for c in sel}),
        "oldest": sel[0][1].get("date", "")[:10] if sel else "", "newest": sel[-1][1].get("date", "")[:10] if sel else "",
        "by_tag": [{"tag": t, "count": n[0], "total": n[1]} for t, n in sorted(tag_n.items(), key=lambda x: (-x[1][1], x[0]))],
        "by_kind": [{"kind": k, "count": n[0], "total": n[1]} for k, n in sorted(kind_n.items(), key=lambda x: (-x[1][1], x[0]))][:15],
        "untagged": untag[0], "untagged_total": untag[1], "all": sum(c[3] for c in every), "total": len(every)}
    if dry_run or not sel:
        return res
    ol = {"deleted": [], "missing": []}
    ol_mids = [c[1].get("id") or c[0].stem for c in sel if c[1].get("source") == "outlook"]
    if outlook and ol_mids:
        from . import outlookmail
        try:
            ol = outlookmail.delete_in_outlook(ol_mids, app=app)
        except outlookmail.OutlookError as exc:  # Outlook closed: touch nothing, so both sides stay in step
            raise ValueError(str(exc)) from exc
    ALERT_TRASH.mkdir(parents=True, exist_ok=True)
    gone = set()
    for p, *_ in sel:
        p.replace(ALERT_TRASH / p.name)
        gone.add(p.stem)
    kinds = _kinds()
    for row in kinds.values():
        row["seen"] = [o for o in row.get("seen", []) if o[1] not in gone]
    _save_kinds(kinds)
    log.info("purged %d alert mails older than %d days (Outlook %d deleted, %d missing)",
             len(gone), days, len(ol["deleted"]), len(ol["missing"]))
    res.update(deleted=len(gone), outlook_deleted=len(ol["deleted"]), outlook_missing=len(ol["missing"]))
    return res


def monitor_board(now: datetime | None = None, hours: int = 24, unit: str = "hour") -> dict[str, Any]:
    """Kinds seen in the last `hours` slots: count per slot (oldest -> newest), bursts, latest memos.
    unit "hour" = one slot per hour; "day" = one slot per calendar day (then `hours` is the number of days).
    `totals` sums the listed kinds per slot (the chart above the table).
    Kinds whose tag or name is hidden (set_hidden) are counted in `tags` / `hidden` but not listed."""
    day = unit == "day"
    hid = _hidden()
    hidden_tags, hidden_kinds = set(hid["tags"]), set(hid["kinds"])
    tag_count: dict[str, list[int]] = {}
    hidden_rows = 0
    rules = _tag_rules()
    now = now or datetime.now().astimezone()
    if day:
        start = (now - timedelta(days=hours - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        start = (now - timedelta(hours=hours - 1)).replace(minute=0, second=0, microsecond=0)
    step = 86400 if day else 3600
    rows, window_mails = [], []
    for k, row in _kinds().items():
        per = [0] * hours
        total, last, last_id = 0, "", ""
        variants: dict[str, dict[str, Any]] = {}
        in_window: list[tuple[int, str, str]] = []  # (slot, date, mail id) for the chart's per-bar mail list
        for occ in row.get("seen", []):
            at, mid, var = occ[0], occ[1], (occ[2] if len(occ) > 2 else "")
            try:
                t = datetime.fromisoformat(at)
            except ValueError:
                continue
            v = variants.setdefault(var, {"text": var, "hours": [0] * hours, "total": 0, "last": "", "last_id": ""})
            total += 1
            v["total"] += 1
            if at > last:
                last, last_id = at, mid
            if at > v["last"]:
                v["last"], v["last_id"] = at, mid
            if t >= start:
                slot = min(hours - 1, int((t - start).total_seconds() // step))
                per[slot] += 1
                v["hours"][slot] += 1
                in_window.append((slot, at, mid))
        if not sum(per):
            continue
        for v in variants.values():
            v["recent"] = sum(v["hours"])
        # only worth showing when the body says more than the subject
        vlist = sorted(variants.values(), key=lambda v: (-v["recent"], -v["total"]))
        if len(vlist) == 1 and not vlist[0]["text"]:
            vlist = []
        for v in vlist:  # memos written on this error text (from a mail of it, or on the board)
            v["memos"] = [m for m in row.get("memos", []) if m.get("variant") == v["text"]][-2:][::-1]
        tags = all_tags(k, rules)
        for t in tags:
            c = tag_count.setdefault(t, [0, 0])
            c[0] += 1
            c[1] += sum(per)
        if k in hidden_kinds or hidden_tags.intersection(tags):
            hidden_rows += 1
            continue
        window_mails += [(s, at, mid, k) for s, at, mid in in_window]
        rows.append({"kind": k, "tags": tags, "user_tags": user_tags(k, rules), "summary": row.get("summary", ""), "folder": row.get("folder", ""), "hours": per,
                     "recent": sum(per), "total": total, "last": last, "last_id": last_id,
                     "burst": max(per) >= (BURST * 4 if day else BURST), "memos": row.get("memos", [])[-3:][::-1], "variants": vlist})
    rows.sort(key=lambda r: (not r["burst"], -r["recent"]))
    for t in hidden_tags - set(tag_count):  # hidden but quiet in this window: still listed, so it can be shown again
        tag_count[t] = [0, 0]
    tags = [{"tag": t, "kinds": c[0], "recent": c[1], "hidden": t in hidden_tags}
            for t, c in sorted(tag_count.items(), key=lambda x: (-x[1][1], -x[1][0], x[0]))]
    totals = [sum(r["hours"][i] for r in rows) for i in range(hours)]
    slot_mails = _slot_mails(window_mails, hours, day)
    return {"start": start.isoformat(timespec="minutes"), "hours": hours, "unit": "day" if day else "hour", "kinds": rows,
            "tags": tags, "totals": totals, "slot_mails": slot_mails, "hidden": hidden_rows, "hidden_kinds": sorted(hidden_kinds)}


SLOT_MAILS = 30  # mails listed per chart bar (newest first); the bar's count stays exact


def _slot_mails(items: list[tuple[int, str, str, str]], slots: int, day: bool) -> list[list[dict[str, str]]]:
    """Per chart bar: the mails behind it as {no: "#1427", id, at, subject} (number = the inbox id, unique and stable)."""
    out: list[list[dict[str, str]]] = [[] for _ in range(slots)]
    for s, at, mid, kind in sorted(items, key=lambda x: x[1], reverse=True):
        if len(out[s]) >= SLOT_MAILS:
            continue
        try:
            subject = re.sub(r"^\s*\[(?:external|外部|外部メール|ext)\]\s*", "", read_head(INBOX / f"{mid}.md").get("subject") or kind, flags=re.I)
        except OSError:  # purged / moved: the kind still says what it was
            subject = kind
        out[s].append({"no": "#" + mid.split("-")[-1].lstrip("0"), "id": mid,
                       "at": at[5:16].replace("-", "/").replace("T", " ") if day else at[11:16], "subject": subject})
    return out


def pending() -> list[Path]:
    out = []
    for p in sorted(INBOX.glob("M-*.md")):
        meta, _ = read(p)
        if meta.get("source") in ("outlook", "teams") and meta.get("status") in PENDING:
            out.append(p)
    return out


def triage(limit: int = 30, ask=None) -> dict[str, Any]:
    """Judge every waiting mail (one Claude call each), then refresh the learned rules if enough feedback came in."""
    if not settings()["enabled"]:
        return {"done": [], "errors": [], "skipped": "off"}
    with _lock:
        done, errors = [], []
        try:
            index_monitor(ask)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"monitor: {exc}")
        for p in pending()[:limit]:
            try:
                done.append(triage_one(p, ask))
            except Exception as exc:  # noqa: BLE001 - one bad mail must not stop the rest
                errors.append(f"{p.stem}: {exc}")
        try:
            learn(ask=ask)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"learn: {exc}")
        return {"done": done, "errors": errors}


def triage_async() -> None:
    threading.Thread(target=triage, daemon=True, name="mail-triage").start()


# ---------- owner actions (受信 tab) ----------

def detail(mid: str) -> dict[str, Any]:
    meta, body = read(mail_path(mid))
    kind = _kinds().get(meta.get("kind", "")) if meta.get("kind") else None
    same = None
    if kind:
        seen = kind.get("seen", [])
        # mails indexed before variants existed have theirs only on the kind's occurrence list
        var = meta.get("variant") or next((o[2] for o in seen if len(o) > 2 and o[1] == mid), "")
        same = {"kind": meta["kind"], "summary": kind.get("summary", ""), "total": len(seen), "variant": var,
                "variant_total": sum(1 for o in seen if len(o) > 2 and o[2] == var),
                "memos": kind.get("memos", [])[-10:][::-1], "recent": [o[1] for o in seen[-6:]][::-1]}
    ap = action_path(mid)
    action = None
    if ap.exists():
        a_meta, _ = read(ap)
        action = {"file": f"workspace/action_items/{ap.name}", "status": a_meta.get("status", ""),
                  "kind": a_meta.get("owner_action", ""), "due": a_meta.get("remind_on", ""), "todo": meta.get("todo", "")}
    return {"id": mid, "meta": meta, "body": body, "draft": draft_text(mid), "rules": learned_rules(), "action": action,
            "escalation": load_escalation(mid),
            "feedback": len(_events()), "same_kind": same}


def save_memo(mid: str, text: str) -> dict[str, Any]:
    """A memo on a mail: kept on the mail (and on its alert kind), and handed to the 御用聞き for everyone."""
    from .. import goyoukiki

    path = mail_path(mid)
    meta, _ = read(path)
    text = text.strip()
    update(path, memo=text)
    if not text:
        return detail(mid)
    if meta.get("kind"):
        kinds = _kinds()
        row = kinds.setdefault(meta["kind"], {"summary": "", "folder": meta.get("folder", ""), "seen": [], "memos": []})
        row["memos"].append({"at": datetime.now().isoformat(timespec="minutes"), "mid": mid, "text": text,
                             "variant": meta.get("variant", "")})
        _save_kinds(kinds)
    ctx = f"件名: {meta.get('subject', '')}\n差出人: {meta.get('from', '')}\nフォルダ: {meta.get('folder', '')}\n要約: {meta.get('summary', '')}"
    goyoukiki.hear(text, f"メール {mid}「{meta.get('subject', '')[:40]}」", ctx,
                   on_rule=lambda rule: record("rule", meta, rule=rule))
    return detail(mid)


def set_judgement(mid: str, status: str) -> dict[str, Any]:
    """読んだ (read) / 返信不要 (skipped) / 返信が必要 (reply) / 返信した (done) / もう一度判定 (triage);
    disagreements with Claude are feedback. 読んだ on a monitor alert only marks it (it stays on the board)."""
    if status not in ("read", "skipped", "reply", "done", "triage"):
        raise ValueError("status が不正です")
    path = mail_path(mid)
    meta, _ = read(path)
    if status == "read" and meta.get("status") in ("alert", "monitor"):
        update(path, read="yes")
        _write_back(mid, meta, "read")
        return detail(mid)
    if status == "skipped" and meta.get("needs_reply") == "yes":
        record("no_reply", meta)
    elif status == "reply" and meta.get("needs_reply") == "no":
        record("needs_reply", meta)
    elif status == "done":
        record("replied", meta)
    update(path, status=status)
    if status in ("read", "skipped", "done"):
        close_action(mid)
    elif status == "reply" and not action_path(mid).exists():
        raise_action(mid, "reply", meta.get("todo") or meta.get("summary") or meta.get("subject", ""), "", meta.get("priority") or "normal")
    _write_back(mid, meta, status)
    return detail(mid)


HANDLED = ("read", "skipped", "done")


def read_folder(folder: str, write_back: bool = True) -> dict[str, Any]:
    """「このフォルダを全部読んだに」: every mail of one Outlook folder not handled yet -> 読んだ
    (monitor alerts only get the read mark). Outlook is updated in the background: one COM call per mail."""
    folder = (folder or "").strip()
    if not folder:
        raise ValueError("フォルダを選んでください")
    changed = []
    for p in sorted(INBOX.glob("M-*.md")):
        meta, _ = read(p)
        if meta.get("folder") != folder or meta.get("status") in HANDLED or meta.get("read") == "yes":
            continue
        if meta.get("status") in ("alert", "monitor"):
            update(p, read="yes")
        else:
            update(p, status="read")
            close_action(p.stem)
        changed.append((p.stem, meta))
    if write_back and changed:
        def mark_all():
            for mid, meta in changed:
                _write_back(mid, meta, "read")
        threading.Thread(target=mark_all, daemon=True, name="mail-read-folder").start()
    return {"folder": folder, "count": len(changed)}


def save_draft(mid: str, text: str) -> dict[str, Any]:
    """The owner's edited reply: saved as the draft, and the difference is feedback."""
    path = mail_path(mid)
    meta, _ = read(path)
    before = draft_text(mid)
    text = text.strip()
    if not text:
        raise ValueError("返信案が空です")
    write_draft(mid, meta, meta.get("summary", ""), text)
    if before and before != text:
        record("edit", meta, before=before, after=text)
    if meta.get("status") in ("info", "triage", "hold"):
        update(path, status="reply")
    return detail(mid)
