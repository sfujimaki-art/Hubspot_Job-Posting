"""AirWork の課金の取り込み: schema_version 2 (2026-12-03).

HR_HR docs/job-copy/media-performance-expansion-2026-12-02.md 4.1・4.3・4.5:
  行の上の数 = all (合計)、sponsored = sponsor、organic = organic (課金 0)、応募開始数を残す。
  sponsor + organic = all にならない求人は書かない。既定は今の v1 のまま。
"""
from __future__ import annotations

import json
import zipfile

from scripts.job_application_sync import airwork_billing_import as imp
from scripts.job_application_sync.fetchers import aw_billing_fetcher as bf
from scripts.job_application_sync.fetchers.aw_csv_fetcher import login_file_tag
from scripts.job_application_sync.tests.test_aw_billing_20261014 import (
    LOGIN_A, FakeHub, OpenHub, orec, rec)

HEADER = "抽出期間,キャンペーン,求人タイトル,参照番号,表示回数,クリック数,応募開始数,応募数,利用金額"
P = "2025/05/05 - 2025/05/11"


def csv_text(rows):
    return "﻿" + HEADER + "\n" + "\n".join(rows) + ("\n" if rows else "")


def line(ref, imps, clicks, starts, apps, cost):
    return f"{P},c,t,{ref},{imps},{clicks},{starts},{apps},{cost}"


def make_zip(root, total, sponsor, organic, week="2025-05-05", login=LOGIN_A):
    d = root / week
    d.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(d / f"billing_{login_file_tag(login)}_{week}.zip", "w") as z:
        z.writestr("all_x.csv", csv_text(total))
        z.writestr("sponsor_x.csv", csv_text(sponsor))
        z.writestr("organic_x.csv", csv_text(organic))
    bf.record_manifest(root, login)


def written_perf(hub, rid):
    props = next(w["properties"] for w in hub.written if w["id"] == rid)
    return json.loads(props["airwork_weekly_perf"]), props


def test_v2_row_has_total_on_top_and_both_parts(tmp_path):
    make_zip(tmp_path, [line("100", 57, 9, 2, 1, "715.0")],
             [line("100", 50, 8, 2, 1, "715.0")], [line("100", 7, 1, 0, 0, "-")])
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=2)
    assert out["schema"] == 2 and out["written"] == 1
    perf, props = written_perf(hub, "1")
    assert perf["schema_version"] == 2 and perf["basis"] == "total"
    assert perf["rows"] == [{
        "period_start": "2025-05-05", "period_end": "2025-05-11",
        "impressions": 57, "clicks": 9, "apply_starts": 2, "applications": 1, "cost_yen": 715,
        "sponsored": {"impressions": 50, "clicks": 8, "apply_starts": 2, "applications": 1,
                      "cost_yen": 715},
        "organic": {"impressions": 7, "clicks": 1, "apply_starts": 0, "applications": 0,
                    "cost_yen": 0},
        "no_paid_ads": False}]
    # 課金の額は合計でも変わらない。応募は無料の分も入る
    assert props["airwork_cost_total"] == 715 and props["airwork_applications_last4w"] == 1
    assert "airwork_apply_starts_last4w" not in props   # --new-summary のときだけ


def test_v2_organic_only_week_is_kept_as_no_paid_ads(tmp_path):
    make_zip(tmp_path, [line("100", 7, 1, 1, 1, "0")], [], [line("100", 7, 1, 1, 1, "-")])
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    imp.run(hub, tmp_path, apply=True, schema=2)
    perf, props = written_perf(hub, "1")
    row = perf["rows"][0]
    assert row["no_paid_ads"] is True and row["applications"] == 1 and row["cost_yen"] == 0
    assert row["sponsored"] == {"impressions": 0, "clicks": 0, "apply_starts": 0,
                                "applications": 0, "cost_yen": 0}
    assert props["airwork_cpa_last4w"] == 0


def test_v2_sum_mismatch_listing_is_not_written(tmp_path):
    make_zip(tmp_path, [line("100", 57, 9, 2, 1, "715.0"), line("101", 10, 1, 0, 0, "100.0")],
             [line("100", 50, 8, 2, 1, "715.0"), line("101", 10, 1, 0, 0, "100.0")],
             [line("100", 6, 1, 0, 0, "-")])          # 100 は表示が 1 合わない
    hub = FakeHub([rec("1", "100", LOGIN_A), rec("2", "101", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=2)
    assert out["errors"]["sum_mismatch_keys"] == 1 and out["errors"]["sum_mismatch_rows"] == 1
    assert [w["id"] for w in hub.written] == ["2"]


def test_v2_zip_missing_a_kind_is_counted_and_skipped(tmp_path):
    d = tmp_path / "2025-05-05"
    d.mkdir()
    with zipfile.ZipFile(d / f"billing_{login_file_tag(LOGIN_A)}_2025-05-05.zip", "w") as z:
        z.writestr("sponsor_x.csv", csv_text([line("100", 50, 8, 2, 1, "715.0")]))
    bf.record_manifest(tmp_path, LOGIN_A)
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=2)
    assert out["errors"] == {"missing_csv_kind": 1} and hub.written == []


def test_v2_upgrades_existing_v1_rows_and_replaces_weeks_with_csv(tmp_path):
    v1 = {"schema_version": 1, "source": "airwork", "job_id": "100",
          "captured_at": "2025-05-01T00:00:00Z", "rows": [
              {"period_start": "2025-04-28", "period_end": "2025-05-04", "impressions": 5,
               "clicks": 1, "cost_yen": 100, "applications": 0},
              {"period_start": "2025-05-05", "period_end": "2025-05-11", "impressions": 50,
               "clicks": 8, "cost_yen": 715, "applications": 1}]}
    make_zip(tmp_path, [line("100", 57, 9, 2, 1, "715.0")],
             [line("100", 50, 8, 2, 1, "715.0")], [line("100", 7, 1, 0, 0, "-")])
    hub = FakeHub([rec("1", "100", LOGIN_A, json.dumps(v1))])
    imp.run(hub, tmp_path, apply=True, schema=2)
    perf, _ = written_perf(hub, "1")
    old, new = perf["rows"]
    # ZIP の無い v1 の週: 上の数は sponsored へ移し、上の数と organic は null (2026-12-04 指示)。
    # 課金だけは上にも入れる (無料は 0 円なので 合計 = 有料。2026-12-07)
    assert old == {"period_start": "2025-04-28", "period_end": "2025-05-04", "impressions": None,
                   "clicks": None, "apply_starts": None, "applications": None, "cost_yen": 100,
                   "sponsored": {"impressions": 5, "clicks": 1, "apply_starts": None,
                                 "applications": 0, "cost_yen": 100},
                   "organic": None}
    # ZIP を読み直せる週は ZIP の値 (上 = all、organic の課金は 0)
    assert new["impressions"] == 57 and new["organic"]["impressions"] == 7
    assert new["organic"]["cost_yen"] == 0 and new["sponsored"]["cost_yen"] == 715
    # 要約の課金は、上が null の週は sponsored の課金で数える
    _, props = written_perf(hub, "1")
    assert props["airwork_cost_total"] == 815


def test_v2_organic_cost_in_csv_is_a_mismatch(tmp_path):
    """無料の分に課金があるのは合計の確認で外す (書かずに数える)。"""
    make_zip(tmp_path, [line("100", 57, 9, 2, 1, "800.0")],
             [line("100", 50, 8, 2, 1, "715.0")], [line("100", 7, 1, 0, 0, "85.0")])
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=2)
    assert out["errors"].get("sum_mismatch_keys") == 1 and hub.written == []


def test_v2_is_idempotent_and_v1_default_is_unchanged(tmp_path):
    make_zip(tmp_path, [line("100", 57, 9, 2, 1, "715.0")],
             [line("100", 50, 8, 2, 1, "715.0")], [line("100", 7, 1, 0, 0, "-")])
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    imp.run(hub, tmp_path, apply=True, schema=2, new_summary=True)
    _, props = written_perf(hub, "1")
    assert props["airwork_apply_starts_last4w"] == 2
    assert props["airwork_organic_applications_last4w"] == 0
    hub.records[0]["properties"].update({k: str(v) for k, v in props.items()})
    hub.written.clear()
    again = imp.run(hub, tmp_path, apply=True, schema=2, new_summary=True)
    assert again["skipped_same"] == 1 and hub.written == []
    # 既定 (schema 1) は今までどおり sponsor だけ・v1
    hub2 = FakeHub([rec("1", "100", LOGIN_A)])
    imp.run(hub2, tmp_path, apply=True)
    perf1, _ = written_perf(hub2, "1")
    assert perf1["schema_version"] == 1 and perf1["rows"][0]["impressions"] == 50
    assert "apply_starts" not in perf1["rows"][0]


def test_v2_zero_fill_rows_have_both_parts(tmp_path):
    make_zip(tmp_path, [line("100", 57, 9, 2, 1, "715.0")],
             [line("100", 50, 8, 2, 1, "715.0")], [line("100", 7, 1, 0, 0, "-")])
    hub = OpenHub([rec("1", "100", LOGIN_A)], [orec("1", "100", LOGIN_A), orec("2", "101", LOGIN_A)])
    imp.run(hub, tmp_path, apply=True, zero_fill=True, schema=2)
    perf, _ = written_perf(hub, "2")
    zero = {"impressions": 0, "clicks": 0, "apply_starts": 0, "applications": 0, "cost_yen": 0}
    assert perf["rows"] == [{"period_start": "2025-05-05", "period_end": "2025-05-11", **zero,
                             "sponsored": zero, "organic": zero, "no_paid_ads": True}]


def test_cli_rejects_new_summary_without_v2(monkeypatch):
    import pytest
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", "dummy")
    with pytest.raises(SystemExit):
        imp.main(["--new-summary"])
