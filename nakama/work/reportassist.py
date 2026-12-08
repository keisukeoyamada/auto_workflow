"""Report drafts for notices that ask you to file a report about one day (q202), e.g. a "standard working hours
exceeded" notice: gather what that day held and let Claude draft the report text.

Which mails: fleet.yaml outlook.report_assist (off unless set), e.g.

  outlook:
    report_assist:
      - match: "標準労働時間超過"      # in the subject or body
        title: "標準労働時間超過報告"   # what the report is called
        hint: "業務内容と超過の理由を、上長が読んで分かる 3〜5 行で"   # optional: how it should read

The day: a date written in the body (2026/12/05, 12/5, 12月5日), else the business day before the mail.
Material (all local files, nothing is fetched): the day's timesheet hours and overtime entry, work notes
written on tasks that day, Planner cards closed and routines updated that day, and that day's calendar notes.
The draft goes where a reply draft goes (受信 > 返信案) and into the mail's 要対応 item.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any

from ..config import WORKSPACE_DIR, load_fleet

PROMPT = """あなたは勤怠の報告文を下書きする係です。通知メールと「その日の材料」から、{title} に貼り付ける文面だけを書きます。
- 対象日と、実働・所定・超過の時間（材料にあれば数字で）
- その日にやった業務（材料のタスク・作業メモから。具体的に、推測で足さない）
- 超過した理由（残業の記録の理由があれば優先。無ければ業務内容から分かる範囲で）
- 材料に無いことは書かない。分からない所は【要確認】
{hint}
出力は報告文の本文だけ（前置き・説明なし）。"""


def rules() -> list[dict[str, str]]:
    raw = (getattr(load_fleet(), "outlook", None) or {}).get("report_assist") or []
    return [{"match": str(r["match"]), "title": str(r.get("title") or r["match"]), "hint": str(r.get("hint") or "")}
            for r in raw if isinstance(r, dict) and str(r.get("match") or "").strip()]


def rule_for(meta: dict[str, str], body: str) -> dict[str, str] | None:
    text = f"{meta.get('subject', '')}\n{body}"
    return next((r for r in rules() if r["match"] in text), None)


def target_day(meta: dict[str, str], body: str) -> date:
    """A date in the body, else the business day before the mail arrived."""
    from ..bizdays import is_business_day

    try:
        got = datetime.fromisoformat(str(meta.get("date", ""))).date()
    except ValueError:
        got = date.today()
    m = re.search(r"(20\d\d)[/\-年](\d{1,2})[/\-月](\d{1,2})", body) or re.search(r"(?<!\d)(\d{1,2})[/月](\d{1,2})日?(?!\d)", body)
    if m:
        try:
            y, mo, d = (int(x) for x in m.groups()) if len(m.groups()) == 3 else (got.year, *(int(x) for x in m.groups()))
            day = date(y, mo, d)
            if day <= got:
                return day
        except ValueError:
            pass
    day = got - timedelta(days=1)
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def _jsonl(path) -> list[dict[str, Any]]:
    try:
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, ValueError):
        return []


def material(day: date) -> str:
    """Everything this app knows about one day, as plain text for the prompt."""
    from . import overtime, timesheet

    iso, lines = day.isoformat(), []
    ts = (timesheet.load().get("days") or {}).get(iso)
    if ts:
        lines.append(f"勤務表: 実働 {ts.get('working', 0)}h・所定 {ts.get('schedule', 0)}h・超過 {ts.get('overtime', 0)}h"
                     + (f"・休暇 {ts['leave']}h" if ts.get("leave") else ""))
    for o in overtime.load():
        if o.get("date") == iso:
            lines.append(f"残業の記録: {o.get('start')}〜{o.get('end')}（{o.get('hours')}h） 理由: {o.get('reason', '')}")
    notes = []
    for p in sorted((WORKSPACE_DIR / "notes").glob("*.jsonl")):
        for n in _jsonl(p):
            if str(n.get("ts", "")).startswith(iso):
                notes.append(f"- {n.get('title') or p.stem}: {str(n.get('text', ''))[:300]}")
    if notes:
        lines.append("その日の作業メモ:\n" + "\n".join(notes[:30]))
    titles = _task_titles()
    try:
        closed = json.loads((WORKSPACE_DIR / "tasks" / "planner_done.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        closed = {}
    done = [titles.get(k, k) for k, d in closed.items() if str(d).startswith(iso)]
    if done:
        lines.append("完了にした Planner のタスク: " + " / ".join(done[:20]))
    lines += _routines_on(day)
    cal = WORKSPACE_DIR / "calendar" / iso
    if cal.is_dir():
        for f in sorted(cal.glob("*.md"))[:10]:
            lines.append(f"予定 {f.stem}: {f.read_text(encoding='utf-8', errors='replace')[:400]}")
    return "\n".join(lines) or "（この日の材料はありません）"


def _task_titles() -> dict[str, str]:
    try:
        from ..ui import unified_tasks

        return {t["key"]: t["title"] for t in unified_tasks(True, "").get("tasks", []) if t.get("key")}
    except Exception:  # noqa: BLE001 - titles are a nicety; keys still say something
        return {}


def _routines_on(day: date) -> list[str]:
    from .. import routines

    iso, out = day.isoformat(), []
    names = {r["id"]: r["name"] for r in routines.load_routines()}
    for rid, row in routines.progress(day.strftime("%Y-%m")).items():
        states = [w.get("status") for w in (row.get("weeks") or {}).values() if str(w.get("updated", "")).startswith(iso)]
        if str(row.get("updated", "")).startswith(iso) and row.get("status"):
            states.append(row["status"])
        if states and rid in names:
            out.append(f"ルーティン {names[rid]}: {states[-1]}")
    return out[:20]


def draft(meta: dict[str, str], body: str, rule: dict[str, str], ask) -> dict[str, str]:
    day = target_day(meta, body)
    prompt = (f"## 通知メール\n件名: {meta.get('subject', '')}\n日時: {meta.get('date', '')}\n\n{body[:3000]}\n\n"
              f"## 対象日 {day.isoformat()} の材料\n{material(day)}")
    system = PROMPT.format(title=rule["title"], hint=("- " + rule["hint"]) if rule["hint"] else "")
    return {"day": day.isoformat(), "text": str(ask(prompt, system) or "").strip()}
