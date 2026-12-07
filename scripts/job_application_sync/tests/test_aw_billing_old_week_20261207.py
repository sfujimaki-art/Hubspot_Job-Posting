"""本番の置き場には 2026-10-05 より前の週のファイルを保存しない (2026-12-07)。

過去分の作成が AirWork に作った古い週のファイルを、本番の受け取りが拾って取り込んでいたため。
"""
from __future__ import annotations

from datetime import date

from scripts.job_application_sync.fetchers import aw_billing_fetcher as bf


def test_本番の置き場では10月5日より前の週を断る():
    assert bf._refuse_old_week(bf.DEFAULT_OUT_DIR, date(2026, 8, 10))
    assert not bf._refuse_old_week(bf.DEFAULT_OUT_DIR, date(2026, 10, 5))


def test_ほかの置き場では古い週も保存する(tmp_path):
    assert not bf._refuse_old_week(tmp_path, date(2026, 8, 10))


def test_取り込みは本番の置き場の古い週を読まない():
    from scripts.job_application_sync import airwork_billing_import as imp
    data = {("a", "1"): {"2026-08-10": {}, "2026-10-05": {}}, ("a", "2"): {"2026-08-17": {}}}
    assert imp._drop_old_weeks(data) == 2
    assert data == {("a", "1"): {"2026-10-05": {}}}
    assert imp._is_prod_dir(imp.DEFAULT_DIR)
