

def test_minute_lists_and_unreadable_expressions():
    from nakama.cronja import describe
    assert describe("20,50 8-20 * * *") == "毎日 8〜20 時の毎時 20・50 分"
    assert describe("10,25,40,55 8-22 * * *") == "毎日 8〜22 時の毎時 10・25・40・55 分"
    assert describe("0,30 12 * * mon-fri") == "平日 12:00 / 12:30"
    assert describe("x y z a b") == "x y z a b"   # never raises (the dashboard must not break)
