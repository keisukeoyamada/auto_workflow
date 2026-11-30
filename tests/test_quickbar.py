from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html"


def _html():
    return INDEX.read_text(encoding="utf-8")


def test_quick_bar_elements_and_defaults():
    html = _html()
    assert '<div id="qbar"></div>' in html and '<div id="qsheet"></div>' in html
    assert 'PIN_DEFAULT = ["settings", "devreq", "guide"]' in html and "PIN_MAX = 5" in html
    # pins are per browser only, and a broken value falls back to the defaults
    assert 'localStorage.getItem(PIN_KEY)' in html and "catch { /* broken value -> defaults */ }" in html
    assert "TABS.some(t => t.id === id)" in html


def test_quick_bar_is_owner_only_and_reuses_tab_switching():
    html = _html()
    i = html.index("function renderQuickBar")
    body = html[i : html.index("function renderQuickList")]
    assert 'data-tab="${id}"' in body  # the existing data-tab handler navigates
    assert "goBack()" in html and "state.prevTab" not in html  # back button walks a history stack; browser back works through hashchange
    assert 'window.addEventListener("hashchange"' in html
    # guests return from renderHeader before the bar is drawn, and ?only= pages skip it
    j = html.index("function renderHeader")
    k = html.index("renderQuickBar(byId, badge)", j)
    assert html.index("guestmode", j) < k and "if (!ONLY) renderQuickBar" in html


def test_quick_bar_css_phone_bottom_pc_top_and_safe_area():
    html = _html()
    css = html[html.index("quick bar (all tabs)") : html.index("</style>")]
    assert "position: sticky; top: 0" in css  # PC: top bar
    assert "body.hasq.mob #qbar { position: fixed" in css and "env(safe-area-inset-bottom" in css
    assert "min-height: 48px" in css and "body.hasq.mob #main { padding-bottom" in css
    assert "body.hasq.mob.kbd #qbar { display: none; }" in css


def test_status_visuals_and_reduced_motion():
    html = _html()
    css = html[html.index("quick bar (all tabs)") : html.index("</style>")]
    assert ".qstat.run" in css and ".qstat.wait" in css and "linear-gradient" in css and "box-shadow" in css
    assert "@media (prefers-reduced-motion: reduce)" in css and "animation: none" in css
    assert "実行中" in html and "デプロイ中" in html
    assert 'content: "⏳ "' in css  # not colour alone


def test_status_strip_on_top_single_line_and_replaces_bottom_chips():
    html = _html()
    css = html[html.index("quick bar (all tabs)") : html.index("</style>")]
    assert '<div id="sbar"' in html and html.index('id="sbar"') < html.index("<header>")
    assert "#sbar.show" in css and "position: sticky; top: 0" in css and "overflow-x: auto" in css and "flex-wrap: nowrap" in css
    assert "#sbar { display: none; }" in css  # hidden when nothing is running
    assert "qstats" not in html  # the old chips inside the bottom bar are gone
    body = html[html.index("function renderStatusBar") : html.index("function fitQuickBar")]
    assert "runningItems(" in body and "guest" in body  # guests get no strip (their overview has no agents)


# ---- behaviour: run the real functions from index.html with node (skipped when node is missing) ----
import json
import shutil
import subprocess

import pytest

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _run_js(body: str):
    html = _html()
    code = html[html.index("const PIN_KEY") : html.index("function savePins")]
    script = """
const TABS = [{id: "home"}, {id: "settings"}, {id: "devreq"}, {id: "guide"}, {id: "credit"}, {id: "note"}, {id: "log"}];
let stored = null;
const localStorage = { getItem: () => stored };
let state = { tab: "home", selected: {} };
""" + code + body
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@needs_node
def test_pins_default_broken_and_limit():
    out = _run_js("""
const res = {};
stored = null; res.empty = loadPins();
stored = "{not json"; res.broken = loadPins();
stored = JSON.stringify(["settings", "nope"]); res.unknown = loadPins();
stored = JSON.stringify(["home", "home"]); res.dup = loadPins();
stored = JSON.stringify(["home", "settings", "devreq", "guide", "credit", "note"]); res.over = loadPins();
stored = JSON.stringify(["guide", "home"]); res.ok = loadPins();
res.max = PIN_MAX;
console.log(JSON.stringify(res));
""")
    default = ["settings", "devreq", "guide"]
    assert out["empty"] == out["broken"] == out["unknown"] == out["dup"] == out["over"] == default
    assert out["ok"] == ["guide", "home"] and out["max"] == 5


@needs_node
def test_back_history_includes_settings_files_and_walks_further_than_one_step():
    out = _run_js("""
const res = {};
state.tab = "settings"; state.selected.settings = "config/a.yaml"; navRecord();
state.tab = "devreq"; navRecord();
state.tab = "guide"; navRecord();
state.tab = "settings"; state.selected.settings = "config/b.md"; navRecord();
res.stack = state.navStack.slice();
res.same = navRecord();
res.b1 = navBack(state.navStack); res.b2 = navBack(state.navStack); res.b3 = navBack(state.navStack);
res.b4 = navBack(state.navStack);
const s = []; for (let i = 0; i < 40; i++) navPush(s, "t" + i); res.cap = s.length;
res.short = settingShortcuts([{path: "config/fleet.yaml"}, {path: "config/x.txt"}, {path: "LOCAL.md"}]).map(f => f.path);
console.log(JSON.stringify(res));
""")
    assert out["stack"] == ["settings|config/a.yaml", "devreq", "guide", "settings|config/b.md"]
    assert out["same"] is False
    assert (out["b1"], out["b2"], out["b3"], out["b4"]) == ("guide", "devreq", "settings|config/a.yaml", None)
    assert out["cap"] == 30
    assert out["short"] == ["config/fleet.yaml", "LOCAL.md"]


def test_settings_shortcuts_and_measured_bar_layout():
    html = _html()
    assert 'id="set-short"' in html and "settingShortcuts(files)" in html and 'data-setting="${esc(f.path)}"' in html
    assert "var(--qbar-pr, 250px)" in html and "var(--qbar-h, 46px)" in html and "function fitQuickBar" in html
    assert ".dot.run" not in html  # no element used it
