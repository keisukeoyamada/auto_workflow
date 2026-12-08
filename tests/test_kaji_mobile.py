"""The chore board on a phone: touch scrolls the board, only a long press drags a magnet, repaints keep the scroll."""
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")


def test_phone_css_lets_touch_scroll_over_magnets():
    i = HTML.index("phone: touch on a magnet scrolls the board")
    block = HTML[i : HTML.index(".kj-mag.ghost", i)]
    assert "@media (max-width: 640px)" in block
    assert "touch-action: pan-x pan-y" in block
    # the desktop rule is untouched
    assert ".kj-mag.plan { touch-action: none; cursor: grab;" in HTML


def test_phone_block_comes_after_base_rules():
    m = HTML.index("phone: touch on a magnet scrolls the board")
    for base in (".kj-mag.plan { touch-action: none", ".kj-board { background", ".kj-board .kj-task { text-align"):
        assert HTML.index(base) < m, base


def test_touch_drag_needs_long_press():
    i = HTML.index("function kjDragStart(ev)")
    body = HTML[i : HTML.index("function kjAskMinutes", i)]
    assert 'ev.pointerType === "touch"' in body
    assert "setTimeout(() =>" in body and "passive: false" in body
    assert 'e.type === "pointercancel"' in body


def test_first_row_chore_name_stays_sticky_and_long_names_wrap():
    # the generic "first row th" reset must not un-stick the first chore name / corner
    reset = HTML.index(".kj-board table tr:first-child > th { position: static")
    fix = HTML.index(".kj-board table tr:first-child > th.kj-task", reset)
    assert "position: sticky" in HTML[fix : HTML.index("}", fix)]
    task = HTML[HTML.index(".kj-board .kj-task { text-align"):]
    task = task[: task.index("}")]
    assert "white-space: normal" in task and "max-width" in task and "nowrap" not in task


def test_history_is_a_folded_block_at_the_bottom():
    i = HTML.index("function kjHistory(d)")
    body = HTML[i : HTML.index("function kjStats", i)]
    assert '<details class="card kj-histbox"' in body and "<summary>" in body
    paint = HTML[HTML.rindex('<div id="kj">${head}'):]
    paint = paint[: paint.index("`;")]
    assert paint.index("kj-top") < paint.index("kjStats(d)") < paint.index("kjHistory(d)") < paint.index("kjDialog(d)")
    assert "${photo}${kjHistory(d)}" not in HTML
def test_highlighted_chore_name_stays_opaque_white():
    i = HTML.index(".kj-board th.kj-task.hl-row")
    rule = HTML[i : HTML.index("}", i)]
    assert "background: #fff !important" in rule


def test_repaint_keeps_scroll_position():
    i = HTML.index("function kjPaint()")
    body = HTML[i : HTML.index("function kjStatusLine", i)]
    assert "scrollLeft" in body and "window.scrollTo" in body


def test_add_row_is_single_and_last_row_of_the_table():
    i = HTML.index("function kjTable(d)")
    body = HTML[i : HTML.index("function kjPlanned", i)]
    assert body.count('class="kj-addrow"') == 1
    assert body.index("${rows}") < body.index("</tbody>") < body.index('<tfoot><tr class="kj-addrow">') < body.index("</tfoot></table>")


def test_chore_table_is_not_sortable_so_add_row_stays_last():
    i = HTML.index("const NOSORT")
    assert ".kj-board table" in HTML[i : HTML.index("\n", i)]


def test_quick_controls_are_tap_only_and_phone_sized():
    i = HTML.index("function kjQuick(d)")
    body = HTML[i : HTML.index("function kjStatusLine", i)]
    for needle in ('id="kj-qadd"', "data-kjq=", "data-kjqdone=", "data-kjqundo=", "完了", "戻す"):
        assert needle in body, needle
    assert "kjAskMinutes" not in body  # minutes are optional: no prompt on the short path
    assert "${kjQuick(d)}" in HTML
    assert ".kj-quick .btn { min-height: 44px; }" in HTML
    j = HTML.index("function kjClick(ev)")
    click = HTML[j : HTML.index("function kjDragStart", j)]
    assert "kjComplete(" in click and "kjUncomplete(" in click and "kjQuickAdd(" in click


def test_quick_area_has_no_korekara_label():
    i = HTML.index("function kjQuick(d)")
    body = HTML[i : HTML.index("function kjStatusLine", i)]
    assert "これから" not in body
    assert 'class="kj-qlist">${open}' in body  # the list of planned magnets stays


def test_quick_help_is_folded_by_default():
    i = HTML.index("function kjQuick(d)")
    body = HTML[i : HTML.index("function kjStatusLine", i)]
    assert '<details class="kj-help"><summary><b>かんたん操作</b></summary>' in body
    assert "<details class=\"kj-help\" open" not in body
    assert "①家事名を入れて「置く」（上の人の磁石が今日の分に入ります） ②やったら「完了」 ③まちがえたら「戻す」。表のドラッグでもできます。" in body
    assert body.index("</details>") < body.index('id="kj-qname"')
    assert ".kj-help summary" in HTML and "min-height: 44px" in HTML


def test_family_requests_tab_lives_in_family_group_and_is_opt_in():
    i = HTML.index("function spaceGroups(")
    body = HTML[i : HTML.index("\n}\n", i)]
    assert "familyDevreq()" in body and 'concat("devreq")' in body
    j = HTML.index("function syncSpace(")
    assert 'state.tab === "devreq" && curSpace() === "family"' in HTML[j : j + 400]
    ui = (Path(__file__).resolve().parents[1] / "nakama" / "ui.py").read_text(encoding="utf-8")
    assert '"family_devreq": family_devreq()' in ui and 'cfg.get("family_devreq") is True' in ui
