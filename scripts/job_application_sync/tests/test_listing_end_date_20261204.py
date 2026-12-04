# -*- coding: utf-8 -*-
"""掲載終了日 = 実際に公開終了になった日 (2026-12-04 ユーザー決定)。"""
from datetime import datetime, timezone

from scripts.job_application_sync import airwork_import as aw
from scripts.job_application_sync import aw_unfetched_status as un
from scripts.job_application_sync import end_vanished_listings as ev
from scripts.job_application_sync import hrhacker_import as hr
from scripts.job_application_sync import listing_end_date as m

P = m.PROP_ENDED_ON


def test_日本時間の日付():
    assert m.jst_today(datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)) == "2026-12-04"
    assert m.jst_today(datetime(2026, 12, 3, 14, 59, tzinfo=timezone.utc)) == "2026-12-03"


def test_変化のときだけ書く():
    assert m.end_date_props("公開終了", "公開中", "2026-12-04") == {P: "2026-12-04"}
    assert m.end_date_props("公開終了", None, "2026-12-04") == {P: "2026-12-04"}
    assert m.end_date_props("公開終了", "公開終了", "2026-12-04") == {}
    assert m.end_date_props("公開中", "公開終了") == {P: ""}
    assert m.end_date_props("公開前", "公開終了") == {P: ""}
    assert m.end_date_props("公開中", "公開中") == {}
    assert m.end_date_props(None, "公開終了") == {}


def test_HRハッカーの取込_公開終了で日付_公開中に戻ると空():
    p = hr.build_update_props({"original_status": "公開終了"}, {"kyuujin_status": "公開中"},
                              "2026-12-04", "t", "f")
    assert p[P] == m.jst_today()
    p = hr.build_update_props({"original_status": "公開"}, {"kyuujin_status": "公開終了"},
                              "2026-12-04", "t", "f")
    assert p["kyuujin_status"] == "公開中" and p[P] == ""
    p = hr.build_update_props({"original_status": "公開終了"}, {"kyuujin_status": "公開終了"},
                              "2026-12-04", "t", "f")
    assert P not in p          # 終了のままなら書き直さない (最初の終了日を残す)


def test_AirWorkの取込_01で日付_02に戻ると空():
    p = aw.build_update_props({"original_status": "01"}, {"kyuujin_status": "公開中"},
                              "2026-12-04", "t", "f")
    assert p["kyuujin_status"] == "公開終了" and p[P] == m.jst_today()
    p = aw.build_update_props({"original_status": "02"}, {"kyuujin_status": "公開終了"},
                              "2026-12-04", "t", "f")
    assert p["kyuujin_status"] == "公開中" and p[P] == ""


def test_消えた求人の公開終了にも日付():
    ex = {"kyuujin_status": "公開中"}
    assert aw.build_end_missing_props(ex, "t", "f")[P] == m.jst_today()
    assert ev.build_hrh_end_props(ex, "t", "s")[P] == m.jst_today()
    assert ev.build_aw_end_props(ex, "t", "s")[P] == m.jst_today()


def test_公開ページの確認で戻した求人は空():
    p = un.build_reopen_props({"kyuujin_status": "公開終了"}, "t")
    assert p["kyuujin_status"] == "公開中" and p[P] == ""
    assert un.build_end_props({"kyuujin_status": "公開中"}, "t")[P] == m.jst_today()


# ---- 過去分の是正 (backfill_listing_end_date) ----
from collections import Counter  # noqa: E402

from scripts.job_application_sync import backfill_listing_end_date as bf  # noqa: E402


def H(*pairs):
    return [{"timestamp": t, "value": v} for t, v in pairs]


def test_履歴から最後に公開終了になった日_日本時間():
    h = H(("2026-11-02T10:30:00Z", "公開中"), ("2026-11-26T03:31:00Z", "公開終了"))
    assert bf.ended_on(h) == "2026-11-26"
    assert bf.ended_on(H(("2026-10-02T16:35:00Z", "公開中"), ("2026-10-02T16:36:00Z", "公開終了"))) == "2026-10-03"
    assert bf.ended_on(H(("2026-09-11T14:53:00Z", "公開終了"))) is None   # 最初から公開終了
    assert bf.first_open_on(h) == "2026-11-02"


def L(hid, props, hist=()):
    return {"id": hid, "properties": props, "history": list(hist)}


def test_終了日_履歴なしの予定日は空にし_過去の日は残す():
    c, ex = Counter(), []
    assert bf.plan_end(L("1", {"id_hrhakkaa": "9", P: "2030-01-01"}), "2026-12-04", c, ex) == {P: ""}
    assert bf.plan_end(L("2", {"id_hrhakkaa": "9", P: "2026-05-01"}), "2026-12-04", c, ex) == {}
    assert bf.plan_end(L("3", {"id_hrhakkaa": "9", P: "2026-11-26"},
                         H(("2026-11-02T10:30:00Z", "公開中"), ("2026-11-26T03:31:00Z", "公開終了"))),
                       "2026-12-04", c, ex) == {}   # 同じなら書かない


def test_開始日_ZIPが先_無ければ履歴_同じなら書かない():
    c, ex = Counter(), []
    p = {"id_airwork": "100", "airwork_account_login_id": "a"}
    hist = H(("2026-08-01T00:00:00Z", "公開中"))
    assert bf.plan_start(L("1", dict(p), hist), {("a", "100"): "2026-04-20"}, c, ex) == {
        "koukai_kaishi_nichiji": bf.start_value("2026-04-20")}
    assert bf.plan_start(L("1", dict(p), hist), {}, c, ex) == {
        "koukai_kaishi_nichiji": bf.start_value("2026-08-01")}
    same = dict(p, koukai_kaishi_nichiji="2026-08-01T00:00:00Z")
    assert bf.plan_start(L("1", same, hist), {}, c, ex) == {}
    assert bf.plan_start(L("1", dict(p)), {}, c, ex) == {}       # 取れない
