# -*- coding: utf-8 -*-
"""公開終了の求人の掲載終了日 (keisaishuuryounichi) を、kyuujin_status の履歴で最後に
「公開終了」になった日 (日本時間) で埋める (2026-12-04 ユーザー決定。一回限りの是正)。

- 対象: kyuujin_status=公開終了 で id_hrhakkaa か id_airwork がある求人。
- 日付: 履歴の新しい方から「公開終了」が続く間をさかのぼり、その始まり (直前が公開終了でない
  変更) の時刻を日本時間の日付にする。
- 履歴の最初から公開終了 (公開終了への変更が履歴に無い。同期開始より前に終わった求人など) は書かない。
  今の値 (予定日など) もそのまま。件数だけ出す。
- 今の値 (予定日・空) と違えば書く。同じなら書かない (2 回目の dry-run で 0 件になる)。

CLI (既定は dry-run。件数と例 5 件だけ出す):
  python scripts/job_application_sync/backfill_listing_end_date.py
  python scripts/job_application_sync/backfill_listing_end_date.py --deal <取引ID> [--deal ...]   # その取引の求人だけ
  python scripts/job_application_sync/backfill_listing_end_date.py --apply
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.job_application_sync import listing_end_date as _end  # noqa: E402

BASE = "https://api.hubapi.com"
P_END = _end.PROP_ENDED_ON
P_STATUS = "kyuujin_status"
PROPS = ["hs_name", P_END, P_STATUS, "id_hrhakkaa", "id_airwork"]
HISTORY_BATCH = 50


def media_of(props: dict) -> str:
    if (props.get("id_hrhakkaa") or "").strip():
        return "HRハッカー"
    if (props.get("id_airwork") or "").strip():
        return "AirWork"
    return "その他"


def ended_on(history: list) -> str | None:
    """kyuujin_status の履歴 (新しい順・古い順どちらでも) → 最後に公開終了になった日 (JST)。

    今が公開終了でない・公開終了への変更が履歴に無い (最初から公開終了) なら None。
    """
    hs = sorted(history or [], key=lambda h: h.get("timestamp") or "")
    if not hs or hs[-1].get("value") != _end.ENDED:
        return None
    i = len(hs) - 1
    while i > 0 and hs[i - 1].get("value") == _end.ENDED:
        i -= 1
    if i == 0:
        return None                       # 最初から公開終了 = 変わった日が分からない
    ts = hs[i]["timestamp"].replace("Z", "+00:00")
    return _end.jst_today(datetime.fromisoformat(ts))


def current_day(v) -> str:
    return str(v or "").strip()[:10]


def plan(listings: list, today: str) -> tuple[list, Counter, list]:
    """listings: [{id, properties, history}]。返り値: (書く [{id, properties}], 件数, 例)。"""
    c: Counter = Counter()
    ups, examples = [], []
    for l in listings:
        p = l["properties"]
        med = media_of(p)
        new = ended_on(l.get("history"))
        cur = current_day(p.get(P_END))
        if new is None:
            c[(med, "履歴なし・今も空" if not cur else "履歴なし・今の値を残す")] += 1
            continue
        if cur == new:
            c[(med, "同じ (書かない)")] += 1
            continue
        kind = "新しく埋まる" if not cur else ("予定日を上書き" if cur > today else "過去の日を書き直す")
        c[(med, kind)] += 1
        ups.append({"id": str(l["id"]), "properties": {P_END: new}})
        if len(examples) < 5 or (kind != "新しく埋まる" and sum(1 for e in examples if e[2] != "") < 3):
            examples.append((med, p.get("hs_name") or "", cur, new))
    return ups, c, examples[:8]


# ---- HubSpot ------------------------------------------------------------------
def search_ended(ids: list | None = None) -> list:
    from scripts.job_application_sync import hs_paging
    if ids:
        out = []
        for i in range(0, len(ids), 100):
            j = hs_paging.post_retry(f"{BASE}/crm/v3/objects/0-420/batch/read",
                                     {"inputs": [{"id": x} for x in ids[i:i + 100]], "properties": PROPS})
            out += [o for o in j.get("results", [])
                    if (o.get("properties") or {}).get(P_STATUS) == _end.ENDED]
        return out
    out = []
    for idp in ("id_hrhakkaa", "id_airwork"):
        out += hs_paging.search_all_by_id("0-420", PROPS, [
            {"propertyName": P_STATUS, "operator": "EQ", "value": _end.ENDED},
            {"propertyName": idp, "operator": "HAS_PROPERTY"}])
    seen, uniq = set(), []
    for o in out:
        if o["id"] not in seen:
            seen.add(o["id"])
            uniq.append(o)
    return uniq


def attach_history(listings: list) -> list:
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
    return listings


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
    ap = argparse.ArgumentParser(description="公開終了の求人の掲載終了日を履歴で埋める")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--deal", action="append", default=[], help="この取引に付いた求人だけ")
    ap.add_argument("--examples", action="store_true", help="例を出す (求人名を含むので画面だけで使う)")
    a = ap.parse_args(argv)
    ids = listings_of_deals(a.deal) if a.deal else None
    ls = attach_history(search_ended(ids))
    today = _end.jst_today()
    ups, c, ex = plan(ls, today)
    print(f"=== backfill_listing_end_date ({'APPLY' if a.apply else 'dry-run'}) 公開終了 {len(ls)} 件 ===")
    for (med, kind), n in sorted(c.items()):
        print(f"  {med}\t{kind}\t{n}")
    print(f"  書く予定 {len(ups)} 件")
    if a.examples:
        for med, name, cur, new in ex:
            print(f"  例 [{med}] {name} : {cur or '(空)'} → {new}")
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
