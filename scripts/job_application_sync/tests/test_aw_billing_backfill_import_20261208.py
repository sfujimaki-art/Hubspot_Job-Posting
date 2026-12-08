"""AirWork の課金の取り込み (2026-12-08): 過去分の置き場から入れるとき
- 初回掲載日は、ほかの置き場も合わせていちばん早い日を使う (遅い日で上書きしない)
- before_week より新しい週は取り込まない
"""
from __future__ import annotations

from scripts.job_application_sync import airwork_billing_import as imp
from scripts.job_application_sync.tests.test_aw_billing_20261014 import LOGIN_A, FakeHub, rec
from scripts.job_application_sync.tests.test_aw_billing_v2_keep_20261204 import line, make_zip, perf_of


def test_初回掲載日はほかの置き場も見て早い日を使う(tmp_path):
    prod, back = tmp_path / "prod", tmp_path / "back"
    make_zip(prod, [line("100", 5, "50", first="2025/04/20")], [line("100", 5, "50", first="2025/04/20")], [])
    make_zip(back, [line("100", 5, "50", first="2025/03/01")], [line("100", 5, "50", first="2025/03/01")], [],
             week="2025-03-03")
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    imp.run(hub, prod, apply=True, schema=2, first_dirs=[back])
    _, props = perf_of(hub, "1")
    assert imp.norm(props["koukai_kaishi_nichiji"]) == "2025-03-01"
    # 指定しなければ従来どおりその置き場の日
    hub2 = FakeHub([rec("1", "100", LOGIN_A)])
    imp.run(hub2, prod, apply=True, schema=2)
    assert imp.norm(perf_of(hub2, "1")[1]["koukai_kaishi_nichiji"]) == "2025-04-20"


def march(ref, imps, cost):
    return line(ref, imps, cost).replace("2025/05/05 - 2025/05/11", "2025/03/03 - 2025/03/09")


def test_before_weekより新しい週は取り込まない(tmp_path):
    make_zip(tmp_path, [line("100", 5, "50")], [line("100", 5, "50")], [], week="2025-05-05")
    make_zip(tmp_path, [march("100", 7, "70")], [march("100", 7, "70")], [], week="2025-03-03")
    hub = FakeHub([rec("1", "100", LOGIN_A)])
    out = imp.run(hub, tmp_path, apply=True, schema=2, before_week="2025-05-05")
    perf, _ = perf_of(hub, "1")
    assert [r["period_start"] for r in perf["rows"]] == ["2025-03-03"]
    assert out["new_week_rows_ignored"] >= 1
