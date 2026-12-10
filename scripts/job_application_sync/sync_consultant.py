# -*- coding: utf-8 -*-
"""求人・応募の「担当コンサルタント」「応募獲得者」を取引の「コンサル担当」に合わせる (2026-12-10)。

## ユーザー指示 (2026-12-10)

- 求人と応募に 2 つの項目を持つ。どちらも元は「今の契約」の取引の「コンサル担当」(consultant)。
  - 担当コンサルタント: ずっと取引のコンサル担当と連動する
      求人 tantou_consultant (ユーザー) / 応募 dandangkonsarutanto (文字・姓名、既存)
  - 応募獲得者 oubo_kakutokusha (ユーザー): レコードを作った時点のコンサル担当 (スナップショット)
- 変更は HubSpot の通知 (取引の consultant の変更) を HR_HR が受けて即時に写す。
  HR_HR が「今の契約」の規則を持たなくてよいよう、求人に今の契約の取引 ID
  (genkeiyaku_deal_id) を書いておく。このスクリプトはその ID と 2 項目を毎晩合わせ直す
  (通知の取りこぼし・契約の切り替わりを拾う)。

## 規則

- 取引群・今の契約は応募の作成時と同じ (backfill_appointment_anmokuchi.groups_from_listings
  → deal_master.latest_live)。決まらない (別会社にまたがる等) ものは触らず、求人の
  genkeiyaku_deal_id は空にする (HR_HR が別会社の担当を写さないため)。
- 担当コンサルタント: 取引が決まりコンサル担当が空なら空にする。ユーザー項目は無効な
  ユーザー (退職など) を入れられないので触らない。応募の姓名は無効なユーザーでも入れる。
- 応募獲得者: 空のときだけ入れる (一度入ったら変えない)。値は今のコンサル担当
  (2026-12-10 ユーザー「過去と今どちらに寄せるかは今で良い。退職者などがそのまま入ってしまっているので」)。
  新しく作る応募は作成時に applicant_import が入れ、求人は作成後の最初の合わせ込みで入る。
  snapshot_owner (変更履歴から作成時点を復元) は残すが使わない。
- 既定はドライラン。--actual で書く。ログに氏名・ID を出さない。
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Optional

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

try:
    from scripts.job_application_sync.hs_paging import search_all_by_id, post_retry  # noqa: E402
    from scripts.job_application_sync import deal_master as DM  # noqa: E402
    from scripts.job_application_sync import backfill_appointment_anmokuchi as BA  # noqa: E402
    from scripts.job_application_sync import sync_appointment_owner as SO  # noqa: E402
except ImportError:  # script直実行
    from hs_paging import search_all_by_id, post_retry  # type: ignore
    import deal_master as DM  # type: ignore
    import backfill_appointment_anmokuchi as BA  # type: ignore
    import sync_appointment_owner as SO  # type: ignore

BASE = "https://api.hubapi.com"
LISTING, APPOINTMENT, DEAL = "0-420", "0-421", "0-3"
P_LIVE_LISTING = "tantou_consultant"
P_LIVE_APPT = "dandangkonsarutanto"
P_SNAP = "oubo_kakutokusha"
P_DEAL_ID = "genkeiyaku_deal_id"
LISTING_PROPS = ["hs_createdate", P_LIVE_LISTING, P_SNAP, P_DEAL_ID]
APPT_PROPS = ["hs_createdate", P_LIVE_APPT, P_SNAP]


# ---------------------------------------------------------------- 純関数
def _ts(v) -> Optional[datetime]:
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def value_at(history: list, when) -> Optional[str]:
    """変更履歴 [{value, timestamp}] の、when 時点の値。その時点で未設定なら None。"""
    t = _ts(when)
    if t is None:
        return None
    best, best_t = None, None
    for h in history or []:
        ht = _ts(h.get("timestamp"))
        if ht is None or ht > t:
            continue
        if best_t is None or ht > best_t:
            best, best_t = h.get("value"), ht
    return (str(best).strip() or None) if best is not None else None


def current_deal(group: list, deals: dict) -> Optional[str]:
    return DM.latest_live(group, deals) if group else None


def snapshot_owner(group: list, deals: dict, hist: dict, when) -> Optional[str]:
    """作成日時 when の時点のコンサル担当。その時点で作られていた取引の中の今の契約から。"""
    t = _ts(when)
    if t is None or not group:
        return None
    then = [d for d in group if d in deals and (_ts(deals[d].get("createdate")) or t) <= t]
    did = DM.latest_live(then, deals) if then else None
    return value_at(hist.get(did, []), when) if did else None


def plan_listing(lp: dict, group: Optional[list], deals: dict, hist: dict,
                 active: set) -> tuple:
    """求人に書く項目と理由。group=None は取引群が決まらない。"""
    out: dict = {}
    cur = current_deal(group or [], deals)
    want_id = cur or ""
    if str(lp.get(P_DEAL_ID) or "") != want_id:
        out[P_DEAL_ID] = want_id
    if not cur:
        return out, "no_deal"
    why = "ok"
    cid = str(deals[cur].get("consultant") or "").strip()
    if cid and cid not in active:
        why = "inactive"
    elif str(lp.get(P_LIVE_LISTING) or "") != cid:
        out[P_LIVE_LISTING] = cid
    if not str(lp.get(P_SNAP) or "").strip() and cid and cid in active:
        out[P_SNAP] = cid
    return out, why


def plan_appt(ap: dict, group: Optional[list], deals: dict, hist: dict,
              active: set, names: dict) -> tuple:
    out: dict = {}
    cur = current_deal(group or [], deals)
    if not cur:
        return out, "no_deal"
    why = "ok"
    cid = str(deals[cur].get("consultant") or "").strip()
    name = names.get(cid) if cid else ""
    if cid and not name:
        why = "no_name"
    elif str(ap.get(P_LIVE_APPT) or "").strip() != (name or ""):
        out[P_LIVE_APPT] = name or ""
    if not str(ap.get(P_SNAP) or "").strip() and cid and cid in active:
        out[P_SNAP] = cid
    return out, why


# ---------------------------------------------------------------- HubSpot
def owner_names() -> tuple:
    """(有効なユーザー ID の集合, {ID: 姓名} 無効なユーザーも含む)。"""
    active = set(SO.active_owners())
    names: dict = {}
    for archived in ("false", "true"):
        after = ""
        while True:
            j = SO._get_retry(f"{BASE}/crm/v3/owners?limit=500&archived={archived}"
                              + (f"&after={after}" if after else ""))
            for o in j.get("results") or []:
                n = SO.AI.owner_display_name(o)   # 応募作成時・sync_appointment_owner と同じ姓名
                if n:
                    names.setdefault(str(o["id"]), n)
            after = ((j.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                break
    return active, names


def consultant_history(deal_ids: list) -> dict:
    out: dict = {}
    for i in range(0, len(deal_ids), 50):
        r = post_retry(f"{BASE}/crm/v3/objects/{DEAL}/batch/read",
                       {"inputs": [{"id": x} for x in deal_ids[i:i + 50]],
                        "properties": ["consultant"], "propertiesWithHistory": ["consultant"]})
        for x in r.get("results", []):
            out[str(x["id"])] = (x.get("propertiesWithHistory") or {}).get("consultant") or []
        time.sleep(0.2)
    return out


def batch_update(obj: str, changes: dict) -> tuple:
    ok = ng = 0
    items = list(changes.items())
    for i in range(0, len(items), 100):
        chunk = items[i:i + 100]
        try:
            post_retry(f"{BASE}/crm/v3/objects/{obj}/batch/update",
                       {"inputs": [{"id": k, "properties": v} for k, v in chunk]})
            ok += len(chunk)
        except Exception as e:  # noqa: BLE001
            ng += len(chunk)
            print(f"[sync_consultant] 書き込み失敗 {obj} {len(chunk)} 件: {SO._why(e)}")
        time.sleep(0.2)
    return ok, ng


def run(actual: bool = False, only: str = "both") -> dict:
    active, names = owner_names()
    stat: dict = {"mode": "actual" if actual else "dry_run"}
    if only in ("both", "listings"):
        ls = {str(r["id"]): r.get("properties") or {}
              for r in search_all_by_id(LISTING, LISTING_PROPS, [])}
        groups, deals, gst = BA.groups_from_listings(list(ls), {l: [l] for l in ls})
        hist: dict = {}
        ch, why, fields = {}, Counter(), Counter()
        for lid, lp in ls.items():
            g = groups.get(lid)
            props, w = plan_listing(lp, g if g else None, deals, hist, active)
            why[w] += 1
            if props:
                ch[lid] = props
                fields.update(props.keys())
        stat["listings"] = {"total": len(ls), "to_write": len(ch), "fields": dict(fields),
                            "reasons": dict(why), "groups": dict(gst)}
        if actual:
            stat["listings"]["written"], stat["listings"]["failed"] = batch_update(LISTING, ch)
    if only in ("both", "appointments"):
        aps = {str(r["id"]): r.get("properties") or {}
               for r in search_all_by_id(APPOINTMENT, APPT_PROPS, [])}
        groups, deals, gst = BA.deal_groups(list(aps))
        hist: dict = {}
        ch, why, fields = {}, Counter(), Counter()
        for aid, ap in aps.items():
            g = groups.get(aid)
            props, w = plan_appt(ap, g if g else None, deals, hist, active, names)
            why[w] += 1
            if props:
                ch[aid] = props
                fields.update(props.keys())
        stat["appointments"] = {"total": len(aps), "to_write": len(ch), "fields": dict(fields),
                                "reasons": dict(why), "groups": dict(gst)}
        if actual:
            stat["appointments"]["written"], stat["appointments"]["failed"] = \
                batch_update(APPOINTMENT, ch)
    return stat


def main() -> int:
    ap = argparse.ArgumentParser(description="求人・応募の担当コンサルタント / 応募獲得者を取引に合わせる")
    ap.add_argument("--actual", action="store_true", help="HubSpot に書く (既定はドライラン)")
    ap.add_argument("--only", choices=("both", "listings", "appointments"), default="both")
    a = ap.parse_args()
    st = run(actual=a.actual, only=a.only)
    print(st)
    failed = sum((st.get(k) or {}).get("failed", 0) for k in ("listings", "appointments"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
