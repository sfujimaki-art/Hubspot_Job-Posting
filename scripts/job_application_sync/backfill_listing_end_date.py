# -*- coding: utf-8 -*-
"""求人の掲載終了日・掲載開始日を、実際の日にそろえる (2026-12-04 ユーザー決定。一回限りの是正)。

掲載終了日 (keisaishuuryounichi) — 公開終了の HRハッカー・AirWork の求人:
- kyuujin_status の履歴の新しい方から「公開終了」が続く間をさかのぼり、その始まりの時刻を
  日本時間の日付にして書く。今の値 (予定日・空) と違えば書く。
- 履歴の最初から公開終了 (公開終了への変更が履歴に無い。同期開始より前に終わった求人など) は、
  日付が分からない。今の値が今日より先の日 (予定日) なら消して空にする。空・過去の日はそのまま。

掲載開始日 (koukai_kaishi_nichiji) — AirWork の求人 (状態は問わない):
- 課金 ZIP の「初回掲載日時」(本番の置き場と過去分の置き場で、いちばん早い日) があればそれ。
- 無ければ kyuujin_status の履歴で最初に「公開中」になった日 (日本時間)。
- どちらも無ければ書かない。今の値と同じなら書かない。
  HRハッカーの取り込みと同じく、その日の UTC 0 時のミリ秒で書く。

2 回目に流すと書き込み予定は 0 件になる。

CLI (既定は dry-run。件数を出す。--examples で求人名つきの例も出す):
  python scripts/job_application_sync/backfill_listing_end_date.py
  python scripts/job_application_sync/backfill_listing_end_date.py --deal <取引ID> [--deal ...]
  python scripts/job_application_sync/backfill_listing_end_date.py --apply
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.job_application_sync import listing_end_date as _end  # noqa: E402

BASE = "https://api.hubapi.com"
P_END = _end.PROP_ENDED_ON
P_START = "koukai_kaishi_nichiji"
P_STATUS = "kyuujin_status"
PROPS = ["hs_name", P_END, P_START, P_STATUS, "id_hrhakkaa", "id_airwork", "airwork_account_login_id"]
HISTORY_BATCH = 50
ZIP_DIRS = [Path.home() / "airwork-exports" / "billing",
            Path.home() / "airwork-exports" / "billing_backfill_2026-06"]


def media_of(props: dict) -> str:
    if (props.get("id_hrhakkaa") or "").strip():
        return "HRハッカー"
    if (props.get("id_airwork") or "").strip():
        return "AirWork"
    return "その他"


def _jst_day(ts: str) -> str:
    return _end.jst_today(datetime.fromisoformat(ts.replace("Z", "+00:00")))


def ended_on(history: list) -> str | None:
    """kyuujin_status の履歴 → 最後に公開終了になった日 (JST)。分からなければ None。"""
    hs = sorted(history or [], key=lambda h: h.get("timestamp") or "")
    if not hs or hs[-1].get("value") != _end.ENDED:
        return None
    i = len(hs) - 1
    while i > 0 and hs[i - 1].get("value") == _end.ENDED:
        i -= 1
    if i == 0:
        return None                       # 最初から公開終了 = 変わった日が分からない
    return _jst_day(hs[i]["timestamp"])


def first_open_on(history: list) -> str | None:
    """kyuujin_status の履歴で最初に公開中になった日 (JST)。"""
    for h in sorted(history or [], key=lambda h: h.get("timestamp") or ""):
        if h.get("value") == "公開中":
            return _jst_day(h["timestamp"])
    return None


def day_of(v) -> str:
    """HubSpot の日付・日時の値 → YYYY-MM-DD (ミリ秒も読む)。"""
    s = str(v or "").strip()
    if s.isdigit() and len(s) >= 12:
        return datetime.fromtimestamp(int(s) / 1000, timezone.utc).date().isoformat()
    return s[:10]


def start_value(day: str) -> str:
    d = date.fromisoformat(day)
    return str(int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000))


def plan_end(l: dict, today: str, c: Counter, examples: list) -> dict:
    p = l["properties"]
    med = media_of(p)
    new = ended_on(l.get("history"))
    cur = day_of(p.get(P_END))
    if new is None:
        if cur and cur > today:
            c[(med, "終了日", "履歴なし・予定日を消して空にする")] += 1
            examples.append((med, "終了日", p.get("hs_name") or "", cur, ""))
            return {P_END: ""}
        c[(med, "終了日", "履歴なし・今も空" if not cur else "履歴なし・過去の日を残す")] += 1
        return {}
    if cur == new:
        c[(med, "終了日", "同じ (書かない)")] += 1
        return {}
    kind = "新しく埋まる" if not cur else ("予定日を上書き" if cur > today else "過去の日を書き直す")
    c[(med, "終了日", kind)] += 1
    examples.append((med, "終了日", p.get("hs_name") or "", cur, new))
    return {P_END: new}


def plan_start(l: dict, firsts: dict, c: Counter, examples: list) -> dict:
    p = l["properties"]
    key = ((p.get("airwork_account_login_id") or "").strip(), (p.get("id_airwork") or "").strip())
    z = firsts.get(key)
    new, src = (z, "ZIP の初回掲載日時") if z else (first_open_on(l.get("history")), "履歴で最初に公開中")
    cur = day_of(p.get(P_START))
    if not new:
        c[("AirWork", "開始日", "取れない (書かない)")] += 1
        return {}
    if cur == new:
        c[("AirWork", "開始日", "同じ (書かない)")] += 1
        return {}
    c[("AirWork", "開始日", f"書く ({src})")] += 1
    examples.append(("AirWork", "開始日", p.get("hs_name") or "", cur, new))
    return {P_START: start_value(new)}


def plan(ended: list, aw: list, firsts: dict, today: str) -> tuple[list, Counter, list]:
    c: Counter = Counter()
    examples: list = []
    by_id: dict = {}
    for l in ended:
        u = plan_end(l, today, c, examples)
        if u:
            by_id.setdefault(str(l["id"]), {}).update(u)
    for l in aw:
        u = plan_start(l, firsts, c, examples)
        if u:
            by_id.setdefault(str(l["id"]), {}).update(u)
    return [{"id": k, "properties": v} for k, v in by_id.items()], c, examples


# ---- 読み込み -----------------------------------------------------------------
def zip_firsts(dirs=None) -> dict:
    from scripts.job_application_sync import airwork_billing_import as abi
    out: dict = {}
    for d in dirs or ZIP_DIRS:
        if not Path(d).exists():
            continue
        for k, v in abi.first_posted(d).items():
            if k not in out or v < out[k]:
                out[k] = v
    return out


def read_ids(ids: list) -> list:
    from scripts.job_application_sync import hs_paging
    out = []
    for i in range(0, len(ids), 100):
        j = hs_paging.post_retry(f"{BASE}/crm/v3/objects/0-420/batch/read",
                                 {"inputs": [{"id": x} for x in ids[i:i + 100]], "properties": PROPS})
        out += j.get("results", [])
    return out


def search(filters: list) -> list:
    from scripts.job_application_sync import hs_paging
    return hs_paging.search_all_by_id("0-420", PROPS, filters)


def load(ids: list | None) -> tuple[list, list]:
    """-> (公開終了の HRH・AW の求人, AW の求人 (状態は問わない))。history 付き。"""
    if ids:
        ls = read_ids(ids)
    else:
        ls = search([{"propertyName": P_STATUS, "operator": "EQ", "value": _end.ENDED},
                     {"propertyName": "id_hrhakkaa", "operator": "HAS_PROPERTY"}])
        ls += search([{"propertyName": "id_airwork", "operator": "HAS_PROPERTY"}])
    uniq = {str(o["id"]): o for o in ls}
    attach_history(list(uniq.values()))
    vals = list(uniq.values())
    ended = [o for o in vals if (o.get("properties") or {}).get(P_STATUS) == _end.ENDED
             and media_of(o["properties"]) in ("HRハッカー", "AirWork")]
    aw = [o for o in vals if (o.get("properties") or {}).get("id_airwork")
          and media_of(o["properties"]) == "AirWork"]
    return ended, aw


def attach_history(listings: list) -> None:
    from scripts.job_application_sync import hs_paging
    by_id = {str(l["id"]): l for l in listings}
    ids = list(by_id)
    for i in range(0, len(ids), HISTORY_BATCH):
        j = hs_paging.post_retry(f"{BASE}/crm/v3/objects/0-420/batch/read",
                                 {"inputs": [{"id": x} for x in ids[i:i + HISTORY_BATCH]],
                                  "properties": [P_STATUS], "propertiesWithHistory": [P_STATUS]})
        for o in j.get("results", []):
            if str(o["id"]) in by_id:
                by_id[str(o["id"])]["history"] = (o.get("propertiesWithHistory") or {}).get(P_STATUS) or []
        time.sleep(0.12)


def listings_of_deals(deal_ids: list) -> list:
    from scripts.job_application_sync import hs_paging
    j = hs_paging.post_retry(f"{BASE}/crm/v4/associations/deals/0-420/batch/read",
                             {"inputs": [{"id": str(d)} for d in deal_ids]})
    return sorted({str(t["toObjectId"]) for r in j.get("results", []) for t in r.get("to", [])})


def write(ups: list) -> tuple[int, int]:
    from scripts.job_application_sync import hs_paging
    ok = ng = 0
    for i in range(0, len(ups), 100):
        chunk = ups[i:i + 100]
        try:
            j = hs_paging.post_retry(f"{BASE}/crm/v3/objects/0-420/batch/update", {"inputs": chunk})
            got = len(j.get("results", []))
            ok += got
            ng += len(chunk) - got
        except Exception as e:  # noqa: BLE001
            ng += len(chunk)
            print(f"  WARN: 書き込み失敗 ({type(e).__name__}) {len(chunk)} 件")
        time.sleep(0.15)
    return ok, ng


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="求人の掲載終了日・開始日を実際の日にそろえる")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--deal", action="append", default=[], help="この取引に付いた求人だけ")
    ap.add_argument("--examples", action="store_true", help="例を出す (求人名を含むので画面だけで使う)")
    a = ap.parse_args(argv)
    ids = listings_of_deals(a.deal) if a.deal else None
    ended, aw = load(ids)
    ups, c, ex = plan(ended, aw, zip_firsts(), _end.jst_today())
    print(f"=== backfill_listing_end_date ({'APPLY' if a.apply else 'dry-run'}) "
          f"公開終了 {len(ended)} 件 / AirWork {len(aw)} 件 ===")
    for (med, what, kind), n in sorted(c.items()):
        print(f"  {med}\t{what}\t{kind}\t{n}")
    print(f"  書く予定 {len(ups)} 件 (求人の数)")
    if a.examples:
        seen = Counter()
        for med, what, name, cur, new in ex:
            k = (med, what, bool(cur), bool(new))
            if seen[k] < 2:
                seen[k] += 1
                print(f"  例 [{med} {what}] {name} : {cur or '(空)'} → {new or '(空)'}")
    if a.apply and ups:
        ok, ng = write(ups)
        print(f"  書き込み OK={ok} NG={ng}")
        return 1 if ng else 0
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    from dotenv import load_dotenv
    load_dotenv(REPO / ".env")
    sys.exit(main())
