"""求人・応募の担当コンサルタント (連動) と 応募獲得者 (作成時点) の合わせ方 (2026-12-10)。"""
from __future__ import annotations

from scripts.job_application_sync import sync_consultant as SC

LIVE = "1035880131"   # 生きているステージ (deal_master の DS で書き込み可)
DEALS = {
    "d1": {"dealstage": LIVE, "createdate": "2026-01-01T00:00:00Z", "contract_start_date": "2026-01-01",
           "consultant": "200", "dealname": "a"},
    "d2": {"dealstage": LIVE, "createdate": "2026-06-01T00:00:00Z", "contract_start_date": "2026-06-01",
           "consultant": "300", "dealname": "b"},
}
HIST = {
    "d1": [{"value": "100", "timestamp": "2026-01-01T00:00:00Z"},
           {"value": "200", "timestamp": "2026-03-01T00:00:00Z"}],
    "d2": [{"value": "300", "timestamp": "2026-06-01T00:00:00Z"}],
}
ACTIVE = {"100", "200", "300"}


def test_履歴からその時点の値():
    assert SC.value_at(HIST["d1"], "2026-02-01T00:00:00Z") == "100"
    assert SC.value_at(HIST["d1"], "2026-04-01T00:00:00Z") == "200"
    assert SC.value_at(HIST["d1"], "2025-12-01T00:00:00Z") is None


def test_作成時点はその時に作られていた取引から選ぶ(monkeypatch):
    monkeypatch.setattr(SC.DM, "is_live", lambda p: True)
    monkeypatch.setattr(SC.DM, "is_option", lambda p: False)
    # 2月: d2 はまだ無い → d1 の 2月時点 = 100
    assert SC.snapshot_owner(["d1", "d2"], DEALS, HIST, "2026-02-01T00:00:00Z") == "100"
    # 7月: d2 が今の契約 → 300
    assert SC.snapshot_owner(["d1", "d2"], DEALS, HIST, "2026-07-01T00:00:00Z") == "300"


def test_求人は今の契約のIDと担当と空の応募獲得者を書く(monkeypatch):
    monkeypatch.setattr(SC.DM, "is_live", lambda p: True)
    monkeypatch.setattr(SC.DM, "is_option", lambda p: False)
    lp = {"hs_createdate": "2026-02-01T00:00:00Z"}
    out, why = SC.plan_listing(lp, ["d1", "d2"], DEALS, HIST, ACTIVE)
    assert why == "ok"
    # 応募獲得者は今のコンサル担当で埋める (2026-12-10 ユーザー「今で良い」)
    assert out == {"genkeiyaku_deal_id": "d2", "tantou_consultant": "300", "oubo_kakutokusha": "300"}


def test_応募獲得者は入っていれば変えない(monkeypatch):
    monkeypatch.setattr(SC.DM, "is_live", lambda p: True)
    monkeypatch.setattr(SC.DM, "is_option", lambda p: False)
    lp = {"hs_createdate": "2026-02-01T00:00:00Z", "oubo_kakutokusha": "999",
          "genkeiyaku_deal_id": "d2", "tantou_consultant": "300"}
    assert SC.plan_listing(lp, ["d1", "d2"], DEALS, HIST, ACTIVE) == ({}, "ok")


def test_取引が決まらない求人はIDを空にして担当は触らない():
    lp = {"genkeiyaku_deal_id": "d9", "tantou_consultant": "300"}
    assert SC.plan_listing(lp, None, DEALS, HIST, ACTIVE) == ({"genkeiyaku_deal_id": ""}, "no_deal")


def test_無効なユーザーはユーザー項目に入れない(monkeypatch):
    monkeypatch.setattr(SC.DM, "is_live", lambda p: True)
    monkeypatch.setattr(SC.DM, "is_option", lambda p: False)
    lp = {"genkeiyaku_deal_id": "d2", "oubo_kakutokusha": "1"}
    out, why = SC.plan_listing(lp, ["d2"], DEALS, HIST, {"100"})
    assert why == "inactive" and "tantou_consultant" not in out


def test_応募は姓名を写し_無効なユーザーでも姓名は入れる(monkeypatch):
    monkeypatch.setattr(SC.DM, "is_live", lambda p: True)
    monkeypatch.setattr(SC.DM, "is_option", lambda p: False)
    ap = {"hs_createdate": "2026-07-01T00:00:00Z", "dandangkonsarutanto": "旧"}
    out, why = SC.plan_appt(ap, ["d1", "d2"], DEALS, HIST, set(), {"300": "山田 太郎"})
    assert out == {"dandangkonsarutanto": "山田 太郎"} and why == "ok"   # 無効なので応募獲得者は入れない


def test_コンサル担当が空になったら担当コンサルタントも空にする(monkeypatch):
    monkeypatch.setattr(SC.DM, "is_live", lambda p: True)
    monkeypatch.setattr(SC.DM, "is_option", lambda p: False)
    deals = {"d1": dict(DEALS["d1"], consultant="")}
    lp = {"genkeiyaku_deal_id": "d1", "tantou_consultant": "200", "oubo_kakutokusha": "1"}
    assert SC.plan_listing(lp, ["d1"], deals, HIST, ACTIVE) == ({"tantou_consultant": ""}, "ok")


def test_無効なユーザーは応募獲得者にも入れない(monkeypatch):
    monkeypatch.setattr(SC.DM, "is_live", lambda p: True)
    monkeypatch.setattr(SC.DM, "is_option", lambda p: False)
    lp = {"genkeiyaku_deal_id": "d2", "tantou_consultant": "300"}
    out, _ = SC.plan_listing(lp, ["d2"], DEALS, HIST, {"100"})
    assert "oubo_kakutokusha" not in out
