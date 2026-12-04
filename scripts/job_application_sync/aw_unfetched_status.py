# -*- coding: utf-8 -*-
"""エクスポートで確かめていない AirWork の「公開中」求人を、公開ページで確かめて直す (2026-12-04)。

★なぜ要るか (依頼 recruit-media-pipeline docs/requests/2026-12-04_airwork-unfetched-status.md)
  エクスポートから消えた求人を公開終了にする処理 (airwork_import の §24-3 の例外・aw_end_confirm) は、
  その回にエクスポートを取った口座の中だけで動く。毎晩の巡回が取りに行かない口座 (受注の一覧に無い・
  アカウント情報で解決できない・ログインできない) の求人は、AirWork で掲載が終わっても誰も
  kyuujin_status を更新せず「公開中」のまま残る (2026-12-04 時点で 331 件、うち 210 件は 11-27 に 404)。

★やること
  1. 対象: kyuujin_status=公開中・id_airwork ありの求人のうち、最終CSV検出日が STALE_DAYS 日以上前
     (または空) のもの = 直近のエクスポートで状態を確かめていない求人。aw_end_confirm が見ている
     求人 (取得した口座で 20% を超えて消えた分) は二重に見ないので除く。
  2. 公開ページ (url_airwork) を 1 秒に 1 件まで開き、応答だけで決める (ログインはしない)。
       404/410                  → ページが無い
       200 (HTML・求人 ID を含む) → ページがある
       403/429・CAPTCHA         → その場で止める (何も書かない。回避しない)
       それ以外                  → 決めない
     先に、最近エクスポートに載った求人のページ (無ければ採用サイトのトップ) が開けることを確かめる。
     開けなければネットの問題とみなし、何も決めない。
  3. 2 回続けて (CONFIRM_AFTER_HOURS 時間以上あけて) ページが無い求人だけ公開終了にする。
     1 回目は台帳に印を付けるだけ。間にページが開けたら印を消す。
  4. この仕組みで公開終了にした求人は台帳に残し、毎回ページを見る。開けたら公開中に戻す。
     エクスポートに「02」で載って公開中に戻った分は (airwork_import の通常の更新)、台帳から外して数える。
  書く項目は状態だけ (kyuujin_status・ステージ・今回CSV検出フラグ・最終同期日・同期元ファイル名)。
  baitai_genjoukyou_airwork (媒体で最後に見た生の値) と求人票の中身は触らない。

止める: 環境変数 JAS_AW_UNFETCHED_CHECK=0 (JAS_AW_END_MISSING と同じ形)。
台帳: data/job_application_sync/aw_unfetched_status.json (JAS_AW_UNFETCHED_LEDGER で変更可)
  {"pending": {hubspot_id: {"first_gone": epoch, "last_gone": epoch}},
   "ended":   {hubspot_id: {"at": epoch}}}

CLI (既定は dry-run。台帳も HubSpot も書かない。件数だけ出す。名前・ID・URL は出さない):
  python scripts/job_application_sync/aw_unfetched_status.py           # dry-run
  python scripts/job_application_sync/aw_unfetched_status.py --apply   # 台帳と HubSpot を書く
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import requests

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.job_application_sync import aw_listing_images as _im  # noqa: E402
from scripts.job_application_sync import end_vanished_listings as _ev  # noqa: E402
from scripts.job_application_sync import listing_stage as _stage  # noqa: E402
from scripts.job_application_sync import listing_end_date as _end  # noqa: E402
from scripts.job_application_sync.fetchers.aw_pace import _file_lock  # noqa: E402

BASE = "https://api.hubapi.com"
ENV_SWITCH = "JAS_AW_UNFETCHED_CHECK"
LEDGER_PATH = Path(os.environ.get(
    "JAS_AW_UNFETCHED_LEDGER",
    str(REPO / "data" / "job_application_sync" / "aw_unfetched_status.json")))
END_PENDING_PATH = Path(os.environ.get(
    "JAS_AW_END_PENDING", str(REPO / "data" / "job_application_sync" / "aw_end_pending.json")))
STALE_DAYS = 2                 # 最終CSV検出日がこれ以上前なら「直近のエクスポートで確かめていない」
CONFIRM_AFTER_HOURS = float(os.environ.get("JAS_AW_UNFETCHED_CONFIRM_HOURS", "12"))
MAX_PAGES = int(os.environ.get("JAS_AW_UNFETCHED_MAX_PAGES", "1500"))
PAGE_INTERVAL = max(1.0, _im.PAGE_INTERVAL)   # 1 秒に 1 件まで (短くはしない)
MAX_TRANSPORT_FAILS = 5        # 通信の失敗が続いたら止める (ネットの問題)
READ_BYTES = 512 * 1024        # 200 のとき、求人 ID と CAPTCHA の有無を見るために読む上限
SOURCE_MARK = "aw_unfetched_status"   # 同期元ファイル名の欄に書く目印 (新しいプロパティは作らない)
ENDED_KEEP_DAYS = 180

PROP_STATUS = "kyuujin_status"
PROP_STAGE = "hs_pipeline_stage"
PROP_AW_ID = "id_airwork"
PROP_AW_URL = "url_airwork"
PROP_AW_LOGIN = "airwork_account_login_id"
PROP_SEEN = "saishuu_csv_kenshutsu_bi"
PROP_SYNCED = "doukisaishuujikoku"
PROP_FILENAME = "douki_moto_filename"
PROPS = [PROP_AW_ID, PROP_AW_URL, PROP_AW_LOGIN, PROP_SEEN, PROP_STATUS, PROP_STAGE]

_CAPTCHA = re.compile(rb"captcha|g-recaptcha|hcaptcha|cf-challenge|challenge-platform", re.I)

GONE, ALIVE, UNKNOWN = "gone", "alive", "unknown"


class Blocked(Exception):
    """403/429/CAPTCHA。回避せずに止める。"""


def disabled() -> bool:
    return os.environ.get(ENV_SWITCH, "1") == "0"


# ---- 公開ページ ---------------------------------------------------------------
def page_url(props: dict) -> Optional[str]:
    media = str((props or {}).get(PROP_AW_ID) or "").strip()
    site = _im.own_site((props or {}).get(PROP_AW_URL), media)
    if not site:
        return None
    try:
        return _im.job_url(site, media)
    except _im.CaptureError:
        return None


def probe(session, url: str, media_id: str = "") -> str:
    """公開ページの応答を GONE / ALIVE / UNKNOWN にする。403/429・CAPTCHA は Blocked。

    通信の失敗は requests.RequestException をそのまま上げる (呼び出し側が数える)。
    """
    with session.get(url, stream=True, allow_redirects=False, timeout=(10, 30)) as r:
        code = r.status_code
        if code in (403, 429):
            raise Blocked(f"http_{code}")
        if code in (404, 410):
            return GONE
        if code != 200:
            return UNKNOWN
        mime = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if mime not in ("text/html", "application/xhtml+xml"):
            return UNKNOWN
        raw = bytearray()
        for chunk in r.iter_content(65536):
            raw.extend(chunk)
            if len(raw) >= READ_BYTES:
                break
    body = bytes(raw)
    if _CAPTCHA.search(body):
        raise Blocked("captcha")
    if media_id and media_id.encode() not in body:
        return UNKNOWN          # 求人のページと言い切れない (トップへの差し替え等)
    return ALIVE


class Pager:
    """1 秒に 1 件まで。通信の失敗が MAX_TRANSPORT_FAILS 回続いたら止める。"""

    def __init__(self, session=None, sleep=time.sleep, clock=time.monotonic):
        self.session = session or requests.Session()
        self.sleep, self.clock = sleep, clock
        self.last: Optional[float] = None
        self.fails = 0
        self.pages = 0

    def get(self, url: str, media_id: str = "") -> str:
        if self.last is not None:
            wait = PAGE_INTERVAL - (self.clock() - self.last)
            if wait > 0:
                self.sleep(wait)
        self.last = self.clock()
        self.pages += 1
        try:
            res = probe(self.session, url, media_id)
        except requests.RequestException:
            self.fails += 1
            if self.fails >= MAX_TRANSPORT_FAILS:
                raise Blocked("network")
            return UNKNOWN
        self.fails = 0
        return res


# ---- 対象の選び方 -------------------------------------------------------------
def is_stale(props: dict, today: date) -> bool:
    d = _ev.parse_date((props or {}).get(PROP_SEEN))
    return d is None or (today - d).days >= STALE_DAYS


def split_targets(published: list, today: date, exclude_ids=()) -> tuple[list, list]:
    """公開中の求人を (確かめる対象, ネット確認用の対照) に分ける。"""
    ex = {str(x) for x in exclude_ids}
    targets, controls = [], []
    for l in published:
        p = l.get("properties") or {}
        if str(l["id"]) in ex:
            continue
        if is_stale(p, today):
            targets.append(l)
        elif page_url(p):
            controls.append(l)
    return targets, controls


def end_confirm_pending_ids(path: Path = None) -> set:
    p = Path(path or END_PENDING_PATH)
    try:
        return set((json.loads(p.read_text(encoding="utf-8")).get("pending") or {}).keys())
    except (OSError, ValueError, AttributeError):
        return set()


# ---- 台帳 ---------------------------------------------------------------------
def _read(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        d = {}
    d.setdefault("pending", {})
    d.setdefault("ended", {})
    return d


def _write(p: Path, d: dict, now: float) -> None:
    cutoff = now - ENDED_KEEP_DAYS * 86400
    d["ended"] = {k: v for k, v in d["ended"].items() if float(v.get("at", 0)) >= cutoff}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def decide_ends(ledger: dict, target_ids, results: dict, now: float) -> tuple[set, int, int]:
    """台帳 (ledger["pending"]) を更新し、今回公開終了にする ID を返す。

    results: {id: GONE/ALIVE/UNKNOWN} (今回見た分だけ)。
    返り値: (confirm, first, cleared)。confirm は書けたら mark_ended で pending から外す。
    """
    pend = ledger["pending"]
    targets = {str(x) for x in target_ids}
    cleared = 0
    for hid in [k for k in pend if k not in targets]:   # 公開中でなくなった・エクスポートで確かめられた
        del pend[hid]
        cleared += 1
    confirm, first = set(), 0
    for hid, res in results.items():
        hid = str(hid)
        if res == ALIVE:
            if pend.pop(hid, None) is not None:
                cleared += 1
        elif res == GONE:
            e = pend.get(hid)
            if e and now - float(e.get("first_gone", now)) >= CONFIRM_AFTER_HOURS * 3600:
                confirm.add(hid)
                e["last_gone"] = now
            elif e:
                e["last_gone"] = now
            else:
                pend[hid] = {"first_gone": now, "last_gone": now}
                first += 1
    return confirm, first, cleared


# ---- 書く中身 -----------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_end_props(existing: dict, now_iso: str) -> dict:
    return _ev.build_aw_end_props(existing, now_iso, SOURCE_MARK)


def build_reopen_props(existing: dict, now_iso: str) -> dict:
    """公開ページが開けた求人を公開中に戻す。検出フラグ・媒体原ステータスは触らない。"""
    p = {PROP_STATUS: "公開中", PROP_SYNCED: now_iso, PROP_FILENAME: SOURCE_MARK}
    p.update(_stage.stage_props("公開中", (existing or {}).get(PROP_STAGE)))
    p.update(_end.end_date_props("公開中", (existing or {}).get(PROP_STATUS)))   # 掲載終了日を空に
    return p


# ---- HubSpot ------------------------------------------------------------------
def fetch_published() -> list:
    from scripts.job_application_sync import hs_paging
    return hs_paging.search_all_by_id(
        "0-420", PROPS,
        [{"propertyName": PROP_STATUS, "operator": "EQ", "value": "公開中"},
         {"propertyName": PROP_AW_ID, "operator": "HAS_PROPERTY"}])


def read_listings(ids) -> list:
    from scripts.job_application_sync import hs_paging
    ids = [str(x) for x in ids]
    out = []
    for i in range(0, len(ids), 100):
        j = hs_paging.post_retry(f"{BASE}/crm/v3/objects/0-420/batch/read",
                                 {"inputs": [{"id": x} for x in ids[i:i + 100]],
                                  "properties": PROPS})
        out.extend({"id": str(o["id"]), "properties": o.get("properties") or {}}
                   for o in j.get("results", []))
    return out


def write_updates(updates: list) -> tuple[set, int]:
    """batch/update。書けた ID の集合と、書けなかった件数を返す。"""
    from scripts.job_application_sync import hs_paging
    ok, ng = set(), 0
    for i in range(0, len(updates), 100):
        chunk = updates[i:i + 100]
        try:
            j = hs_paging.post_retry(f"{BASE}/crm/v3/objects/0-420/batch/update",
                                     {"inputs": chunk})
        except Exception as e:  # noqa: BLE001
            ng += len(chunk)
            print(f"  WARN: 書き込み失敗 ({type(e).__name__}) {len(chunk)} 件")
            continue
        got = {str(o.get("id")) for o in j.get("results", [])}
        ok |= got
        ng += len(chunk) - len(got & {str(u["id"]) for u in chunk})
        time.sleep(0.15)
    return ok, ng


# ---- 本体 ---------------------------------------------------------------------
def run(apply: bool = False, now: float = None, today: date = None,
        fetch: Callable[[], list] = None, read: Callable[[list], list] = None,
        write: Callable[[list], tuple] = None, pager: Pager = None,
        ledger_path: Path = None, end_pending_path: Path = None) -> dict:
    """1 回分。件数だけのサマリを返す (名前・ID・URL は返さない)。"""
    now = time.time() if now is None else now
    today = today or date.today()
    s = {"apply": apply, "stopped": None}
    if disabled():
        s["stopped"] = f"{ENV_SWITCH}=0"
        return s
    lp = Path(ledger_path or LEDGER_PATH)
    pager = pager or Pager()
    published = (fetch or fetch_published)()
    targets, controls = split_targets(published, today, end_confirm_pending_ids(end_pending_path))
    s.update(published=len(published), targets=len(targets),
             target_accounts=len({(l["properties"].get(PROP_AW_LOGIN) or "").strip()
                                  for l in targets}))
    with _file_lock(lp.with_suffix(".lock")):
        led = _read(lp)
    ended_ids = list(led["ended"].keys())
    ended_now = (read or read_listings)(ended_ids) if ended_ids else []
    reopened_by_export = [l["id"] for l in ended_now if l["properties"].get(PROP_STATUS) == "公開中"]
    still_ended = [l for l in ended_now if l["properties"].get(PROP_STATUS) == "公開終了"]
    s.update(ended_tracked=len(ended_ids), reopened_by_export=len(reopened_by_export))

    # 1) ネットが生きているか
    net_ok = False
    tries = [(page_url(c["properties"]), str(c["properties"].get(PROP_AW_ID) or "").strip())
             for c in controls[:3]]
    if not tries:
        for l in targets + still_ended:
            u = page_url(l["properties"])
            if u:
                tries = [(u.rsplit("/", 2)[0] + "/", "")]
                break
    results: dict = {}
    reopen_results: dict = {}
    try:
        for u, mid in tries:
            if u and pager.get(u, mid) == ALIVE:
                net_ok = True
                break
        s["net_ok"] = net_ok
        if net_ok:
            # 2) この仕組みで終了にした求人 (戻す候補) を先に、次に公開中の対象
            for l in still_ended:
                u = page_url(l["properties"])
                if u and pager.pages < MAX_PAGES:
                    reopen_results[l["id"]] = pager.get(u, str(l["properties"].get(PROP_AW_ID)).strip())
            for l in targets:
                if pager.pages >= MAX_PAGES:
                    break
                u = page_url(l["properties"])
                results[str(l["id"])] = (pager.get(u, str(l["properties"].get(PROP_AW_ID)).strip())
                                         if u else UNKNOWN)
    except Blocked as e:
        s["stopped"] = str(e)
    s["pages"] = pager.pages
    s["checked"] = len(results)
    s["gone"] = sum(1 for v in results.values() if v == GONE)
    s["alive"] = sum(1 for v in results.values() if v == ALIVE)
    s["unknown"] = sum(1 for v in results.values() if v == UNKNOWN)
    s["no_url"] = sum(1 for l in targets if not page_url(l["properties"]))
    if s["stopped"]:
        print(f"止める: {s['stopped']} (台帳・HubSpot は書かない)")
        return s
    if not net_ok:
        s["stopped"] = "net_check_failed"
        return s

    # 3) 決める
    with _file_lock(lp.with_suffix(".lock")):
        led = _read(lp)
        for hid in reopened_by_export:
            led["ended"].pop(str(hid), None)
        confirm, first, cleared = decide_ends(led, [l["id"] for l in targets], results, now)
        if apply:
            _write(lp, led, now)
    by_id = {str(l["id"]): l for l in targets}
    reopen = [hid for hid, r in reopen_results.items() if r == ALIVE]
    s.update(first_gone=first, second_gone=len(confirm), cleared=cleared,
             reopen_planned=len(reopen),
             reopen_alive_unknown=sum(1 for r in reopen_results.values() if r == UNKNOWN))
    if not apply:
        return s

    # 4) 書く
    iso = _now_iso()
    ended_map = {l["id"]: l for l in still_ended}
    ends = [{"id": hid, "properties": build_end_props(by_id[hid]["properties"], iso)}
            for hid in sorted(confirm)]
    reopens = [{"id": hid, "properties": build_reopen_props(ended_map[hid]["properties"], iso)}
               for hid in reopen]
    ok_e, ng_e = (write or write_updates)(ends) if ends else (set(), 0)
    ok_r, ng_r = (write or write_updates)(reopens) if reopens else (set(), 0)
    with _file_lock(lp.with_suffix(".lock")):
        led = _read(lp)
        for hid in ok_e:
            led["pending"].pop(hid, None)
            led["ended"][hid] = {"at": now}
        for hid in ok_r:
            led["ended"].pop(hid, None)
        _write(lp, led, now)
    s.update(ended_ok=len(ok_e), ended_ng=ng_e, reopened_ok=len(ok_r), reopened_ng=ng_r)
    return s


def summary_line(s: dict) -> str:
    if s.get("stopped") == f"{ENV_SWITCH}=0":
        return f"AW 未取得口座の求人確認: 止めています ({ENV_SWITCH}=0)"
    parts = [f"対象 {s.get('targets', 0)}件/{s.get('target_accounts', 0)}口座",
             f"見た {s.get('checked', 0)}", f"404 1回目 {s.get('first_gone', 0)}",
             f"2回目 {s.get('second_gone', 0)}", f"開けた {s.get('alive', 0)}",
             f"不明 {s.get('unknown', 0)}", f"戻す {s.get('reopen_planned', 0)}"]
    if s.get("apply"):
        parts.append(f"終了 OK={s.get('ended_ok', 0)} NG={s.get('ended_ng', 0)}"
                     f" / 戻した OK={s.get('reopened_ok', 0)} NG={s.get('reopened_ng', 0)}")
    if s.get("stopped"):
        parts.append(f"止めた理由 {s['stopped']}")
    return "AW 未取得口座の求人確認: " + " / ".join(parts)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="エクスポートで確かめていない AW 求人を公開ページで確かめる")
    ap.add_argument("--apply", action="store_true", help="台帳と HubSpot を書く (既定は dry-run)")
    args = ap.parse_args(argv)
    if not os.environ.get("HUBSPOT_ACCESS_TOKEN"):
        try:
            from dotenv import load_dotenv
            load_dotenv(REPO / ".env")
        except ImportError:
            pass
    if not os.environ.get("HUBSPOT_ACCESS_TOKEN") and not disabled():
        print("HUBSPOT_ACCESS_TOKEN が未設定です")
        return 2
    s = run(apply=args.apply)
    print(json.dumps(s, ensure_ascii=False))
    line = summary_line(s)
    print(line)
    if args.apply and (s.get("stopped") not in (None, f"{ENV_SWITCH}=0")
                       or s.get("ended_ng") or s.get("reopened_ng")):
        try:
            from scripts.job_application_sync.fetchers.aw_orchestrator import _slack_notify
            _slack_notify("⚠️ " + line)
        except Exception:  # noqa: BLE001
            pass
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main())
