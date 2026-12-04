# -*- coding: utf-8 -*-
"""求人の掲載終了日 (keisaishuuryounichi) を、実際に公開終了になった日にそろえる (2026-12-04)。

ユーザー決定 (2026-12-04): kyuujin_status が「公開終了」に変わった日を掲載終了日として扱う。
HR_HR の案件管理は keisaishuuryounichi を「掲載が終わった日」として読む
(src/handlers/job_copy_live/listings.rs の listing_ended_on)。

- 公開終了でない → 公開終了 に変える更新では、同じ更新でその日 (日本時間の日付) を書く。
- 公開終了 → 公開中・公開前 に戻す更新では、空にする (次に終了したらその日で書き直す)。
- それ以外 (状態が変わらない・新規作成) では書かない。
対象は HRハッカー・AirWork の同期。リクロジ・ほかの媒体は対象外。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

PROP_ENDED_ON = "keisaishuuryounichi"
ENDED = "公開終了"
JST = timezone(timedelta(hours=9))


def jst_today(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(JST).date().isoformat()


def end_date_props(new_status: Optional[str], old_status: Optional[str],
                   today: Optional[str] = None) -> dict:
    """状態の変化に合わせた {keisaishuuryounichi: 日付 or ""}。変化が無ければ {}。"""
    if not new_status:
        return {}
    if new_status == ENDED and old_status != ENDED:
        return {PROP_ENDED_ON: today or jst_today()}
    if new_status != ENDED and old_status == ENDED:
        return {PROP_ENDED_ON: ""}
    return {}
