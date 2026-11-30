"""共通ヒント部品（data-tip）: 説明は常時表示せず、ホバー / タップ / フォーカスで浮かぶ。"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
SHORT = re.search(r"const TAB_SHORT = \{(.*?)\};", HTML, re.S).group(1)


def test_tip_component_exists():
    assert '<div id="tip" role="tooltip"></div>' in HTML
    assert "const tipi = " in HTML
    for word in ('"mouseover"', '"focusin"', '"Escape"', "aria-describedby", "hover: none", ":focus-visible"):
        assert word in HTML
    assert "prefers-reduced-motion: reduce) { #tip" in HTML


def test_short_label_and_separate_tip():
    assert 'tab.short && !GUEST_TABS.length ? `${esc(tab.short)} ${tipi(tab.tip)}` : esc(tab.desc || "")' in HTML
    shorts = re.findall(r'(\w+): "([^"]*)"', SHORT)
    assert len(shorts) >= 25 and all(len(v) <= 14 for _, v in shorts)
    assert 'note: "手書き ToDo ノート。Tab で入れ子、Ctrl+S で保存。"' in HTML


def test_family_tabs_keep_visible_desc():
    for tid in ("credit", "kaji", "rongo", "personal", "guide"):
        assert not re.search(r"\b%s: \"" % tid, SHORT)
    assert "!t.feature" in HTML  # feature 系は short を持たない → desc を常時表示


def test_guest_screen_keeps_desc_visible():
    assert "tab.short && !GUEST_TABS.length" in HTML


def test_links_have_no_data_tip():
    assert not re.search(r"<(a|button)\b[^>]*data-tip=", HTML)


def test_long_notes_replaced_by_tips():
    assert 'tipi("次回の Coordinator 実行（最大15分後）で反映されます")' in HTML
    assert 'tipi("保存すると次の Kintai 実行' in HTML


NODE = r"""
const code = require('fs').readFileSync(process.argv[2], 'utf8');
const L = {};
const box = {classList: {s: new Set(), add(x){this.s.add(x)}, remove(x){this.s.delete(x)}}, style: {}, offsetWidth: 200, offsetHeight: 50, textContent: ''};
const wrap = o => ({getAttribute: () => o.tip, setAttribute(k, v){o.desc = v}, removeAttribute(){o.desc = null},
  getBoundingClientRect: () => o.rect, matches: () => o.kb, contains: () => false});
global.document = {getElementById: () => box, addEventListener: (t, f) => { L[t] = f; }};
global.addEventListener = () => {}; global.innerWidth = 375; global.innerHeight = 600;
let touch = true; global.matchMedia = () => ({matches: touch});
const mk = o => { const el = o.el || (o.el = wrap(o)); return {target: {closest: () => el}, relatedTarget: null}; };
eval(code);
const on = () => box.classList.s.has('on');
const out = {};
const o = {tip: 'T', rect: {left: 340, right: 360, top: 100, bottom: 120, width: 20}, kb: false};
L.focusin(mk(o)); L.click(mk(o)); out.tap = on();
out.right = parseFloat(box.style.left) + 200 <= 375 - 8;
L.click(mk(o)); out.tap2 = on();
L.click(mk(o)); L.click({target: {closest: () => null}}); out.outside = on();
L.click(mk(o)); L.keydown({key: 'Escape'}); out.esc = on();
const o2 = {tip: 'K', rect: {left: 10, right: 30, top: 560, bottom: 580, width: 20}, kb: true};
L.focusin(mk(o2)); out.kb = on(); out.flip = parseFloat(box.style.top) < 560; out.desc = o2.desc;
touch = false; L.keydown({key: 'Escape'});
L.mouseover(mk(o)); out.hover = on(); L.mouseout(mk(o)); out.hoverOff = on();
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node がない")
def test_touch_keyboard_and_position(tmp_path):
    body = HTML[HTML.index("(function () {\n  let cur = null;"):]
    body = body[: body.index("})();") + 5]
    (tmp_path / "tip.js").write_text(body, encoding="utf-8")
    (tmp_path / "run.js").write_text(NODE, encoding="utf-8")
    r = subprocess.run(["node", str(tmp_path / "run.js"), str(tmp_path / "tip.js")], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    assert o["tap"] is True  # タップ（focusin→click）で出て、すぐ閉じない
    assert o["right"] is True  # 右端でもはみ出さない
    assert o["tap2"] is False and o["outside"] is False and o["esc"] is False
    assert o["kb"] is True and o["flip"] is True and o["desc"] == "tip"
    assert o["hover"] is True and o["hoverOff"] is False
