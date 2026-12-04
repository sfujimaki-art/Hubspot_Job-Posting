# -*- coding: utf-8 -*-
"""エクスポートで確かめていない AW 求人を公開ページで確かめて直す (2026-12-04 依頼)。"""
from datetime import date
import json

import pytest
import requests

from scripts.job_application_sync import aw_unfetched_status as m

TODAY = date(2026, 12, 4)
H = 3600.0


def L(hid, media, seen="2026-11-01", status="公開中", stage="s_open", slug="shop"):
    return {"id": str(hid), "properties": {
        "id_airwork": media, "url_airwork": f"https://arwrk.net/recruit/{slug}/{media}/",
        "airwork_account_login_id": f"login{slug}", "saishuu_csv_kenshutsu_bi": seen,
        "kyuujin_status": status, "hs_pipeline_stage": stage}}


class Resp:
    def __init__(self, code, body=b"", mime="text/html"):
        self.status_code, self.body = code, body
        self.headers = {"Content-Type": mime}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, n):
        yield self.body


class Sess:
    """URL の末尾の求人 ID → 応答。'top' は採用サイトのトップ。"""

    def __init__(self, table):
        self.table, self.urls = table, []

    def get(self, url, **kw):
        self.urls.append(url)
        key = url.rstrip("/").rsplit("/", 1)[-1]
        v = self.table.get(key, 404)
        if isinstance(v, Exception):
            raise v
        if v == 200:
            return Resp(200, f"<html>job {key}</html>".encode())
        if v == "captcha":
            return Resp(200, b"<div class='g-recaptcha'></div>")
        if v == "other":
            return Resp(200, b"<html>top page</html>")
        return Resp(v)


def pager(table):
    return m.Pager(session=Sess(table), sleep=lambda s: None, clock=lambda: 0.0)


def run(tmp_path, published, table, apply=True, now=0.0, ended_now=(), writes=None):
    writes = writes if writes is not None else []

    def write(ups):
        writes.append(ups)
        return {u["id"] for u in ups}, 0
    return m.run(apply=apply, now=now, today=TODAY, fetch=lambda: published,
                 read=lambda ids: [x for x in ended_now if x["id"] in set(ids)],
                 write=write, pager=pager(table),
                 ledger_path=tmp_path / "led.json", end_pending_path=tmp_path / "none.json")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv(m.ENV_SWITCH, raising=False)


def test_最近エクスポートで見た求人は対象外で_古い求人だけ見る():
    pub = [L(1, "100", seen="2026-12-03"), L(2, "200", seen="2026-12-02"), L(3, "300", seen=None)]
    t, c = m.split_targets(pub, TODAY)
    assert [x["id"] for x in t] == ["2", "3"]
    assert [x["id"] for x in c] == ["1"]


def test_aw_end_confirmが見ている求人は除く():
    pub = [L(2, "200"), L(3, "300")]
    t, _ = m.split_targets(pub, TODAY, exclude_ids={"2"})
    assert [x["id"] for x in t] == ["3"]


def test_1回目は印だけ_12時間あけた2回目で公開終了(tmp_path):
    pub = [L(9, "900", seen="2026-12-04"), L(1, "100"), L(2, "200")]
    table = {"900": 200, "100": 404, "200": 200}
    w = []
    s1 = run(tmp_path, pub, table, now=0.0, writes=w)
    assert (s1["first_gone"], s1["second_gone"], s1["alive"]) == (1, 0, 1)
    assert w == []                       # 1 回目は HubSpot を書かない
    led = json.loads((tmp_path / "led.json").read_text(encoding="utf-8"))
    assert list(led["pending"]) == ["1"]
    s2 = run(tmp_path, pub, table, now=6 * H, writes=w)
    assert s2["second_gone"] == 0 and w == []   # 12 時間たっていない
    s3 = run(tmp_path, pub, table, now=13 * H, writes=w)
    assert s3["second_gone"] == 1 and s3["ended_ok"] == 1
    props = w[0][0]["properties"]
    assert props["kyuujin_status"] == "公開終了"
    assert props["douki_moto_filename"] == m.SOURCE_MARK
    assert "baitai_genjoukyou_airwork" not in props   # 媒体の生の値は触らない
    led = json.loads((tmp_path / "led.json").read_text(encoding="utf-8"))
    assert led["pending"] == {} and list(led["ended"]) == ["1"]


def test_間にページが開けたら印を消す(tmp_path):
    pub = [L(9, "900", seen="2026-12-04"), L(1, "100")]
    run(tmp_path, pub, {"900": 200, "100": 404}, now=0.0)
    s = run(tmp_path, pub, {"900": 200, "100": 200}, now=13 * H)
    assert s["cleared"] == 1 and s["second_gone"] == 0
    s = run(tmp_path, pub, {"900": 200, "100": 404}, now=26 * H)
    assert s["first_gone"] == 1 and s["second_gone"] == 0


def test_終了にした求人のページが開けたら公開中に戻す(tmp_path):
    pub = [L(9, "900", seen="2026-12-04"), L(1, "100")]
    run(tmp_path, pub, {"900": 200, "100": 404}, now=0.0)
    run(tmp_path, pub, {"900": 200, "100": 404}, now=13 * H)
    ended = [L(1, "100", status="公開終了")]
    w = []
    s = run(tmp_path, [pub[0]], {"900": 200, "100": 200}, now=40 * H, ended_now=ended, writes=w)
    assert s["reopen_planned"] == 1 and s["reopened_ok"] == 1
    assert w[0][0]["properties"]["kyuujin_status"] == "公開中"
    led = json.loads((tmp_path / "led.json").read_text(encoding="utf-8"))
    assert led["ended"] == {}


def test_エクスポートで公開中に戻った求人は台帳から外して数える(tmp_path):
    (tmp_path / "led.json").write_text(json.dumps({"pending": {}, "ended": {"1": {"at": 0}}}),
                                       encoding="utf-8")
    pub = [L(9, "900", seen="2026-12-04"), L(1, "100", seen="2026-12-04")]
    s = run(tmp_path, pub, {"900": 200}, now=H, ended_now=[pub[1]])
    assert s["reopened_by_export"] == 1
    assert json.loads((tmp_path / "led.json").read_text(encoding="utf-8"))["ended"] == {}


@pytest.mark.parametrize("bad", [403, 429, "captcha"])
def test_403_429_CAPTCHAはその場で止めて何も書かない(tmp_path, bad):
    pub = [L(9, "900", seen="2026-12-04"), L(1, "100"), L(2, "200"), L(3, "300")]
    w = []
    run(tmp_path, pub, {"900": 200, "100": 404, "200": 200, "300": 200}, now=0.0, writes=w)
    s = run(tmp_path, pub, {"900": 200, "100": 404, "200": bad}, now=13 * H, writes=w)
    assert s["stopped"] in ("http_403", "http_429", "captcha")
    assert w == []
    led = json.loads((tmp_path / "led.json").read_text(encoding="utf-8"))
    assert list(led["pending"]) == ["1"]      # 台帳も 1 回目のまま


def test_ネット確認のページが開けなければ何も決めない(tmp_path):
    pub = [L(9, "900", seen="2026-12-04"), L(1, "100")]
    s = run(tmp_path, pub, {"900": 500, "100": 404})
    assert s["stopped"] == "net_check_failed" and s["checked"] == 0
    assert not (tmp_path / "led.json").exists()


def test_通信の失敗が続いたら止める(tmp_path):
    pub = [L(9, "900", seen="2026-12-04")] + [L(i, str(i * 10)) for i in range(1, 8)]
    table = {"900": 200, **{str(i * 10): requests.ConnectionError() for i in range(1, 8)}}
    s = run(tmp_path, pub, table)
    assert s["stopped"] == "network"


def test_200でも求人IDが無いページは決めない(tmp_path):
    pub = [L(9, "900", seen="2026-12-04"), L(1, "100")]
    s = run(tmp_path, pub, {"900": 200, "100": "other"})
    assert s["unknown"] == 1 and s["alive"] == 0 and s["first_gone"] == 0


def test_dry_runは台帳もHubSpotも書かない(tmp_path):
    pub = [L(9, "900", seen="2026-12-04"), L(1, "100")]
    w = []
    s = run(tmp_path, pub, {"900": 200, "100": 404}, apply=False, writes=w)
    assert s["first_gone"] == 1 and w == []
    assert not (tmp_path / "led.json").exists()


def test_環境変数で止める(tmp_path, monkeypatch):
    monkeypatch.setenv(m.ENV_SWITCH, "0")
    sess = Sess({})
    s = m.run(apply=True, today=TODAY, fetch=lambda: pytest.fail("読まない"),
              pager=m.Pager(session=sess), ledger_path=tmp_path / "led.json")
    assert s["stopped"] == "JAS_AW_UNFETCHED_CHECK=0" and sess.urls == []


def test_選考進行中のステージは動かさない():
    p = m.build_reopen_props({"hs_pipeline_stage": next(iter(m._stage.PROTECTED_STAGES))}, "t")
    assert p["kyuujin_status"] == "公開中" and "hs_pipeline_stage" not in p


def test_1秒に1件まで():
    waits = []
    t = [0.0]
    pg = m.Pager(session=Sess({"1": 200, "2": 200}), sleep=waits.append, clock=lambda: t[0])
    pg.get("https://arwrk.net/recruit/a/1/", "1")
    t[0] = 0.3
    pg.get("https://arwrk.net/recruit/a/2/", "2")
    assert waits and abs(waits[0] - 0.7) < 1e-9
