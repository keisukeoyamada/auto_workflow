"""Self-improvement loop: every few days, propose improvements from the tab usage history, ask the owner to rate
them (and the loop itself), and learn from the ratings.

Cycle (workspace/improve/cycles.json, git-ignored):
1. propose  - Claude (no tools) reads the usage stats (usage.py), the app map and the past ratings, and writes
              3-5 proposals plus a note on the loop. The cycle waits for feedback and the escalation feed asks for it.
2. feedback - the owner rates each proposal (1-5, 採用 / 見送り, comment) and the loop (1-5, comment, interval).
              採用 proposals become 要望 (devreq) entries, so the usual triage -> implement flow picks them up.
3. learn    - the next propose sees the past ratings and comments; the loop's interval follows the owner's choice
              (or Claude's suggestion when the owner left it blank), kept within 1..14 days.

Privacy: Claude sees only tab ids / labels and counts, the app map from the public code, and the owner's own ratings.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from . import devreq, usage
from .config import WORKSPACE_DIR, load_fleet

log = logging.getLogger(__name__)

FILE = WORKSPACE_DIR / "improve" / "cycles.json"
DEFAULT_INTERVAL = 3          # days between proposals
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_SCHEDULE = "0 9 * * *"  # check daily at 9:00; a cycle starts only when the interval has passed
HISTORY = 6                   # past cycles shown to Claude
Ask = Callable[[str], Awaitable[tuple[str, float]]]
_lock = threading.Lock()

SYSTEM_PROMPT = (
    "あなたは個人用ダッシュボード（Python の HTTP サーバー + 1 枚の index.html）の改善担当です。"
    "利用者がどのタブをいつ・どの順に使ったかの集計と、過去の改善案への利用者の評価を読み、"
    "次に効く改善案を出します。コードは書きません。評価が低かった方向の案は繰り返さず、"
    "評価が高かった方向を深めてください。集計に無い個人情報を推測して書かないでください。"
)


def config() -> dict[str, Any]:
    cfg = getattr(load_fleet(), "improve", None) or {}
    return cfg if isinstance(cfg, dict) else {}


def enabled() -> bool:
    return config().get("enabled", True) is not False   # on unless turned off in fleet.yaml


def schedule() -> str:
    return str(config().get("schedule") or DEFAULT_SCHEDULE)


def load() -> dict[str, Any]:
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    data.setdefault("cycles", [])
    data.setdefault("interval_days", int(config().get("interval_days") or DEFAULT_INTERVAL))
    return data


def _save(data: dict[str, Any]) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(FILE)


def awaiting() -> dict[str, Any] | None:
    """The latest cycle when it still waits for the owner's rating (the escalation feed asks for it)."""
    cycles = load()["cycles"]
    return cycles[-1] if cycles and cycles[-1].get("status") == "awaiting" else None


def due(now: datetime | None = None) -> bool:
    """A new cycle is due when the interval has passed since the last one (an unrated cycle does not block it).
    The first one waits until the usage history covers one interval."""
    data, now = load(), now or datetime.now()
    if not data["cycles"]:
        first = usage.first_at()
        return bool(first) and now - first >= timedelta(days=int(data["interval_days"]))
    last = datetime.fromisoformat(data["cycles"][-1]["at"])
    return now - last >= timedelta(days=int(data["interval_days"]))


def _labels() -> dict[str, str]:
    from .devtriage import app_map

    return {m.group(1): m.group(2) for m in re.finditer(r"^- ([\w-]+)「([^」]+)」", app_map(), re.M)}


def _prompt(st: dict[str, Any], data: dict[str, Any]) -> str:
    from .devtriage import app_map

    labels = _labels()
    tab_lines = [f"- {k}（{labels.get(k.split('/')[-1], '?')}）: {n} 回" for k, n in st["tabs"]] or ["- （記録なし）"]
    hours = "、".join(f"{h} 時 {n}" for h, n in st["hours"]) or "（記録なし）"
    moves = "\n".join(f"- {k}: {n} 回" for k, n in st["moves"]) or "- （記録なし）"
    past = []
    for c in data["cycles"][-HISTORY:]:
        fb = c.get("feedback") or {}
        for i, p in enumerate(c.get("proposals") or []):
            r = (fb.get("items") or {}).get(str(i)) or {}
            past.append(f"- [{c['at'][:10]}] {p.get('title')}: 評価 {r.get('rating', '未評価')}・"
                        f"{ {'adopt': '採用', 'skip': '見送り'}.get(r.get('decision'), '未判断') }"
                        f"{'・コメント: ' + r['comment'] if r.get('comment') else ''}")
        if fb.get("loop"):
            lp = fb["loop"]
            past.append(f"- [{c['at'][:10]}] ループ自体への評価 {lp.get('rating', '-')}"
                        f"{'・コメント: ' + lp['comment'] if lp.get('comment') else ''}")
    return f"""# 直近 {st['days']} 日のタブ利用（合計 {st['total']} 回、{st['from'][:16]} から）
## タブ別（スペース/タブ id（表示名）: 回数）
{chr(10).join(tab_lines)}
## 時間帯
{hours}
## よくある移動（10 分以内の連続）
{moves}

# 過去の改善案と評価（古い順）
{chr(10).join(past) or '- （まだありません）'}

# アプリの地図
{app_map()}

# 出力
次の JSON だけを出力してください（前後に文章を書かない）。
{{"proposals": [{{"title": "20 字程度", "why": "利用データのどこから言えるか（回数などの数字つき）",
  "idea": "何をどう変えるか（画面・操作の単位で具体的に）", "size": "S|M|L"}}],
 "loop": {{"note": "このループ自体の改善点（集計の取り方・頻度・案の出し方）", "interval_days": {data['interval_days']}}}}}
proposals は 3〜5 件。利用が少ないタブは「使われていない理由」の仮説も検討してください。"""


def parse(text: str) -> dict[str, Any]:
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except ValueError:
        d = {}
    props = [p for p in (d.get("proposals") or []) if isinstance(p, dict) and p.get("title")][:5]
    loop = d.get("loop") if isinstance(d.get("loop"), dict) else {}
    if not props:
        raise RuntimeError("改善案を読み取れませんでした（Claude の出力が JSON ではありません）")
    return {"proposals": [{k: str(p.get(k) or "") for k in ("title", "why", "idea", "size")} for p in props],
            "loop": {"note": str(loop.get("note") or ""), "interval_days": loop.get("interval_days")}}


async def propose(ask: Ask | None = None, now: datetime | None = None) -> dict[str, Any]:
    from .devtriage import _ask_claude
    from .state import record_cost

    now = now or datetime.now()
    data = load()
    st = usage.stats(int(data["interval_days"]), now)
    model = str(config().get("model") or DEFAULT_MODEL)
    text, cost = await (ask or (lambda p: _ask_claude(p, SYSTEM_PROMPT, model)))(_prompt(st, data))
    record_cost("improve", now.astimezone(), cost, 1, False)
    cycle = {"id": now.strftime("%Y%m%d%H%M%S"), "at": now.isoformat(timespec="minutes"), "status": "awaiting",
             "usage": {"total": st["total"], "tabs": st["tabs"][:10]}, **parse(text), "cost": cost}
    data = load()
    ids = {c["id"] for c in data["cycles"]}
    while cycle["id"] in ids:  # two runs within one second (manual button twice)
        cycle["id"] += "_"
    for c in data["cycles"]:   # an older unrated cycle is closed as skipped: only the latest asks for a rating
        if c.get("status") == "awaiting":
            c["status"] = "expired"
    data["cycles"].append(cycle)
    _save(data)
    return cycle


def feedback(cycle_id: str, items: dict[str, Any], loop: dict[str, Any] | None = None) -> dict[str, Any]:
    """Store the owner's ratings. 採用 proposals are filed as 要望 (once). Returns the updated cycle."""
    data = load()
    c = next((x for x in data["cycles"] if x["id"] == cycle_id), None)
    if not c:
        raise ValueError("その改善案のまとまりが見つかりません")
    clean: dict[str, Any] = {}
    for k, v in (items or {}).items():
        if not (str(k).isdigit() and int(k) < len(c["proposals"]) and isinstance(v, dict)):
            continue
        rating = v.get("rating")
        clean[str(k)] = {"rating": int(rating) if str(rating).isdigit() and 1 <= int(rating) <= 5 else None,
                         "decision": v.get("decision") if v.get("decision") in ("adopt", "skip") else "",
                         "comment": str(v.get("comment") or "")[:500]}
    lp = loop or {}
    lr = lp.get("rating")
    loop_clean = {"rating": int(lr) if str(lr).isdigit() and 1 <= int(lr) <= 5 else None,
                  "comment": str(lp.get("comment") or "")[:500]}
    days = lp.get("interval_days")
    if str(days).isdigit() and 1 <= int(days) <= 14:   # the owner's choice wins
        data["interval_days"] = int(days)
    elif str((c.get("loop") or {}).get("interval_days") or "").isdigit():  # else follow Claude's suggestion
        data["interval_days"] = max(1, min(14, int(c["loop"]["interval_days"])))
    filed = dict(c.get("filed") or {})
    for k, v in clean.items():
        if v["decision"] == "adopt" and k not in filed:
            p = c["proposals"][int(k)]
            r = devreq.add(f"【改善ループ {c['at'][:10]}】{p['title']}\n{p['idea']}\n（根拠: {p['why']}）"
                           + (f"\n利用者コメント: {v['comment']}" if v["comment"] else ""))
            filed[k] = r["id"]
    c.update(feedback={"items": clean, "loop": loop_clean, "at": datetime.now().isoformat(timespec="minutes")},
             filed=filed, status="rated")
    _save(data)
    return c


def run(ask: Ask | None = None, manual: bool = False) -> dict[str, Any]:
    """Scheduler / button entry point: one cycle at a time; the schedule only starts one when it is due."""
    if not manual and (not enabled() or not due()):
        return {"skipped": True}
    if not _lock.acquire(blocking=False):
        return {"skipped": True, "reason": "running"}
    try:
        return asyncio.run(propose(ask))
    finally:
        _lock.release()


def start() -> dict[str, Any]:
    if _lock.locked():
        raise RuntimeError("改善案をいま作っています")
    threading.Thread(target=run, kwargs={"manual": True}, name="improve", daemon=True).start()
    return {"started": True}


def running() -> bool:
    return _lock.locked()
