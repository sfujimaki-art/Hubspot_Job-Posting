"""過去分の作成が作った週のファイルを、本番の受け取りが本番の置き場に保存しない (2026-12-09)。

10/05 以降の週の欠けを別の置き場に作るとき、本番がそのファイルを拾うと夜間の取り込みで
ユーザーの確認前に HubSpot に入るため。本番が自分で頼んだ週は従来どおり保存する。
"""
from __future__ import annotations

from datetime import date

from scripts.job_application_sync.fetchers import aw_billing_fetcher as bf

W = date(2026, 10, 12)
OTHER = date(2026, 11, 30)


def test_記録した週は頼んでいなければ本番に保存しない(tmp_path):
    f = tmp_path / "foreign.json"
    bf.mark_foreign_week("user-a", W, path=f)
    assert bf._refuse_foreign_week(bf.DEFAULT_OUT_DIR, "user-a", W, OTHER, path=f)
    assert bf._refuse_foreign_week(bf.DEFAULT_OUT_DIR, "user-a", W, None, path=f)


def test_本番が頼んだ週なら記録にあっても保存する(tmp_path):
    f = tmp_path / "foreign.json"
    bf.mark_foreign_week("user-a", W, path=f)
    assert not bf._refuse_foreign_week(bf.DEFAULT_OUT_DIR, "user-a", W, W, path=f)


def test_記録に無い週や別の口座は保存する(tmp_path):
    f = tmp_path / "foreign.json"
    bf.mark_foreign_week("user-a", W, path=f)
    assert not bf._refuse_foreign_week(bf.DEFAULT_OUT_DIR, "user-a", OTHER, None, path=f)
    assert not bf._refuse_foreign_week(bf.DEFAULT_OUT_DIR, "user-b", W, None, path=f)


def test_ほかの置き場では断らない(tmp_path):
    f = tmp_path / "foreign.json"
    bf.mark_foreign_week("user-a", W, path=f)
    assert not bf._refuse_foreign_week(tmp_path, "user-a", W, OTHER, path=f)


def test_記録は重複せずIDをそのまま書かない(tmp_path):
    f = tmp_path / "foreign.json"
    bf.mark_foreign_week("user-a", W, path=f)
    bf.mark_foreign_week("user-a", W, path=f)
    assert len(bf.foreign_weeks(f)) == 1
    assert "user-a" not in f.read_text(encoding="utf-8")


def test_記録が無い_壊れているときは空(tmp_path):
    assert bf.foreign_weeks(tmp_path / "none.json") == set()
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert bf.foreign_weeks(bad) == set()
