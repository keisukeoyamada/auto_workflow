"""Load fleet / team / MCP configuration and resolve project paths."""
from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# Project root: NAKAMA_HOME env var (container) or the repo root next to this package.
ROOT = Path(os.environ.get("NAKAMA_HOME", Path(__file__).resolve().parent.parent)).resolve()
CONFIG_DIR = ROOT / "config"
AGENTS_DIR = ROOT / "agents"
KNOWLEDGE_DIR = ROOT / "knowledge"
WORKSPACE_DIR = ROOT / "workspace"
LOGS_DIR = ROOT / "logs"
TEMPLATES_DIR = ROOT / "templates"
SAMPLES_DIR = ROOT / "samples"

# Local data layout for each connector when it is `local`.
LOCAL_CONNECTOR_PATHS: dict[str, list[str]] = {
    "crm": ["workspace/crm/leads", "workspace/crm/opportunities"],
    "mail": ["workspace/mail/inbox", "workspace/mail/sent", "workspace/mail/drafts"],
    "calendar": ["workspace/calendar"],
    "chat": ["workspace/requests", "workspace/reports", "workspace/briefs"],
    "attendance": ["workspace/attendance/sources", "workspace/attendance/mine.md"],
}


class ConfigError(Exception):
    """Raised when configuration files are missing or invalid."""


@dataclass
class AgentSpec:
    name: str
    model: str
    schedule: list[str] = field(default_factory=list)
    enabled: bool = True
    effort: str | None = None
    max_turns: int = 50
    max_budget_usd: float | None = None
    connectors: list[str] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)
    trigger_paths: list[str] = field(default_factory=list)
    advisor: dict[str, Any] | None = None
    pin_version: int | None = None
    disallowed_tools: list[str] = field(default_factory=list)
    web: bool = False
    # Agents this one may hand a job to (allow-list; e.g. gurume -> [research]). Empty = calls nobody.
    can_call: list[str] = field(default_factory=list)
    # Do not run on holidays listed in config/holidays.json (weekday agents; cron cannot know holidays).
    skip_holidays: bool = False
    # Extra built-in helper tool bundles (e.g. ["ticketing"]; see nakama/helpers/).
    helpers: list[str] = field(default_factory=list)
    # Which side this agent works for: "work" or "private". Decides which MCP file it may read (nakama/mcp_gui.py).
    environment: str = "work"
    # Files appended to the system prompt on every run (e.g. an existing SKILL.md kept elsewhere).
    instructions_files: list[str] = field(default_factory=list)


AUTH_MODES = ("auto", "api_key", "subscription")


@dataclass
class Fleet:
    timezone: str
    owner: dict[str, Any]
    limits: dict[str, Any]
    notify: dict[str, Any]
    connectors: dict[str, str]
    agents: dict[str, AgentSpec]
    source: Path
    auth: str = "auto"  # auto | api_key | subscription (see runner.resolve_auth)
    ticketing: dict[str, Any] = field(default_factory=dict)  # settings for the "ticketing" helper
    cost_plans: list[dict[str, Any]] = field(default_factory=list)  # license scenarios for the cost tab
    todo_note: dict[str, Any] = field(default_factory=dict)  # hand-written ToDo note synced both ways
    overtime: dict[str, Any] = field(default_factory=dict)  # overtime log / 18:00 reminder settings
    timesheet: dict[str, Any] = field(default_factory=dict)  # 勤務表: salary basis for overtime pay (nakama/work/timesheet.py)
    procedure_docs: dict[str, Any] = field(default_factory=dict)  # 手順書のフォルダ (nakama/procdocs.py)
    deck_prep: Any = None  # 定例資料の準備: meetings whose deck is made from last week's folder (nakama/work/deckprep.py)
    wbs: dict[str, Any] = field(default_factory=dict)  # WBS Excel discovery (roots, owner_aliases)
    decks: dict[str, Any] = field(default_factory=dict)  # recurring-meeting deck folders (Tensaku)
    scripts: list[Any] = field(default_factory=list)  # ops scripts runnable from the dashboard (nakama/scripts.py)
    playbooks: dict[str, Any] = field(default_factory=dict)  # step list + handover per routine (nakama/playbooks.py)
    workplan: dict[str, Any] = field(default_factory=dict)  # shared work-record workbook (nakama/work/workplan.py)
    memo_review: dict[str, Any] = field(default_factory=dict)  # 議事メモレビュー: a local skill (nakama/work/memoreview.py)
    meeting_prompts: list[Any] = field(default_factory=list)  # "take AI minutes" nudges around recurring meetings
    credit: dict[str, Any] = field(default_factory=dict)  # credit card statement split tab (off by default)
    rongo: dict[str, Any] = field(default_factory=dict)  # the Analects, one chapter a day (off by default)
    kaji: dict[str, Any] = field(default_factory=dict)  # household chore whiteboard (off by default)
    study: dict[str, Any] = field(default_factory=dict)  # 勉強部屋: one study folder as a Work tab (work/study.py; off by default)
    house: dict[str, Any] = field(default_factory=dict)  # 家の計画: papers folder + ToDo + notes (off by default; family/house.py)
    improve: dict[str, Any] = field(default_factory=dict)  # self-improvement loop (improve.py): on unless enabled: false
    intake: dict[str, Any] = field(default_factory=dict)  # 仕事を投げる (work/intake.py): root = where work folders are made
    folder_chat: dict[str, Any] = field(default_factory=dict)  # Claude Code in a work folder from the WBS page (folderchat.py)
    claude_code: dict[str, Any] = field(default_factory=dict)  # direct Claude Code use on the costs page (ccusage.py)
    teams_inbox: dict[str, Any] = field(default_factory=dict)  # Teams messages via Power Automate -> 受信 (work/teamsmsg.py)
    outlook: dict[str, Any] = field(default_factory=dict)  # classic Outlook -> mail inbox (work/outlookmail.py; off by default)
    morning: dict[str, Any] = field(default_factory=dict)  # asa's 今朝のサマリー on the Personal home (nakama/personal/morning.py)
    mtg: dict[str, Any] = field(default_factory=dict)  # MTG Tracker shown in a Personal tab (off by default; nakama/personal/mtg.py)
    sysmon: dict[str, Any] = field(default_factory=dict)  # NAS metrics + service list card on the Personal home (off by default; nakama/sysmon.py)
    devreq: dict[str, Any] = field(default_factory=dict)  # 要望 tab: triage (requirements by Claude, off by default)
    private_mcp: dict[str, Any] = field(default_factory=dict)  # private Gmail/Calendar cards (off by default; nakama/personal/private_mcp.py)
    ui_users: dict[str, Any] = field(default_factory=dict)  # display name / colour per login (owner, guest)
    space: Any = ""  # work | personal | family, or a list ([personal, family]); empty = every space (nakama/spaces.py)
    space_links: dict[str, Any] = field(default_factory=dict)  # other spaces' URLs for the switcher


def _first_existing(*paths: Path) -> Path | None:
    return next((p for p in paths if p.exists()), None)


_yaml_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def _load_yaml(path: Path) -> dict[str, Any]:
    """Parse a YAML mapping; re-parsed only when the file changes (a big fleet.yaml takes ~0.15 s per parse,
    and some views load the fleet once per row). A deep copy is returned, so callers may mutate it."""
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    hit = _yaml_cache.get(str(path))
    if stamp is not None and hit and hit[0] == stamp:
        return copy.deepcopy(hit[1])
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    if stamp is not None:
        _yaml_cache[str(path)] = (stamp, copy.deepcopy(data))
    return data


# Agents that were renamed: fleet.yaml is per machine (not in git), so the old key is still read as the new one.
RENAMED_AGENTS = {"websearch": "research"}


def load_fleet(path: Path | None = None) -> Fleet:
    """Load config/fleet.yaml, falling back to the committed example (or an explicit file to validate)."""
    path = path or _first_existing(CONFIG_DIR / "fleet.yaml", CONFIG_DIR / "fleet.example.yaml")
    if path is None:
        raise ConfigError("config/fleet.yaml not found. Run `python -m nakama init`.")
    raw = _load_yaml(path)

    agents: dict[str, AgentSpec] = {}
    for name, spec in (raw.get("agents") or {}).items():
        name = RENAMED_AGENTS.get(name, name)  # an old name in a hand-edited fleet.yaml keeps working
        spec = {**spec, "can_call": [RENAMED_AGENTS.get(c, c) for c in spec.get("can_call") or []]} if "can_call" in spec else spec
        if "model" not in spec:
            raise ConfigError(f"agents.{name}.model is required ({path})")
        unknown = set(spec) - set(AgentSpec.__dataclass_fields__)
        if unknown:
            raise ConfigError(f"agents.{name}: unknown keys {sorted(unknown)} ({path})")
        agents[name] = AgentSpec(name=name, **spec)
        if not (AGENTS_DIR / name / "AGENT.md").exists():
            raise ConfigError(f"agents/{name}/AGENT.md is missing")

    for name, a in agents.items():
        bad = [c for c in a.can_call if c not in agents or c == name]
        if bad:
            raise ConfigError(f"agents.{name}.can_call: unknown agents {bad} ({path})")

    # shared_writes: places every agent may write (share with each other, add to memos...). Agents that read the
    # web - or can call one that does - are left out: a page could carry instructions, so they keep their own writes.
    shared = [str(w) for w in raw.get("shared_writes") or []]
    for a in agents.values():
        if shared and not a.web and not any(agents[c].web for c in a.can_call):
            a.writes = list(dict.fromkeys([*a.writes, *shared]))

    auth = str(raw.get("auth", "auto"))
    if auth not in AUTH_MODES:
        raise ConfigError(f"auth must be one of {AUTH_MODES}, got '{auth}' ({path})")

    return Fleet(
        auth=auth,
        ticketing=raw.get("ticketing") or {},
        cost_plans=raw.get("cost_plans") or [],
        todo_note=raw.get("todo_note") or {},
        overtime=raw.get("overtime") or {},
        timesheet=raw.get("timesheet") or {},
        deck_prep=raw.get("deck_prep") or [],
        procedure_docs=raw.get("procedure_docs") or {},
        wbs=raw.get("wbs") or {},
        decks=raw.get("decks") or {},
        scripts=raw.get("scripts") or [],
        playbooks=raw.get("playbooks") or {},
        workplan=raw.get("workplan") or {},
        memo_review=raw.get("memo_review") or {},
        meeting_prompts=raw.get("meeting_prompts") or [],
        credit=raw.get("credit") or {},
        rongo=raw.get("rongo") or {},
        kaji=raw.get("kaji") or {},
        house=raw.get("house") or {},
        study=raw.get("study") or {},
        sysmon=raw.get("sysmon") or {},
        mtg=raw.get("mtg") or {},
        morning=raw.get("morning") or {},
        devreq=raw.get("devreq") or {},
        improve=raw.get("improve") or {},
        intake=raw.get("intake") or {},
        outlook=raw.get("outlook") or {},
        teams_inbox=raw.get("teams_inbox") or {},
        claude_code=raw.get("claude_code") or {},
        folder_chat=raw.get("folder_chat") or {},
        private_mcp=raw.get("private_mcp") or {},
        ui_users=raw.get("ui_users") or {},
        space=raw.get("space") or "",
        space_links=raw.get("space_links") or {},
        timezone=raw.get("timezone", "UTC"),
        owner=raw.get("owner") or {},
        limits=raw.get("limits") or {},
        notify=raw.get("notify") or {},
        connectors=raw.get("connectors") or {},
        agents=agents,
        source=path,
    )


def load_team() -> dict[str, Any]:
    path = _first_existing(CONFIG_DIR / "team.yaml", CONFIG_DIR / "team.example.yaml")
    return _load_yaml(path) if path else {"members": []}


_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)\}")


def _expand_env(value: Any) -> Any:
    """Recursively replace ${VAR} with environment values (missing -> empty string)."""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


def load_mcp_servers() -> dict[str, dict[str, Any]]:
    """Return MCP server configs from config/mcp.json (empty if absent)."""
    path = CONFIG_DIR / "mcp.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path}: {exc}") from exc
    return _expand_env(raw.get("mcpServers") or {})


def mcp_servers_for(spec: AgentSpec, fleet: Fleet) -> dict[str, dict[str, Any]]:
    """Pick only the MCP servers this agent's connectors need (least privilege)."""
    needed = {
        fleet.connectors[c].split(":", 1)[1]
        for c in spec.connectors
        if fleet.connectors.get(c, "local").startswith("mcp:")
    }
    gui = _gui_servers(spec)
    if not needed:
        return gui
    available = load_mcp_servers()
    missing = needed - set(available)
    if missing:
        raise ConfigError(f"{spec.name}: MCP servers {sorted(missing)} not defined in config/mcp.json")
    return {**gui, **{name: available[name] for name in needed}}


def _gui_servers(spec: AgentSpec) -> dict[str, dict[str, Any]]:
    """MCP servers switched on in the dashboard for this agent's environment (only that environment's file)."""
    from . import mcp_gui

    env = spec.environment if spec.environment in mcp_gui.ENVIRONMENTS else "work"
    return mcp_gui.servers_for_env(env)
