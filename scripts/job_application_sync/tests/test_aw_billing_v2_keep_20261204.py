"""AirWork の課金の取り込み (2026-12-04):
- schema 1 の毎晩の取り込みでも、すでに v2 の求人は v2 のまま更新する (v1 に戻さない)
- 取引を指定した試し書き (only_ids)
- ZIP の「初回掲載日時」を koukai_kaishi_nichiji に書く
"""
from __future__ import annotations

import json
import zipfile

from scripts.job_application_sync import airwork_billing_import as imp
from scripts.job_application_sync.fetchers import aw_billing_fetcher as bf
from scripts.job_application_sync.fetchers.aw_csv_fetcher import login_file_tag
from scripts.job_application_sync.tests.test_aw_billing_20261014 import LOGIN_A, FakeHub, rec

HEADER = "抽出期間,キャンペーン,求人タイトル,参照番号,初回掲載日時,表示回数,クリック数,応募開始数,応募数,利用金額"
P = "2025/05/05 - 2025/05/11"


def line(ref, imps, cost, first="2025/04/20", n=1):
    return f"{P},c,t,{ref},{first},{imps},{n},{n},{n},{cost}"


def org(ref, imps):
    return line(ref, imps, "-", n=0)


def make_zip(root, rows_all, rows_sp, rows_org, week="2025-05-05"):
    d = root / week
    d.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(d / f"billing_{login_file_tag(LOGIN_A)}_{week}.zip", "w") as z:
        for name, rows in (("all_x.csv", rows_all), ("sponsor_x.csv", rows_sp), ("organic_x.csv", rows_org)):
            z.writestr(name, "﻿" + HEADER + "\n" + "\n".join(rows) + "\n")
    bf.record_manifest(root, LOGIN_A)


def perf_of(hub, rid):
    props = next(w["properties"] for w in hub.written if w["id"] == rid)
    return json.loads(props["airwork_weekly_perf"]), props


def v2_perf():
    return json.dumps({"schema_version": 2, "source": "airwork", "job_id": "100",
                       "captured_at": "x", "basis": "total", "rows": []})


def test_schema1でもv2の求人はv2のまま_v1の求人はv1(tmp_path):
    make_zip(tmp_path, [line("100", 57, "715"), line("200", 10, "100")],
             [line("100", 50, "715"), line("200", 10, "100")], [org("100", 7)])
    hub = FakeHub([rec("1", "100", LOGIN_A, v2_perf()), rec("2", "200", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=1)
    assert out["kept_v2"] == 1 and out["written"] == 2
    p1, _ = perf_of(hub, "1")
    p2, _ = perf_of(hub, "2")
    assert p1["schema_version"] == 2 and p1["rows"][0]["impressions"] == 57
    assert p2["schema_version"] == 1


def test_取引で絞ると指定の求人だけ書く(tmp_path):
    make_zip(tmp_path, [line("100", 57, "715"), line("200", 10, "100")],
             [line("100", 50, "715"), line("200", 10, "100")], [org("100", 7)])
    hub = FakeHub([rec("1", "100", LOGIN_A), rec("2", "200", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=2, only_ids=["2"])
    assert [w["id"] for w in hub.written] == ["2"] and out["to_write"] == 1


def test_初回掲載日時を開始日に書き_同じなら書かない(tmp_path):
    make_zip(tmp_path, [line("100", 57, "715", first="2025/04/20")],
             [line("100", 57, "715", first="2025/04/20")], [])
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=2)
    _, props = perf_of(hub, "1")
    assert out["start_date_to_write"] == 1
    assert imp.norm(props["koukai_kaishi_nichiji"]) == "2025-04-20"
    # 2 回目: HubSpot に入った値で比べて、何も書かない
    r = hub.records[0]["properties"]
    r.update(props)
    hub.written.clear()
    out = imp.run(hub, tmp_path, apply=True, schema=2)
    assert out["to_write"] == 0 and hub.written == []


def test_no_paid_adsを含む求人を数える(tmp_path):
    make_zip(tmp_path, [line("100", 7, "0", n=0)], [], [org("100", 7)])
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=False, schema=2)
    assert out["with_no_paid_ads"] == 1


class ReadHub(FakeHub):
    def read_ids(self, ids):
        return [r for r in self.records if r["id"] in set(ids)]


def test_取引を指定したv2では_実績の無いv1の求人もv2に作り直す(tmp_path):
    make_zip(tmp_path, [line("200", 10, "100")], [line("200", 10, "100")], [])
    v1 = json.dumps({"schema_version": 1, "source": "airwork", "job_id": "100", "captured_at": "x",
                     "rows": [{"period_start": "2025-05-05", "period_end": "2025-05-11", "impressions": 0,
                               "clicks": 0, "applications": 0, "cost_yen": 0, "no_paid_ads": True},
                              {"period_start": "2025-04-28", "period_end": "2025-05-04", "impressions": 5,
                               "clicks": 1, "applications": 0, "cost_yen": 50}]})
    hub = ReadHub([rec("1", "100", LOGIN_A, v1), rec("2", "200", LOGIN_A), rec("3", "300", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=2, only_ids=["1", "2", "3"])
    assert out["converted_v1"] == 1 and out["written"] == 2      # 3 は値なし = 飛ばす
    perf, _ = perf_of(hub, "1")
    rows = {r["period_start"]: r for r in perf["rows"]}
    assert perf["schema_version"] == 2
    assert rows["2025-05-05"]["impressions"] == 0 and rows["2025-05-05"]["organic"]["impressions"] == 0
    assert rows["2025-04-28"]["impressions"] is None and rows["2025-04-28"]["sponsored"]["cost_yen"] == 50
    hub.records[0]["properties"].update(perf_of(hub, "1")[1])
    hub.records[1]["properties"].update(perf_of(hub, "2")[1])
    hub.written.clear()
    assert imp.run(hub, tmp_path, apply=True, schema=2, only_ids=["1", "2", "3"])["to_write"] == 0


class PerfHub(FakeHub):
    def listings_with_perf(self):
        return [r for r in self.records if (r.get("properties") or {}).get("airwork_weekly_perf")]


def test_全件の切り替えでは_取引を絞らなくても実績の無いv1の求人をv2に作り直す(tmp_path):
    """2026-12-07: --schema 2 --convert-v1 で、今回の ZIP に無い版1の求人も全部 v2 にする。"""
    make_zip(tmp_path, [line("200", 10, "100")], [line("200", 10, "100")], [])
    v1 = json.dumps({"schema_version": 1, "source": "airwork", "job_id": "100", "captured_at": "x",
                     "rows": [{"period_start": "2025-04-28", "period_end": "2025-05-04", "impressions": 5,
                               "clicks": 1, "applications": 0, "cost_yen": 50}]})
    hub = PerfHub([rec("1", "100", LOGIN_A, v1), rec("2", "200", LOGIN_A), rec("3", "300", LOGIN_A, v2_perf())])
    assert imp.run(hub, tmp_path, apply=False, schema=2)["converted_v1"] == 0     # 指定しなければ作り直さない
    out = imp.run(hub, tmp_path, apply=True, schema=2, convert_v1=True)
    assert out["converted_v1"] == 1 and sorted(w["id"] for w in hub.written) == ["1", "2"]
    perf, _ = perf_of(hub, "1")
    row = perf["rows"][0]
    assert perf["schema_version"] == 2 and row["impressions"] is None and row["organic"] is None
    assert row["sponsored"]["cost_yen"] == 50
    for i in (0, 1):
        hub.records[i]["properties"].update(perf_of(hub, hub.records[i]["id"])[1])
    hub.written.clear()
    assert imp.run(hub, tmp_path, apply=True, schema=2, convert_v1=True)["to_write"] == 0


def test_作り直した週は上の課金を入れ_版2で課金が空の週も埋める(tmp_path):
    """2026-12-07: HR_HR は行の上の cost_yen だけを読む。作り直した週も課金が消えないように。"""
    make_zip(tmp_path, [line("200", 10, "100")], [line("200", 10, "100")], [])
    v1 = json.dumps({"schema_version": 1, "source": "airwork", "job_id": "100", "captured_at": "x",
                     "rows": [{"period_start": "2025-04-28", "period_end": "2025-05-04", "impressions": 5,
                               "clicks": 1, "applications": 0, "cost_yen": 50}]})
    hole = {"period_start": "2025-04-28", "period_end": "2025-05-04", "impressions": None, "clicks": None,
            "apply_starts": None, "applications": None, "cost_yen": None, "organic": None,
            "sponsored": {"impressions": 5, "clicks": 1, "apply_starts": None, "applications": 0, "cost_yen": 70}}
    v2 = json.dumps({"schema_version": 2, "source": "airwork", "job_id": "300", "captured_at": "x",
                     "basis": "total", "rows": [hole]})
    hub = PerfHub([rec("1", "100", LOGIN_A, v1), rec("3", "300", LOGIN_A, v2)])
    out = imp.run(hub, tmp_path, apply=True, schema=2, convert_v1=True)
    assert out["converted_v1"] == 1 and out["repaired_v2_cost"] == 1
    r1 = perf_of(hub, "1")[0]["rows"][0]
    r3 = perf_of(hub, "3")[0]["rows"][0]
    assert r1["cost_yen"] == 50 and r1["impressions"] is None and r1["organic"] is None
    assert r3["cost_yen"] == 70 and r3["sponsored"]["cost_yen"] == 70
    for r in hub.records:
        r["properties"].update(perf_of(hub, r["id"])[1])
    hub.written.clear()
    assert imp.run(hub, tmp_path, apply=True, schema=2, convert_v1=True)["to_write"] == 0
