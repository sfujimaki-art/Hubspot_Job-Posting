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
