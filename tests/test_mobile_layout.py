import re
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html"


def _html():
    return INDEX.read_text(encoding="utf-8")


def _mobile_block(html):
    """Body of the last `@media (max-width: 760px) {` block (brace matched)."""
    start = html.rindex("@media (max-width: 760px) {")
    i = html.index("{", start)
    depth = 0
    for j in range(i, len(html)):
        depth += html[j] == "{"
        depth -= html[j] == "}"
        if depth == 0:
            return html[i + 1 : j], start, j
    raise AssertionError("unbalanced")


def test_floating_reload_button():
    html = _html()
    assert 'id="fab-reload"' in html and 'aria-label="更新"' in html
    assert "#fab-reload { display: none; }" in html  # hidden outside the phone media query
    assert "position: fixed; right: 12px" in html and "safe-area-inset-bottom" in html
    assert 'for (const id of ["reload-btn", "fab-reload"])' in html  # same handler as the header button
    assert "if (reloading) return;" in html
    # cancelling the confirm returns before `reloading`/busy are set, so the button can be pressed again
    i = html.index("const doReload")
    body = html[i : html.index("};", i)]
    assert body.index("confirm(") < body.index("reloading = true") < body.index('classList.add("busy")')
    assert "return;" in body[body.index("confirm(") : body.index("reloading = true")]


def test_floating_reload_avoids_qbar_memo_and_only_mode():
    html = _html()
    m = re.search(r"body\.hasq\.mob #fab-reload \{ bottom: calc\((\d+)px", html)
    q = re.search(r"body\.hasq\.mob #toast, body\.hasq\.mob #qmemo-btn \{ bottom: calc\((\d+)px", html)
    assert m and q and int(m.group(1)) >= int(q.group(1)) + 44  # memo button is 44px high
    pad = re.search(r"body\.hasq\.mob #main \{ padding-bottom: calc\((\d+)px", html)
    assert int(pad.group(1)) >= int(m.group(1)) + 52
    assert "body.only:not(.guest) #fab-reload { display: none; }" in html
    assert "body.only #fab-reload" not in html  # guest ?only= view must keep a reload button on phones
    assert html.index("#fab-reload { display: none; }") < html.index("position: fixed; right: 12px; z-index: 58")


def test_viewport_meta():
    assert '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">' in _html()


def test_narrow_portrait_header_does_not_overlap_tabs():
    html = _html()
    i = html.rindex("@media (max-width: 480px) {")
    block = html[i : html.index("</style>")]
    assert "header { position: static" in block
    assert "min-height: 44px" in block and "env(safe-area-inset-top" in block
    assert "mask-image" in block
    assert 'inline: "center"' in html


def test_nav_scroll_only_on_actual_rerender():
    html = _html()
    i = html.index("function setHTMLCached(id, html) {")
    body = html[i : html.index("// ---------- people", i)]
    assert body.index("el.dataset.last === html) return") < body.index("scrollIntoView")
    assert 'querySelectorAll("nav button.active")' in body  # sub tabs too


def test_mobile_rules_are_inside_media_and_last():
    html = _html()
    block, start, end = _mobile_block(html)
    for rule in ("overflow-x: hidden", "font-size: 16px", "overflow-wrap: anywhere",
                 "main { padding-left: 12px", ".card { padding: 14px; }", "white-space: pre-wrap"):
        assert rule in block, rule
    # html only (not body) gets overflow-x: hidden
    assert re.search(r"(?m)^\s*html \{[^}]*overflow-x: hidden", block)
    assert not re.search(r"html, body \{[^}]*overflow-x: hidden", html)
    # nothing after the mobile block may override the phone padding
    after = html[end : html.index("</style>")]
    assert not re.search(r"(^|\s)(\.card|main)\s*\{[^}]*padding", after)
    # desktop padding rules come before the mobile block
    assert html.index(".card { padding: 18px 20px; }") < start
    assert html.index("main { padding: 16px 24px 48px; }") < start


def test_no_global_wrap_changes_outside_media():
    html = _html()
    block, start, end = _mobile_block(html)
    outside = html[:start] + html[end:]
    assert "pre { overflow-x: auto; white-space: pre-wrap" not in outside
    assert ".card, .list, .viewer, .tile { overflow-wrap: anywhere; }" not in outside
    assert "main, .card, .split > *, .dash > * { min-width: 0; max-width: 100%; }" not in outside


def test_phone_single_scroller_and_dvh():
    html = _html()
    block, _, _ = _mobile_block(html)
    assert ".tablewrap, .list, .dash .esc, .dash .tasksq, pre.log, .gantt-wrap.big { max-height: none; }" in block
    assert "height: 100dvh" in html
    i = html.index("body.chat-open { overflow: hidden; }")
    assert "max-width: 960px" in html[html.rindex("@media", 0, i):i]  # scroll lock is phone/tablet only


def test_mobile_table_rules():
    block, _, _ = _mobile_block(_html())
    assert ".card.small .tablewrap { overflow-x: auto; }" in block
    assert "table td, table th { overflow-wrap: normal; }" in block


def test_history_and_agent_tables_are_wrapped():
    html = _html()
    opener = "<div class='tablewrap'><table><tr>"
    for head in ("<th>月</th><th>状態</th><th>期日の変更</th><th>メモ</th>",
                 "<th>エージェント</th><th>API 換算</th><th>回数</th>"):
        i = html.index(head)
        assert html[i - len(opener) + len("<tr>") - len("<tr>") : i].endswith(opener), head
        j = html.index("</table>", i)
        assert html[j : j + len("</table></div>")] == "</table></div>", head


def test_devreq_table_does_not_trap_vertical_swipe_on_phone():
    html = _html()
    assert '<div class="tablewrap dqwrap"><table><tr><th>#</th>' in html
    block, _, _ = _mobile_block(html)
    rules = dict(re.findall(r"(\.dqwrap(?: tr:first-child > th)?) \{([^}]*)\}", block))
    wrap = rules[".dqwrap"]
    # only vertical overflow allowed is hidden (auto height, nothing clipped); never auto/scroll
    assert re.search(r"overflow-y:\s*hidden", wrap) and "max-height: none" in wrap
    assert not re.search(r"overflow-y:\s*(auto|scroll)|overflow:\s*(auto|scroll)", wrap)
    assert "touch-action" not in wrap  # would block pinch zoom
    assert "position: static" in rules[".dqwrap tr:first-child > th"]  # no sticky header inside the wrapper
    # nothing in the phone-only (<=640px) rules turns #main into a vertical scroller
    tail = html[html.index("phone UI (<= 640px)"):]
    assert not re.search(r"#main[^{]*\{[^}]*overflow-y:\s*(auto|scroll)", tail)


def test_devreq_phone_card_list_and_status_filter():
    html = _html()
    i = html.index("@media (max-width: 640px) {  /* requests tab only")
    block = html[i : html.index("\n  }", i)]
    assert ".dq-desk { display: none; }" in block and ".dq-mob { display: block; }" in block
    assert "min-height: 44px" in block and "font-size: 14px" in block
    assert ".dq-mob { display: none; }" in html[:i]  # PC keeps the table
    for key in ("data-dqfilter", "nakama.dqfilter", 'id="dq-more"', "function dqEditor(", "state.dqLimit"):
        assert key in html
    # filter / more buttons are routed by the shared click handler
    assert "[data-dqfilter],#dq-more" in html
    # finished requests: newest first by `updated`
    assert '(b.updated || "").localeCompare(a.updated || "")' in html
    # the guest scope is unchanged: still the family-only API list
    assert "devreq.for_family() if guest else devreq.load()" in (INDEX.parents[1] / "ui.py").read_text(encoding="utf-8")


def test_popovers_stay_inside_viewport_on_phone():
    html = _html()
    i = html.index("@media (max-width: 640px) {  /* phone: detail popovers")
    block = html[i : html.index("\n  }", i)]
    assert ".crstep .tip" in block and "details.memenu .menu" in block
    assert "position: fixed" in block and "max-width: calc(100vw - 16px)" in block
    assert "overflow-y: auto" in block and "overflow-wrap: anywhere" in block
    assert "function popFit()" in html and 'addEventListener("resize", popFit)' in html


def test_home_tiles_square_three_columns_scoped():
    html = _html()
    assert html.count('class="tiles home-tiles"') == 1  # other tabs keep plain .tiles
    assert ".tiles.home-tiles { grid-template-columns: repeat(3, minmax(0, 150px))" in html
    assert ".tiles.home-tiles .tile { aspect-ratio: 1 / 1" in html
    assert "body.mob .mt-body .tiles.home-tiles { grid-template-columns: repeat(5, minmax(0, 1fr))" in html
    assert "home-tiles .tile { order" not in html  # display order is left untouched
