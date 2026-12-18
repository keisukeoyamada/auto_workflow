"""Offline tests for 稼働予定/実績 (shared work-record workbook): proposals, summary, suggestions, reminders."""
from datetime import date, datetime

import pytest

from nakama.work import workplan as wp


def _row(n, day, task, plan, actual, menu="運用作業"):
    return {"row": n, "date": day, "kind": "運用", "major": "-", "minor": "-", "menu": menu, "task": task,
            "content": task + "の内容", "flag": "", "plan": plan, "actual": actual}


@pytest.fixture()
def book(monkeypatch):
    rows = [_row(10, "2026-11-30", "定例", 2.0, 2.0), _row(11, "2026-11-30", "調査", 4.0, 5.0, "問合せ"),
            _row(20, "2026-12-01", "定例", 1.0, 1.0), _row(21, "2026-12-01", "調査", 3.0, 3.0, "問合せ"),
            _row(30, "2026-12-02", "定例", 1.0, 0.0), _row(31, "2026-12-02", "調査", 3.0, 0.0, "問合せ")]
    data = {"rows": rows, "catalog": {"Web証明書更新対応": {"kind": "運用", "major": "インフラ対応", "minor": "-", "menu": "基盤"},
                                       "定例": {"kind": "管理", "major": "-", "minor": "-", "menu": "MTG"}},
            "last_dated": 31, "source": "open", "read_at": "2026-12-02T09:00:00"}
    monkeypatch.setattr(wp, "load", lambda force=False: data)
    monkeypatch.setattr(wp, "settings", lambda: {"path": "x.xlsx", "member": "Me", "sheet": "s", "header_row": 3})
    hours = {"2026-11-30": 7.0, "2026-12-01": 6.0, "2026-12-02": 8.0}
    monkeypatch.setattr(wp, "_working_hours", lambda: hours)
    return data


def test_summary_flags_the_gap_with_kintai(book):
    s = wp.summary("2026-12", today=date(2026, 12, 2))
    assert [(d["date"], d["actual"], d["gap"]) for d in s["days"]] == [("2026-12-01", 4.0, 2.0), ("2026-12-02", 0.0, None)]
    assert s["by_task"][0]["name"] == "調査" and s["months"] == ["2026-12", "2026-11"]


def test_actuals_spread_kintai_hours_by_plan(book):
    a = wp.propose_actuals("2026-12-02")             # nothing entered yet: 8h spread 1:3
    assert [r["proposed"] for r in a["rows"]] == [2.0, 6.0] and a["note"] == ""
    a = wp.propose_actuals("2026-12-01")             # filled but 4h vs 勤怠 6h: scaled up, total matches
    assert sum(r["proposed"] for r in a["rows"]) == 6.0 and "勤怠に合わせた" in a["note"]
    assert wp.propose_actuals("2026-12-05")["rows"] == []


def test_actuals_stay_on_half_hours_when_kintai_is_not(book, monkeypatch):
    # 勤怠 11.2h (not a 0.5h step): every proposal is a 0.5h step and the total is 11h, not 11.2h
    monkeypatch.setattr(wp, "_working_hours", lambda: {"2026-12-01": 11.2, "2026-12-02": 10.6})
    for day in ("2026-12-01", "2026-12-02"):
        got = [r["proposed"] for r in wp.propose_actuals(day)["rows"]]
        assert all(x * 2 == int(x * 2) for x in got), got
    assert sum(r["proposed"] for r in wp.propose_actuals("2026-12-01")["rows"]) == 11.0
    assert sum(r["proposed"] for r in wp.propose_actuals("2026-12-02")["rows"]) == 10.5


def test_entered_rows_over_kintai_are_scaled_down_even_with_open_rows(book, monkeypatch):
    rows = [r for r in book["rows"] if r["date"] == "2026-12-01"]
    rows[0]["actual"], rows[1]["actual"] = 9.0, 0.0              # one row left empty, the other already over 勤怠
    monkeypatch.setattr(wp, "_working_hours", lambda: {"2026-12-01": 6.0})
    a = wp.propose_actuals("2026-12-01")
    assert sum(r["proposed"] for r in a["rows"]) == 6.0 and a["rows"][1]["proposed"] == 0.0


def test_plan_copies_the_latest_day_with_its_actuals(book):
    p = wp.propose_plan("2026-12-03")
    assert p["from"] == "2026-12-02" and not p["exists"]
    assert [(r["task"], r["plan"], r["actual"], r["date"]) for r in p["rows"]] == [("定例", 1.0, 0.0, "2026-12-03"), ("調査", 3.0, 0.0, "2026-12-03")]
    assert p["tsv"].splitlines()[0].split("\t") == ["運用", "-", "-", "運用作業", "", "定例", "定例の内容", "", "2026/12/03", "1", "0"]
    assert wp.propose_plan("2026-12-02")["exists"] is True


def test_suggest_from_every_task_name(book):
    assert [x["task"] for x in wp.suggest("証明書更新")] == ["Web証明書更新対応"]
    assert wp.suggest("") == []


def test_reminders_morning_and_afternoon(book):
    keys = [r["key"] for r in wp.reminders(datetime(2026, 12, 3, 9, 45))]
    assert keys == ["workplan-plan-2026-12-03", "workplan-actual-2026-12-02"]
    assert [r["key"] for r in wp.reminders(datetime(2026, 12, 2, 15, 0))] == ["workplan-actual-2026-12-02"]
    assert wp.reminders(datetime(2026, 12, 2, 12, 0)) == []


def test_settings_reject_non_excel(monkeypatch, tmp_path):
    monkeypatch.setattr(wp, "SETTINGS", tmp_path / "s.json")
    with pytest.raises(wp.WorkplanError):
        wp.save_settings("C:/x/notes.txt", "Me")


def test_elapsed_skips_lunch(monkeypatch):
    monkeypatch.setattr(wp, "settings", lambda: {"day_start": "10:00", "lunch": "13:00-14:00"})
    at = lambda h, m: wp.elapsed_hours("2026-12-02", datetime(2026, 12, 2, h, m))  # noqa: E731
    assert (at(9, 30), at(12, 30), at(13, 30), at(16, 0)) == (0.0, 2.5, 3.0, 5.0)
    assert wp.elapsed_hours("2026-12-01", datetime(2026, 12, 2, 16, 0)) is None   # past days: no clock


def test_apply_gaps_writes_every_day_off_by_half_an_hour(book, monkeypatch):
    written = {}
    monkeypatch.setattr(wp, "apply_actuals", lambda day, values: written.setdefault(day, values))
    r = wp.apply_gaps("2026-12", today=date(2026, 12, 3))     # 12/1: 4h vs 6h, 12/2: 0h vs 8h
    assert [d["date"] for d in r["done"]] == ["2026-12-01", "2026-12-02"]
    assert sum(v["actual"] for v in written["2026-12-02"].values()) == 8.0  # each row carries its 作業名 for the check


class _Cell:
    def __init__(self, grid, r, c):
        self.grid, self.key = grid, (r, c)

    @property
    def Value(self):  # noqa: N802 - COM style
        return self.grid.get(self.key)

    @Value.setter
    def Value(self, v):  # noqa: N802
        self.grid[self.key] = v


class _Sheet:
    """Just enough of an Excel worksheet for append_plan: J..N values, Cells, UsedRange."""
    def __init__(self, rows):  # rows: {row: (serial date, member)}
        self.grid = {}
        for r, (serial, who) in rows.items():
            self.grid[(r, 10)], self.grid[(r, 7)], self.grid[(r, 14)] = serial, "x", who
        self.last = max(rows) + 5
        self.UsedRange = type("U", (), {"Row": 1, "Rows": type("R", (), {"Count": self.last})()})()

    def Cells(self, r, c):  # noqa: N802
        return _Cell(self.grid, r, c)

    def Range(self, a, b):  # noqa: N802
        rows = range(1, self.last + 1)
        return type("V", (), {"Value": tuple(tuple(self.grid.get((r, c)) for c in range(10, 15)) for r in rows)})()


def _serial(day):
    return (date.fromisoformat(day) - date(1899, 12, 30)).days


def test_extra_rows_are_inserted_below_my_rows_of_the_day(monkeypatch):
    sheet = _Sheet({5: (_serial("2026-12-04"), "Me"), 6: (_serial("2026-12-04"), "Me"), 7: (_serial("2026-12-04"), "他の人")})
    monkeypatch.setattr(wp, "_sheet_for_write", lambda: ({"member": "Me", "header_row": 3}, sheet))
    inserted = []

    def fake_insert(ws, at, count, like):  # shift everything from `at` down, like Excel's 行の挿入
        inserted.append((at, count, like))
        ws.grid = {((r + count if r >= at else r), c): v for (r, c), v in ws.grid.items()}
        ws.last += count
    monkeypatch.setattr(wp, "_insert_rows", fake_insert)
    row = {"task": "定常運用問い合わせ（202612）", "plan": 1, "actual": 0.5}
    with pytest.raises(wp.WorkplanError):
        wp.append_plan("2026-12-04", [row])                       # the day's plan exists: refused
    r = wp.append_plan("2026-12-04", [row], extra=True)
    assert inserted == [(7, 1, 6)] and r["first_row"] == 7       # right below my last row of the day
    assert sheet.grid[(7, 7)] == row["task"] and sheet.grid[(7, 12)] == 0.5
    assert sheet.grid[(8, 14)] == "他の人"                          # the other person's row moved down
    with pytest.raises(wp.WorkplanError):
        wp.append_plan("2026-12-05", [row], extra=True)          # no plan yet for that day


def _inserting(monkeypatch, sheet):
    monkeypatch.setattr(wp, "_sheet_for_write", lambda: ({"member": "Me", "header_row": 3}, sheet))
    inserted = []

    def fake_insert(ws, at, count, like):  # shift everything from `at` down, like Excel's 行の挿入
        inserted.append((at, count, like))
        ws.grid = {((r + count if r >= at else r), c): v for (r, c), v in ws.grid.items()}
        ws.last += count
    monkeypatch.setattr(wp, "_insert_rows", fake_insert)
    return inserted


def test_a_new_day_goes_at_the_end_of_its_date_block(monkeypatch):
    # 12/10: Me, 原口 / 12/11: 原口 only, then a blank row and 大輝 12/11, then 12/12: my 12/11 goes below 大輝's 12/11 row
    sheet = _Sheet({5: (_serial("2026-12-10"), "Me"), 6: (_serial("2026-12-10"), "原口"), 7: (_serial("2026-12-11"), "原口"),
                    8: (_serial("2026-12-11"), "原口"), 10: (_serial("2026-12-11"), "大輝"), 11: (_serial("2026-12-12"), "原口")})
    inserted = _inserting(monkeypatch, sheet)
    r = wp.append_plan("2026-12-11", [{"task": "A", "plan": 1}, {"task": "各種MTG", "plan": 2}])
    assert inserted == [(11, 2, 10)] and r["first_row"] == 11          # inserted, the row above lends its format
    assert [sheet.grid[(i, 14)] for i in (7, 8, 10, 11, 12, 13)] == ["原口", "原口", "大輝", "Me", "Me", "原口"]
    assert sheet.grid[(11, 7)] == "各種MTG" and sheet.grid[(12, 7)] == "A"  # meetings first
    with pytest.raises(wp.WorkplanError):
        wp.append_plan("2026-12-11", [{"task": "B", "plan": 1}])         # the day's plan exists: refused


def test_a_day_without_rows_goes_in_date_order(monkeypatch):
    sheet = _Sheet({5: (_serial("2026-12-03"), "原口"), 6: (_serial("2026-12-05"), "原口")})
    inserted = _inserting(monkeypatch, sheet)
    wp.append_plan("2026-12-04", [{"task": "A", "plan": 1}])             # between 12/3 and 12/5
    assert inserted == [(6, 1, 5)] and sheet.grid[(6, 14)] == "Me" and sheet.grid[(7, 14)] == "原口"
    wp.append_plan("2026-12-01", [{"task": "B", "plan": 1}])             # before every date: above the first one
    assert inserted[-1] == (5, 1, 5) and sheet.grid[(5, 7)] == "B"


def test_first_plan_ever_is_inserted_below_the_last_dated_row(monkeypatch):
    sheet = _Sheet({5: (_serial("2026-12-04"), "他の人")})
    inserted = _inserting(monkeypatch, sheet)
    assert wp.append_plan("2026-12-05", [{"task": "A", "plan": 1}])["first_row"] == 6
    assert inserted == [(6, 1, 5)]                                       # inserted, never written over a row


def test_columns_come_from_the_header_row(monkeypatch):
    monkeypatch.setattr(wp, "settings", lambda: {"header_row": 3})
    # the sheet after two columns were removed (no blank F, no 見込/実績)
    header = ("#", "作業分類", "大分類", "小分類", "作業概要", "作業名", "内容", "対応日", "見込工数(h)", "実績工数(h)",
              "GAP(h)※見積もりより超", "作業者", "備考")
    cols = wp.detect_columns(header)
    assert cols["task"] == 6 and cols["date"] == 8 and cols["who"] == 12 and "flag" not in cols
    monkeypatch.setattr(wp, "COLS", dict(cols))
    lay = wp.layout()
    assert lay["keys"] == ["kind", "major", "minor", "menu", "task", "content", "date", "plan", "actual"] and lay["who"] == "L"
    row = {"kind": "運用", "major": "問合せ", "minor": "-", "menu": "x", "task": "t", "content": "c", "date": "2026-12-04", "plan": 1, "actual": 0.5}
    assert wp.to_tsv([row]).split("\t") == ["運用", "問合せ", "-", "x", "t", "c", "2026/12/04", "1", "0.5"]
    with pytest.raises(wp.WorkplanError):
        wp.detect_columns(("#", "作業名", "内容"))                                 # 作業者 etc. missing


def test_a_header_change_is_reported_and_confirmed(tmp_path, monkeypatch):
    monkeypatch.setattr(wp, "HEADER_FILE", tmp_path / "header.json")
    old = ["#", "作業分類", "大分類", "小分類", "作業概要", "", "作業名", "内容", "見込/実績", "対応日", "見込工数(h)", "実績工数(h)", "GAP", "作業者"]
    new = ["#", "作業分類", "大分類", "小分類", "作業概要", "作業名", "内容", "対応日", "見込工数(h)", "実績工数(h)", "GAP", "作業者"]
    wp._note_header(old)
    assert not wp.header_status()["changed"]                                  # first read: remembered
    wp._note_header(new)
    st = wp.header_status()
    assert st["changed"] and "I 列「見込/実績」が無くなった" in st["changes"] and any("作業者" in c and "N 列 → L 列" in c for c in st["changes"])
    wp.confirm_header()
    assert not wp.header_status()["changed"]
    wp._note_header(new)
    assert not wp.header_status()["changed"]                                  # the confirmed layout is the new normal


def test_a_change_right_of_the_used_columns_is_adopted_without_stopping(tmp_path, monkeypatch):
    monkeypatch.setattr(wp, "HEADER_FILE", tmp_path / "header.json")
    used = ["#", "作業分類", "大分類", "小分類", "作業概要", "作業名", "内容", "対応日", "見込工数(h)", "実績工数(h)", "GAP", "作業者", "備考"]
    wp._note_header(used + ["移管作業", "SB支援", "計上年月"])
    wp._note_header(used + ["移管作業", "計上年月"])                          # a column after 備考 removed
    st = wp.header_status()
    assert not st["changed"] and "O 列「SB支援」が無くなった" in st["auto"]
    wp._note_header(["#", "追加"] + used[1:] + ["移管作業", "計上年月"])        # a column inside the used ones: stop
    assert wp.header_status()["changed"]


def test_actuals_check_the_task_and_read_back(monkeypatch):
    sheet = _Sheet({5: (_serial("2026-12-04"), "Me")})
    sheet.grid[(5, 7)] = "定例"
    monkeypatch.setattr(wp, "_sheet_for_write", lambda: ({"member": "Me", "header_row": 3}, sheet))
    monkeypatch.setattr(wp, "COLS", {"task": 7, "content": 8, "date": 10, "plan": 11, "actual": 12, "who": 14})
    r = wp.apply_actuals("2026-12-04", {"5": {"actual": 1.5, "content": "西村さん問い合わせ", "task": "定例"}})
    assert r["verified"] and sheet.grid[(5, 12)] == 1.5 and sheet.grid[(5, 8)] == "西村さん問い合わせ"
    with pytest.raises(wp.WorkplanError):
        wp.apply_actuals("2026-12-04", {"5": {"actual": 1, "task": "別の作業"}})   # the row is not the one on screen
    assert sheet.grid[(5, 12)] == 1.5                                           # nothing written by the refusal
    wp.apply_actuals("2026-12-04", {"5": {"actual": 2.6, "task": "定例"}})       # not a 0.5h step: rounded, not refused
    assert sheet.grid[(5, 12)] == 2.5
    with pytest.raises(wp.WorkplanError):
        wp.apply_actuals("2026-12-04", {"5": {"actual": 25, "task": "定例"}})    # out of range is still refused


def test_meetings_always_come_first(monkeypatch):
    # whatever the order on screen: タスク外MTG, then the other meetings, then the rest (12/10)
    assert [wp.mtg_rank(r) for r in ({"task": "各種MTG", "content": "タスク外MTG(朝会、夕会)"}, {"task": "定例会議"},
                                     {"task": "定常作業", "content": "SLO集計"})] == [0, 1, 2]
    sheet = _Sheet({5: (_serial("2026-12-04"), "Me"), 6: (_serial("2026-12-04"), "他の人")})
    monkeypatch.setattr(wp, "_sheet_for_write", lambda: ({"member": "Me", "header_row": 3}, sheet))

    def fake_insert(ws, at, count, like):
        ws.grid = {((r + count if r >= at else r), c): v for (r, c), v in ws.grid.items()}
        ws.last += count
    monkeypatch.setattr(wp, "_insert_rows", fake_insert)
    rows = [{"task": "定常作業"}, {"task": "顧客MTG"}, {"task": "各種MTG", "content": "タスク外MTG(朝会)"}]
    wp.append_plan("2026-12-05", rows)                              # a new day, below the last 12/4 row
    assert [sheet.grid[(i, 7)] for i in (7, 8, 9)] == ["各種MTG", "顧客MTG", "定常作業"]
    assert sheet.grid[(6, 14)] == "他の人"
    # added later the same day: a meeting goes among the meetings, not below the last row
    r = wp.append_plan("2026-12-05", [{"task": "別の会議"}, {"task": "調査"}], extra=True)
    assert [sheet.grid[(i, 7)] for i in range(7, 12)] == ["各種MTG", "顧客MTG", "別の会議", "定常作業", "調査"]
    assert r["rows"] == [9, 11] and sheet.grid[(6, 14)] == "他の人"
    # another タスク外MTG added: on top of the day
    wp.append_plan("2026-12-05", [{"task": "各種MTG", "content": "タスク外MTG(夕会)"}], extra=True)
    assert sheet.grid[(7, 8)] == "タスク外MTG(朝会)" and sheet.grid[(8, 8)] == "タスク外MTG(夕会)"


class _Interior:
    def __init__(self):
        self.Color, self.ColorIndex = 16777215, -4142


class _ColorSheet(_Sheet):
    """_Sheet plus cell fills (Interior), for 移管作業."""
    def __init__(self, rows):
        super().__init__(rows)
        self.fill = {}

    def Cells(self, r, c):  # noqa: N802
        cell = _Cell(self.grid, r, c)
        cell.Interior = self.fill.setdefault((r, c), _Interior())
        return cell


def test_transfer_comes_from_past_rows_or_is_asked_in_yellow(monkeypatch):
    transfers = {"問い合わせ対応": "問い合わせ区分A", "障害対応": "障害区分B"}
    assert wp.task_key("問い合わせ対応（202612）") == "問い合わせ対応"
    assert wp.task_key("202612障害対応") == "障害対応"
    assert wp.transfer_for({"kind": "運用", "task": "問い合わせ対応（202701）"}, transfers) == ("問い合わせ区分A", False)
    assert wp.transfer_for({"kind": "運用", "task": "新しい作業（202612）"}, transfers) == ("", True)   # never given: ask
    assert wp.transfer_for({"kind": "管理", "task": "定例MTG"}, transfers) == ("", False)                   # greyed kinds: nothing
    assert wp.transfer_for({"kind": "運用", "task": "x", "transfer": "既に入力"}, transfers) == ("", False)

    sheet = _ColorSheet({5: (_serial("2026-12-18"), "Me"), 6: (_serial("2026-12-18"), "Me"), 7: (_serial("2026-12-18"), "Me")})
    for r, kind, task in ((5, "運用", "問い合わせ対応（202612）"), (6, "運用", "新しい作業（202612）"), (7, "管理", "定例MTG")):
        sheet.grid[(r, 2)], sheet.grid[(r, 7)] = kind, task
    monkeypatch.setattr(wp, "_sheet_for_write", lambda: ({"member": "Me", "header_row": 3}, sheet))
    monkeypatch.setattr(wp, "COLS", {"kind": 2, "task": 7, "content": 8, "date": 10, "plan": 11, "actual": 12, "transfer": 13, "who": 14})
    monkeypatch.setattr(wp, "load", lambda force=False: {"transfers": transfers})
    r = wp.apply_actuals("2026-12-18", {"5": 1, "6": 2, "7": 1})
    assert r["transfer"] == {"filled": 1, "ask": 1}
    assert sheet.grid[(5, 13)] == "問い合わせ区分A" and sheet.fill[(5, 13)].Color == 16777215
    assert not sheet.grid.get((6, 13)) and sheet.fill[(6, 13)].Color == wp.YELLOW                   # new task: yellow
    assert not sheet.grid.get((7, 13)) and sheet.fill[(7, 13)].Color == 16777215                    # 管理: untouched
    transfers["新しい作業"] = "問い合わせ区分A"                                       # answered at the meeting
    wp.apply_actuals("2026-12-18", {"6": 2})
    assert sheet.grid[(6, 13)] == "問い合わせ区分A" and sheet.fill[(6, 13)].ColorIndex == wp.NO_FILL
