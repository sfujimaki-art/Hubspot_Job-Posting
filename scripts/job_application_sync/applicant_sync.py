"""応募連携 本線 runner: queue検知→集約→(セッション再利用)fetch→applicant_import→APPOINTMENT.

WBS 1.11.9 スコープ③。設計正本: docs/wbs_outputs/1.11.9_媒体CSV同期実装/
応募連携_トリガーとBAN対策_設計_2026-07-07.md

放置ゼロ原則:
  - 成功が検証できた応募だけ台帳を DONE にする
  - 失敗は最大3回リトライ(バックオフ)→駄目なら Slack 報告して手放す(黙って捨てない)
  - 未突合(アカウント特定不可)も Slack 報告

BAN対策:
  - アカウント集約(1社1ログイン/バッチ)
  - AWセッション再利用(storage_state)
  - 単一インスタンスロック(多重起動防止)

env:
  JAS_APPLICANT_QUEUE_SHEET_ID   : 集約シート(queue)
  JAS_SESSION_DIR                : storage_state 保存先 (既定 data/job_application_sync/aw_sessions)
  JAS_LEDGER_PATH                : 処理台帳 (既定 data/job_application_sync/applicant_ledger.json)
  SLACK_APPLICANT_ALERT_WEBHOOK  : 失敗通知先
  HUBSPOT_ACCESS_TOKEN           : HubSpot 書込
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
_ENV = _REPO / ".env"
if _ENV.exists():
    load_dotenv(_ENV)

from scripts.job_application_sync import applicant_queue as aq  # noqa: E402
from scripts.job_application_sync import applicant_import as ai  # noqa: E402
from scripts.job_application_sync.fetchers import account_loader as al  # noqa: E402
from scripts.job_application_sync.fetchers import aw_applicant_fetcher as af  # noqa: E402
from scripts.job_application_sync import private_log as plog  # noqa: E402
from scripts.job_application_sync import hr_applicant_fields as hrf  # noqa: E402
from scripts.job_application_sync import aw_prefetch  # noqa: E402
from scripts.job_application_sync.fetchers import aw_pace  # noqa: E402
from scripts.job_application_sync import alert_text  # noqa: E402
from scripts.job_application_sync import report_sheet  # noqa: E402
from scripts.job_application_sync.fetchers import aw_urgent_queue  # noqa: E402
from scripts.job_application_sync.http_session import http as _http  # noqa: E402


def _norm_mail(s: str) -> str:
    return str(s or "").strip().lower()


def _first_report_today(ledger, kind: str, key: str) -> bool:
    """同じ失敗の Slack 報告を 1 日 1 回にする。今日まだ送っていなければ True。

    ★2026-10-16: 上限 (3回) を超えた社は、5分ごとの回のたびに同じ失敗を送っていた
      (Slack に「9回試行済」「11回試行済」が並ぶ)。再試行はこれまでどおり続ける。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    if ledger.meta(kind, key).get("day") == today:
        return False
    ledger.set_meta(kind, key, day=today)
    return True

def _report_sheet1_health(ledger, cutoff_iso: str, dry_run: bool) -> None:
    """シート1の読み取りの異常 (見出しが無い・応募が0件・媒体を判別できない) を
    ログに出し、Slack に 1 日 1 回知らせる (2026-10-19)。

    ★10/17 19:10〜10/19 8:45、見出しの行が通知メールで上書きされ、エラーにならずに
      「0件」で終わり続けた。約37時間だれも気づけなかった。
    """
    d = aq.LAST_S1_DIAG
    if not d:
        return
    print(f"[applicant_sync] シート1: 列={d.get('column_source')} "
          f"見出しで引けない列={d.get('missing_by_name') or 'なし'} "
          f"1行目がメール={d.get('header_is_mail')} 期間内の応募行={d.get('recent_app_rows')} "
          f"(AW={d.get('recent_aw')} HR={d.get('recent_hr')})", flush=True)
    for kind, msg in alert_text.sheet1_health_messages(d, cutoff_iso):
        print(f"  ⚠️ シート1の異常: {kind}", flush=True)
        if _first_report_today(ledger, "s1_health", kind):
            slack_notify(dry_run=dry_run, message=msg)
            if not dry_run:
                # 列を決められずに例外で終わる回は最後の保存まで行かないので、ここで残す
                ledger.save()

from scripts.job_application_sync import reclogi_applicants as reclogi  # noqa: E402

MAX_ATTEMPTS = 3
# ★2026-10-26 ユーザー指示「求人なしで入るのがだめ (基本的には)」:
#   応募の求人が HubSpot に無いときは、至急の取得 (aw_urgent_queue) が求人を作るまで
#   その応募を作らずに待つ (台帳は WAIT_JOB、試行回数は数えない)。至急の取得は 5 分ごとで、
#   実測は応募から約 9 分で求人ができた (2026-10-26 14:20 → 14:28)。
#   取りに行っても求人が無い (終わった求人など)・この時間を超えたら、従来どおり求人なしで作る。
HOLD_MAX_MIN = float(os.environ.get("JAS_AW_HOLD_MAX_MIN", "60"))
LOCK_STALE_SEC = 15 * 60
# 1run あたりに処理する AW アカウント数の上限。
# ★2026-10-13: 目標は「1社1分以内・10並列・50社5分」(ユーザー指定)。
#   以前は BAN 対策で 12社を1社ずつ順に処理し、1社に数分〜30分かかっていた。
MAX_AW_ACCOUNTS_PER_RUN = int(os.environ.get("JAS_MAX_AW_PER_RUN", "50"))
# 同時に処理する AW アカウント数 (HubSpot 取り込みを社ごとに並列)
AW_PARALLEL = max(1, int(os.environ.get("JAS_AW_PARALLEL", "10")))
# AirWork へ同時にアクセスする (ブラウザを開く) 社の数。既定 1 = 1社ずつ。
# ★2026-10-13: 10社同時にブラウザでアクセスした回で、AirWork の CloudFront が
#   「403 Request blocked」を返し、この PC からのアクセスが約45分ブロックされた
#   (18:41〜19:27 に解除を確認)。1社ずつの回では一度も起きていない。
#   ログイン・CSV取得・求人取得 (自己修復) は 1 社ずつ、HubSpot 側だけ並列にする。
# ★2026-10-16 既定を 5 に (ユーザー指示「同時に1社は拡大してよい。30〜50秒ランダムにずらす」)。
#   社の始まりは aw_pace.wait_company_turn で PC 全体 30〜50 秒ずつずれるので、
#   10社同時に始めた 10/13 18:41 の回 (403) のような一斉アクセスにはならない。
AW_BROWSER_PARALLEL = max(1, int(os.environ.get("JAS_AW_BROWSER_PARALLEL", "5")))
_AW_BROWSER = threading.Semaphore(AW_BROWSER_PARALLEL)
# 応募日時の記録ファイルへの追記は 1 スレッドずつ (読み→追記の間に割り込ませない)
_APPLY_LOG_LOCK = threading.Lock()
# 5分ごとの sync 末尾で拾い直す件数の上限。対象は「対象外」の応募のみで
# 実測180件のため 500 で十分足りる。増えたら envで調整する。
RELINK_LIMIT_PER_SYNC = int(os.environ.get("JAS_RELINK_PER_SYNC", "500"))
_DATA = _REPO / "data" / "job_application_sync"
SESSION_DIR = Path(os.environ.get("JAS_SESSION_DIR", _DATA / "aw_sessions"))
LEDGER_PATH = Path(os.environ.get("JAS_LEDGER_PATH", _DATA / "applicant_ledger.json"))
# 回収run (開始日を指定した手動起動) が残した台帳。あれば読み込み時に混ぜる (Ledger.merge_from)
LEDGER_MERGE_FROM = os.environ.get("JAS_LEDGER_MERGE_FROM", "")
LOCK_PATH = _DATA / "applicant_sync.lock"


# ============================================================================
# 単一インスタンスロック (ステイル回収付き)
# ============================================================================
class Lock:
    def __init__(self, path: Path = LOCK_PATH) -> None:
        self.path = path

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                age = time.time() - self.path.stat().st_mtime
                if age < LOCK_STALE_SEC:
                    return False       # 実行中 (ステイルでない)
            except OSError:
                pass
            # ステイル → 奪う
        self.path.write_text(str(int(time.time())), encoding="utf-8")
        return True

    def release(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


# ============================================================================
# 処理台帳 (放置ゼロ: DONE は成功時のみ / FAILED は試行回数を記録)
# ============================================================================
class Ledger:
    # 応募以外の記録 (会社ごとの認証の状態など) は、この接頭辞の鍵で同じ台帳に置く。
    # 応募の鍵 (JOB-xxx / 内容ハッシュ) とは重ならない。status は "META"。
    META_PREFIX = "__"

    def __init__(self, path: Path = LEDGER_PATH, merge_from: str = "") -> None:
        self.path = path
        self.data: dict = {}
        self.merged = 0
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.data = {}
        if merge_from:
            self.merged = self.merge_from(Path(merge_from))

    def merge_from(self, path: Path) -> int:
        """別の run が保存した台帳を混ぜる。同じ鍵は updated が新しい方を採る。

        ★なぜ要るか (2026-10-08 実測): 回収run (開始日指定) と定期run は別の
          concurrency group で同時に走り、どちらも actions/cache の「最新」を
          復元して自分の run_id で保存していた。2026-10-07 には回収run
          (10:02〜10:25) が保存した台帳を 10:26 の定期runが復元し、その間に
          定期run 4本 (10:06〜10:21) が積んだ記録が消えた
          (台帳の総記録数 7,698 → 7,772 = 回収run開始時の 7,697 + 回収分75)。
          回収runは別の鍵で保存し、定期runがそれをここで混ぜる。
        Returns: 採用した件数。
        """
        if not path.exists():
            return 0
        try:
            other = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return 0
        n = 0
        for k, e in (other or {}).items():
            if not isinstance(e, dict):
                continue
            mine = self.data.get(k)
            if mine is None or str(e.get("updated", "")) > str(mine.get("updated", "")):
                self.data[k] = e
                n += 1
        return n

    def meta(self, kind: str, name: str) -> dict:
        return self.data.get(f"{self.META_PREFIX}{kind}__:{name}") or {}

    def set_meta(self, kind: str, name: str, **fields) -> None:
        e = self.data.setdefault(f"{self.META_PREFIX}{kind}__:{name}", {})
        e.update(fields)
        e["status"] = "META"
        e["updated"] = datetime.now().isoformat()

    def meta_names(self, kind: str) -> set:
        pre = f"{self.META_PREFIX}{kind}__:"
        return {k[len(pre):] for k in self.data if k.startswith(pre)}

    def n_records(self) -> int:
        """応募の記録数 (META を除く)。ログの「台帳の総記録数」を以前と比べられるようにする。"""
        return sum(1 for k in self.data if not k.startswith(self.META_PREFIX))

    def status(self, row_id: str) -> str:
        return (self.data.get(row_id) or {}).get("status", "NEW")

    def attempts(self, row_id: str) -> int:
        return (self.data.get(row_id) or {}).get("attempts", 0)

    def mark(self, row_id: str, status: str, error: str = "") -> None:
        e = self.data.setdefault(row_id, {"attempts": 0})
        e["status"] = status
        e["updated"] = datetime.now().isoformat()
        if error:
            e["last_error"] = error[:300]

    def mark_wait(self, row_id: str, company: str, reason: str) -> None:
        """求人ができるのを待つ (WAIT_JOB)。試行回数は数えない。待ち始めは最初の 1 回だけ記録する。"""
        e = self.data.setdefault(row_id, {"attempts": 0})
        if e.get("status") != "WAIT_JOB" or not e.get("wait_since"):
            e["wait_since"] = datetime.now().isoformat()
        e["status"] = "WAIT_JOB"
        e["wait_company"] = company
        e["last_error"] = reason[:300]
        e["updated"] = datetime.now().isoformat()

    def bump(self, row_id: str, error: str) -> int:
        e = self.data.setdefault(row_id, {"attempts": 0})
        e["attempts"] = e.get("attempts", 0) + 1
        e["status"] = "FAILED"
        e["last_error"] = error[:300]
        e["updated"] = datetime.now().isoformat()
        return e["attempts"]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")


# ============================================================================
# Slack 通知 (放置ゼロ: 失敗を必ず報告)
# ============================================================================
def slack_notify(message: str, dry_run: bool = False, rows: Optional[list] = None) -> bool:
    # dry-run 時は実送信せず表示のみ (テストのSlackノイズ防止)
    # ★本文は会社名を含むので公開ログには出さない (2026-10-09)。非公開ログへ。
    # rows: 通知の対象一覧 (report_sheet.row)。集約シートのタブに書き、URL を本文の末尾に付ける
    #   (2026-10-23 ユーザー指示「対象案件 (特にエラー) をレポートで Slack に」)。
    if rows and not dry_run:
        message += report_sheet.link_line(
            report_sheet.publish(report_sheet.TAB_APPLICANTS, rows), rows)
    if dry_run:
        plog.public(f"[slack(dry-run,未送信)] {len(message)}字 (本文は非公開ログ)")
        plog.detail("slack_unsent", reason="dry-run", message=message)
        return False
    url = os.environ.get("SLACK_APPLICANT_ALERT_WEBHOOK", "")
    if not url:
        plog.public(f"[slack未設定] {len(message)}字 (本文は非公開ログ)")
        plog.detail("slack_unsent", reason="webhook未設定", message=message)
        return False
    # ★出どころを先頭に付ける (2026-10-16)。専用PCと Actions が同じ Webhook に同じ形式で
    #   送るので、Slack 上でどちらからの通知か見分けられなかった。
    tag = alert_text.source_tag()
    if tag not in message[:30]:
        message = (message.replace("⚠️ ", f"⚠️ {tag} ", 1) if message.startswith("⚠️ ")
                   else f"{tag} {message}")
    try:
        r = requests.post(url, json={"text": message}, timeout=15)
        if r.status_code != 200:
            # ★以前は 200 以外を黙って False にしていた。届いていないことが誰にも見えない
            plog.public(f"[slack送信失敗] HTTP {r.status_code} (本文は非公開ログ)")
            plog.detail("slack_unsent", reason=f"HTTP {r.status_code}", message=message)
        return r.status_code == 200
    except requests.RequestException as e:
        # 例外文は Webhook の URL を含みうるので型名だけ
        plog.public(f"[slack送信失敗] {type(e).__name__} (本文は非公開ログ)")
        plog.detail("slack_unsent", reason=type(e).__name__, message=message)
        return False


# ============================================================================
# AW 1アカウント処理 (セッション再利用fetch → applicant_import)
# ============================================================================
def _sanitize(s: str) -> str:
    import re
    return re.sub(r"[^0-9A-Za-z_.-]", "_", s)[:60]


def _session_path(login_id: str) -> Path:
    return SESSION_DIR / f"{_sanitize(login_id)}.json"


async def _fetch_aw_csv(login_id: str, password: str, out_dir: Path) -> Path:
    return await af.fetch_aw_applicants(
        login_id, password, out_dir, headless=True,
        storage_state_path=_session_path(login_id))


def _missing_aw_listings(job_ids: list[str], token: str) -> list[str]:
    """id_airwork の LISTING が存在しない求人IDを返す (100件チャンク search)."""
    H = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    exist: set = set()
    ids = [j for j in job_ids if j]
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        body = {"filterGroups": [{"filters": [
            {"propertyName": "id_airwork", "operator": "IN", "values": chunk}]}],
            "properties": ["id_airwork"], "limit": 200}
        r = _http.post(
            "https://api.hubapi.com/crm/v3/objects/0-420/search",
            headers=H, json=body, timeout=30)
        # ★失敗の応答 (429 等) を「結果0件」と読むと、全部を欠落と見て
        #   不要な求人取得 (約40秒〜) が走る。失敗は例外にする (呼び出し側が握る)。
        r.raise_for_status()
        for o in r.json().get("results", []):
            v = (o.get("properties") or {}).get("id_airwork")
            if v:
                exist.add(v)
    return [j for j in ids if j not in exist]


def _ensure_aw_jobs(bid: str, b_pw: str, missing: list[str], out_dir: Path,
                    absent_out: Optional[list] = None,
                    listing_ids_out: Optional[dict] = None,
                    company: str = "") -> int:
    """自己修復: 応募の求人LISTINGが欠落 → その社の求人をfetch(session再利用)して upsert.

    生成待ちあり(timeout_min分)。欠落時のみ発火。

    Returns: **実際に取得できた求人数**。

    ★以前は `len(missing)`(要求した数)を返していたため、ログには常に
      「求人fetch=24」と出るのに実際は7種しか取れていない、という状態を
      誰も検知できなかった。2026-08-06 に例示梱包倉庫 真岡営業所で
      応募97件が宙に浮いたが、その原因は「欲しかった求人IDのうち17種が
      AirWorkのエクスポートに含まれていなかった」ことで、**その事実が
      ログにもSlackにも一切残らなかった**のが実質的な問題だった。
      取れなかったIDを必ず報告する。

    absent_out: 渡されたら、取れなかった求人IDをここへ足す (呼び出し側が台帳に覚える)。
    listing_ids_out: 渡されたら、求人ID → LISTING id (既存+今回作成) を入れる。

    ★2026-10-13: 取れたかどうかを、取り込みの結果 (作った LISTING の id) で判定する。
      以前は作成の直後に Search で数え直していたが、Search への反映には数秒かかる。
      その間に数えると、作れた求人まで「取れなかった」と判定され、台帳に
      「一覧に無い求人」として永続化される (以後は取り直さない)。続く固定の
      15秒待ちもこの反映待ちのためだったので、不要になった。
    """
    from scripts.job_application_sync.fetchers import aw_csv_fetcher as awf
    from scripts.job_application_sync.fetchers.aw_orchestrator import (
        _extract_xlsx_from_zip,
    )
    from scripts.job_application_sync import airwork_import as air
    zip_path = asyncio.run(awf.fetch_aw_xlsx(
        bid, b_pw, out_dir, headless=True, mode="full",
        # 5分バッチに20分待ちを持ち込まない(既定8分。envで調整可)。
        timeout_min=int(os.environ.get("JAS_SELFHEAL_TIMEOUT_MIN", "8")),
        storage_state_path=_session_path(bid),
        max_age_min=awf.URGENT_EXPORT_MAX_AGE_MIN))
    # run_xlsx は .xlsx 限定のため ZIP から展開する (旧実装はZIP直渡しの潜在バグ)。
    xlsx_path = _extract_xlsx_from_zip(Path(zip_path))
    # login_id=bid で LISTING を作成 (応募linkと同じキーに揃える)。
    # client_code はXLSX側と異なるため strict_client_code=False。
    summ = air.run_xlsx(xlsx_path, login_id=bid, dry_run=False,
                        strict_client_code=False) or {}
    lids = summ.get("listing_ids")
    if lids is not None:
        # 要求したIDのうち、取り込み後も LISTING の id が無いもの = 取れなかったもの
        still = [j for j in missing if j not in lids]
        if listing_ids_out is not None:
            listing_ids_out.update(lids)
    else:  # 取り込みの結果に id が無いとき (旧版) は従来どおり Search で数える
        still = _missing_aw_listings(missing, os.environ.get("HUBSPOT_ACCESS_TOKEN", ""))
    got = [x for x in missing if x not in still]
    # 作成に失敗した求人があった回は「一覧に無い」と覚えない (次の回で取り直す)。
    # 覚えると以後は取りに行かず、その求人への応募が紐付かないままになる。
    if absent_out is not None and not summ.get("creates_ng"):
        absent_out.extend(still)
    if still:
        msg = (f"⚠️ AirWorkの求人を取得できませんでした (login={mask_secret(bid)})\n"
               f"・要求 {len(missing)}件 / 取得 {len(got)}件 / "
               f"**取れなかった {len(still)}件**\n"
               f"・求人ID: {', '.join(still[:12])}"
               f"{' ほか' + str(len(still) - 12) + '件' if len(still) > 12 else ''}\n"
               "→ 媒体のエクスポートに含まれていない可能性。"
               "この求人に紐づく応募は「対象外」で作成され、"
               "relinkでも救済されません")
        print(f"[selfheal] {msg}", flush=True)
        try:
            slack_notify(msg, rows=[report_sheet.row(
                "応募の求人の取得", "NG", company, f"求人ID {j}",
                "エアワークのエクスポートに、この求人がありません",
                "エアワークで公開中か確かめてください。公開を終えた求人なら対応不要です")
                for j in still])
        except Exception:  # noqa: BLE001
            pass
    return len(got)



def mask_secret(v: str) -> str:
    """ログ・Slack に出すための伏字。先頭2文字だけ残す。"""
    v = str(v or "")
    return (v[:2] + "…") if len(v) > 2 else "…"


def scrub_secrets(text: str, secrets, passwords=()) -> str:
    """文字列中のログインID・パスワードを伏字に置き換える。

    ★2026-10-05: 本番リポジトリは public で、Actions のログは誰でも読める。
      取得処理の例外文に login_id がそのまま埋め込まれており、アカウントシートで
      ID欄にパスワードが入っている行ではパスワードまでログに出ていた。
      出力の直前でまとめて伏せる (例外文を1か所ずつ直すと漏れる)。
    ★2026-10-13: パスワードは passwords に渡す。先頭2文字も残さず "***" にする
      (secrets に入れると mask_secret が先頭2文字を出してしまう)。
    """
    t = str(text or "")
    pws = {str(x) for x in (passwords or []) if x and len(str(x)) >= 3}
    for v in sorted(pws, key=len, reverse=True):
        t = t.replace(v, "***")
    for v in sorted({str(x) for x in (secrets or []) if x and len(str(x)) >= 3} - pws,
                    key=len, reverse=True):
        t = t.replace(v, mask_secret(v))
    return t


# 認証の欄が「空」とみなす値: 空白とダッシュ類だけ。
# ★2026-10-08 実測: 顧客管理シートでダッシュ1文字だけのセルは ー(U+30FC) 313 /
#   -(U+002D) 21 / ―(U+2015) 16。以前は「ー」「-」しか空とみなさず、
#   「―」をログインIDとして送ってログインを試していた。
# ★PW の空白除去・全角の変換はしない (値が変わるとログインが通らなくなりうる)。
_BLANK_CRED = re.compile(
    r"^[\s\u3000\-\u2010-\u2015\u2212\u30fc\uff0d\uff70\u2500\u2501]*$")


def is_blank_cred(v) -> bool:
    """空白とダッシュ類だけ (= 認証が入っていない) なら True."""
    return _BLANK_CRED.match(str(v or "")) is not None


def has_aw_auth(b_ids, b_pw) -> bool:
    """ログインを試す意味があるか。ID が1つも無い、または PW が無ければ False."""
    return (any(not is_blank_cred(b) for b in (b_ids or []))
            and not is_blank_cred(b_pw))


def auth_fingerprint(b_ids, b_pw) -> str:
    """シートの認証値が変わったかを見るための指紋。値そのものは台帳に残さない。"""
    raw = json.dumps([list(b_ids or []), str(b_pw or "")], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def company_key(company: str) -> str:
    """台帳に会社ごとの記録を置くときの鍵。会社名そのものは台帳に書かない。"""
    return hashlib.sha256(str(company or "").encode("utf-8")).hexdigest()[:16]


def order_aw_groups(cands: list, failed_before) -> list:
    """前回失敗した社を後ろへ回す (同じ扱いの中ではシートの順を保つ)。

    ★2026-10-08: 処理順はシート1の行順で、毎回失敗する社は古い応募が残るため
      先頭に来る。1runの枠 (MAX_AW_ACCOUNTS_PER_RUN=12) を先に使い切り、
      取り込めるはずの社が後回しになっていた
      (実測: 回収run 37604733962 は処理した12社のうち10社が失敗する社)。
    cands: [(key, ...)]、failed_before: key -> bool。
    """
    return sorted(cands, key=lambda c: bool(failed_before(c[0])))


def hold_job_ids(missing, hold_since: dict, tried: set, now: Optional[float] = None,
                 pending: Optional[set] = None) -> set:
    """応募を作らずに待つ求人ID。至急の取得がまだ取りに行っていないもの。

    - 至急の取得の順番待ち (pending) に入っている求人は、時間で打ち切らずに待つ。
      取得が済む (成功 / 3 回失敗) と tried に移り、そこで待ちをやめる。
    - 順番待ちに無い求人 (積めなかった等) は、待ち始めから HOLD_MAX_MIN 分まで待つ。
      待ち始めの記録が無ければ今から待つ。

    ★2026-11-16: 以前は順番待ちの求人も HOLD_MAX_MIN 分で打ち切っていた。PC を止めると
      止めていた時間も待ちに数えられ、再開直後に求人なしで応募を作ってしまう。また止めて
      いた間に増えた求人で順番待ちが長くなると、取りに行く前に打ち切られる。
    """
    now = time.time() if now is None else now
    pending = pending or set()
    return {j for j in missing
            if j not in tried and (j in pending
                                   or now - hold_since.get(j, now) < HOLD_MAX_MIN * 60)}


def _urgent_pending_job_ids() -> set:
    try:
        return aw_urgent_queue.pending_job_ids()
    except Exception:  # noqa: BLE001 — 読めなければ時間の上限だけで判断する
        return set()


def wait_job_due(entry: dict, urgent_waiting_companies: set,
                 now: Optional[datetime] = None) -> bool:
    """WAIT_JOB の行を取り直してよいか。至急の取得の待ち行列にその社が無い (取り終えた) なら
    取り直す。待ち行列にある間は、時間がたっても取り直さない (取り直しても待つだけで、
    AirWork へのログインが増えるだけ。2026-11-16、PC を止めていた間の待ちの扱い)。"""
    try:
        datetime.fromisoformat(entry.get("wait_since") or "")
    except ValueError:
        return True
    return (entry.get("wait_company") or "") not in urgent_waiting_companies


def process_aw_account(
    company: str, b_ids: list[str], b_pw: str,
    out_dir: Path, dry_run: bool = True,
    allow_acquire: bool = False,
    known_absent: Optional[set] = None,
    hold_since: Optional[dict] = None,
) -> dict:
    """AW 1アカウントの応募を取得→登録し、結果のログインID・パスワードを伏せて返す。"""
    res = _process_aw_account_raw(company, b_ids, b_pw, out_dir, dry_run, allow_acquire,
                                  known_absent=known_absent, hold_since=hold_since)
    res["error"] = scrub_secrets(res.get("error", ""), list(b_ids or []),
                                 passwords=[b_pw])
    if res.get("missing_job_ids"):
        # 待ち行列に積むときだけ使う (画面・ログには出さない)。伏せる前の値を別に残す
        res["_urgent_login_id"] = res.get("login_id", "")
    res["login_id"] = mask_secret(res.get("login_id", "")) if res.get("login_id") else ""
    return res


def _raise_if_aw_blocked() -> None:
    """AirWork の CloudFront が 403 を返した後なら、アクセスせずにこの社を失敗にする。

    失敗の社は台帳で DONE にならず、止めている期限が過ぎた後の回でやり直す。
    """
    if aw_pace.is_blocked():
        until = datetime.fromtimestamp(aw_pace.blocked_until()).strftime("%H:%M")
        raise RuntimeError(f"AirWork が403を返したため {until} までアクセスを止めています")


def _new_aw_client(token: str):
    """AW 1社分の HubSpot クライアント (社ごとにまとめて読む版。テストで差し替える)。"""
    return aw_prefetch.PrefetchingHubSpotClient(token)


def _process_aw_account_raw(
    company: str, b_ids: list[str], b_pw: str,
    out_dir: Path, dry_run: bool = True,
    allow_acquire: bool = False,
    known_absent: Optional[set] = None,
    hold_since: Optional[dict] = None,
) -> dict:
    """AW 1アカウントの応募を取得→(案2b求人先行)→登録。複数B系IDは順に試行。
    Returns: {ok, linked, unlinked, no_listing_old, dup, jobs_fetched, error, login_id}
    hold_since: {求人ID: 待ち始めた時刻 (epoch 秒)}。HubSpot に無い求人への応募は、
      至急の取得がまだその求人を取りに行っておらず、待ち始めから HOLD_MAX_MIN 分以内なら
      作らずに待つ (戻り値の held_job_ids)。
    known_absent: 媒体の求人一覧に無かった求人ID (台帳に覚えたもの)。
      自己修復で取りに行かず、その求人への応募は unlinked でなく no_listing_old で数える。
      渡された set は書き換えない (社を並列で処理するため)。今回新たに一覧に無かった
      IDは戻り値の absent_new で返す (呼び出し側が台帳に覚える)。
    ★戻り値の error / login_id は伏せていない。外へ出すのは process_aw_account 経由のみ。"""
    token = os.environ.get("HUBSPOT_ACCESS_TOKEN", "")
    result = {"ok": False, "linked": 0, "unlinked": 0, "no_listing_old": 0, "dup": 0,
              "jobs_fetched": 0, "error": "", "login_id": ""}
    # 社を並列で処理するので、渡された set は書き換えない (手元の写しを使う)。
    # 今回新たに「一覧に無い」と分かった求人IDは result["absent_new"] で返す。
    known = set(known_absent or ())
    result["absent_new"] = []
    last_err = ""
    for bid in b_ids or []:
        if is_blank_cred(bid):
            continue
        try:
            _t = time.monotonic()
            with _AW_BROWSER:   # AirWork へのアクセスは 1 社ずつ
                if not aw_pace.is_blocked():
                    aw_pace.wait_company_turn(priority=True)   # 社と社の間を空ける (PC 全体)
                result["aw_wait_sec"] = result.get("aw_wait_sec", 0) + time.monotonic() - _t
                _t = time.monotonic()
                try:
                    _raise_if_aw_blocked()
                    csv_path = asyncio.run(_fetch_aw_csv(bid, b_pw, out_dir))
                finally:
                    result["aw_sec"] = result.get("aw_sec", 0) + time.monotonic() - _t
        except Exception as e:  # noqa: BLE001
            last_err = f"{bid}: {type(e).__name__}: {str(e)[:100]}"
            continue
        rows = ai.load_applicants_csv(str(csv_path))
        # 応募日時(時刻付き)を分析用に記録 (2026-08-05)。本流に影響しない副産物
        with _APPLY_LOG_LOCK:
            ai.append_apply_time_log(str(csv_path))
        if dry_run:
            result.update(ok=True, login_id=bid, linked=0, unlinked=len(rows),
                          csv=csv_path.name, total=len(rows))
            return result
        # 自己修復 (2026-07-24 ユーザー設計): 応募の求人LISTINGが欠落していたら、
        # その場でその社の求人を習得(mode=full=生成待ち内包)してから import する。
        # → 今回の応募は即紐付き、過去の取りこぼしは呼出側(run)が直後の relink で救出。
        # 生成待ちが重いので1runの習得社数は呼出側が cap する(allow_acquire)。
        jobs_fetched = 0
        # ★この社の求人と既存の応募を先にまとめて読む (2026-10-13、aw_prefetch の説明)。
        #   行ごとの問い合わせを手元で答える。読めなかった分は従来どおり1行ずつ問い合わせる。
        cli = _new_aw_client(token)
        job_ids = list({r.media_job_id for r in rows if r.media_job_id})
        cli.prefetch_listings(job_ids)
        # allow_acquire は bool か、枠を1つ取れたら True を返す関数 (並列のとき)。
        # 関数のときは、欠けている求人が実際にあるときだけ枠を取る。
        if allow_acquire:
            try:
                missing = cli.missing_listings(job_ids)
                if missing is None:   # まとめて読めなかったときは従来の数え方
                    missing = _missing_aw_listings(job_ids, token)
                # ★前回までに「媒体の求人一覧に無い」と確かめた求人IDは取りに行かない
                #   (2026-10-08)。応募CSVには終わった求人への過去の応募も残るので、
                #   放っておくと取り込みのたびに同じIDで全件の求人取得 (約8分・
                #   ログイン1回) をやり直していた。新しい求人IDが出たときは従来どおり。
                known_missing = [j for j in missing if j in known]
                missing = [j for j in missing if j not in known]
                if known_missing:
                    print(f"  自己修復: {plog.mask_name(company)} 求人の一覧に無いと確認済みの"
                          f"求人ID {len(known_missing)}件は取り直さない", flush=True)
                acquire_now = bool(missing) and (allow_acquire() if callable(allow_acquire)
                                                 else True)
                if missing and not acquire_now:
                    # ★2026-10-16: この回で取りに行かない (枠が 0) ときは、無い求人IDを
                    #   呼び出し側へ返し「すぐ取りに行く」待ち行列に積ませる。以前はここで
                    #   何も返さず、19:05 の回の求人の無い応募が積まれなかった。
                    result["missing_job_ids"] = list(missing)
                    # ★2026-11-12: 求人を待つ判定がこちらの分岐に無く、10/26 以降一度も
                    #   待たずに求人の無い応募を作っていた (本番は allow_acquire に関数を渡し、
                    #   枠 JAS_SELFHEAL_MAX_ACQUIRE=0 なので必ずここを通る)。
                    result["held_job_ids"] = sorted(hold_job_ids(
                        result["missing_job_ids"], hold_since or {},
                        aw_urgent_queue.tried_ids(), pending=_urgent_pending_job_ids()))
                if acquire_now:
                    print(f"  自己修復: {plog.mask_name(company)} 求人LISTING欠落"
                          f"{len(missing)}件 → 習得(mode=full)開始", flush=True)
                    plog.detail("aw_selfheal_acquire", company=company,
                                missing_job_ids=missing)
                    absent: list = []
                    lids: dict = {}
                    _t = time.monotonic()
                    with _AW_BROWSER:   # AirWork へのアクセスは 1 社ずつ
                        if not aw_pace.is_blocked():
                            aw_pace.wait_company_turn(priority=True)
                        result["aw_wait_sec"] = (result.get("aw_wait_sec", 0)
                                                 + time.monotonic() - _t)
                        _t = time.monotonic()
                        try:
                            _raise_if_aw_blocked()
                            jobs_fetched = _ensure_aw_jobs(bid, b_pw, missing, out_dir,
                                                           absent_out=absent,
                                                           listing_ids_out=lids,
                                                           company=company)
                        finally:
                            result["selfheal_sec"] = time.monotonic() - _t
                    known.update(absent)
                    result["absent_new"].extend(absent)
                    result["acquired_job_ids"] = missing  # 過去分救出(ピンポイントrelink)用
                    # ★作った求人を手元に足す。以前はここで15秒待って Search の
                    #   反映を待っていた (2026-10-13 廃止)。
                    cli.add_listings(lids, bid)
            except Exception as e:  # noqa: BLE001
                print(f"  自己修復失敗(応募は続行・対象外->後続relinkで救出): "
                      f"{type(e).__name__}: {scrub_secrets(str(e), [bid], passwords=[b_pw])[:80]}", flush=True)
        else:
            # ★2026-10-16: この回では求人を取りに行かず、HubSpot に無い求人IDを呼び出し側へ返す。
            #   呼び出し側が「すぐ取りに行く」待ち行列 (fetchers/aw_urgent_queue.py) に積み、
            #   別のタスクがその社の求人だけを取って紐付け直す (ユーザー指示「未連携なら速攻で」)。
            try:
                missing = cli.missing_listings(job_ids)
                if missing is None:
                    missing = _missing_aw_listings(job_ids, token)
                result["missing_job_ids"] = [j for j in missing if j not in known]
                result["held_job_ids"] = sorted(hold_job_ids(
                    result["missing_job_ids"], hold_since or {},
                    aw_urgent_queue.tried_ids(), pending=_urgent_pending_job_ids()))
            except Exception as e:  # noqa: BLE001 — 数えられなくても応募の取り込みは続ける
                print(f"  求人の有無を数えられませんでした: {type(e).__name__}", flush=True)
        # 応募import (存在するLISTINGへ紐付け。無ければ対象外)
        cli.prefetch_appointments(
            (getattr(rows[0], "media", "") or "AirWork") if rows else "AirWork", job_ids)
        results = ai.run_import(rows, cli, default_login_id=bid,
                                hold_job_ids=set(result.get("held_job_ids") or ()))
        result["hubspot"] = dict(cli.stats)
        from collections import Counter
        st = Counter(r.status for r in results)
        n_err = st.get("error", 0)
        # ★ok は「CSVが落ちた」ではなく「取り込めた」を意味させる (2026-08-07)。
        #   旧実装は無条件に ok=True で、呼び出し側はそれだけを見て
        #   グループ全件を台帳DONEにしていた。そのため
        #     - 応募0件のCSV
        #     - 全行がHubSpotエラーで落ちたCSV
        #   でも「処理済み」になり、二度と取りに行かなくなる。しかも
        #   error件数はログにもSlackにも出ず、**全滅しても無音**だった。
        #   1件でも成功していれば ok、全部エラーなら ok=False で再試行に回す。
        # ★2026-10-13: 1行でもエラーがあれば ok=False にする。
        #   実例: 専用PCの Wi-Fi が 4分切れた間に 214行中190行がエラーになったが、
        #   24行成功していたので ok になり、その社の通知は台帳で DONE にされた
        #   (190行は二度と取りに行かない)。成功した行は次の回で重複として飛ぶので、
        #   やり直しても二重には作られない。
        ok = n_err == 0
        # ★紐付け先の無い古い応募を、未紐付けと分けて数える (2026-10-08)。
        #   媒体の求人一覧に無い求人 (= 終わって消えた求人) への応募は、紐付く先が
        #   どこにも無い。実測: 8/1以降に作ったAWの応募で求人に紐付いていない
        #   623件は、すべて応募日が8/1より前で、211種の求人IDがHubSpotに無かった。
        #   同じ「未紐付け」に混ぜると、人が直すべき未紐付けが見えなくなる。
        #   取り込み自体は今までどおり行う (対象外＋備考「求人未特定」)。
        n_old = sum(1 for r in results
                    if r.status == "unlinked" and r.media_job_id in known)
        result.update(ok=ok, login_id=bid, jobs_fetched=jobs_fetched,
                      linked=st.get("linked", 0),
                      unlinked=st.get("unlinked", 0) - n_old,
                      no_listing_old=n_old,
                      dup=st.get("skip_duplicate", 0),
                      held=st.get("held", 0),
                      error_rows=n_err, total=len(results))
        if n_err:
            result["error"] = (f"{bid}: 取込エラー {n_err}/{len(results)}行")
            print(f"  ⚠️ {plog.mask_name(company)}: 取込エラー {n_err}/{len(results)}行 "
                  f"(ok={ok})", flush=True)
            plog.detail("aw_import_error_rows", company=company,
                        error_rows=n_err, total=len(results), ok=ok)
        return result
    result["error"] = last_err or "有効なB系IDなし"
    return result


# ============================================================================
# HR 1マスター処理 (日付範囲で全顧客一括fetch → applicant_import)
# ============================================================================
def _q_date_to_iso(s: str) -> Optional[str]:
    """queue の日付 '2026/5/12' → '2026-05-12'."""
    import re
    m = re.match(r"(\d{4})/(\d{1,2})/(\d{1,2})", (s or "").strip())
    if not m:
        return None
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


async def _fetch_hr_csv(out_dir: Path, date_from: str, date_to: str) -> Path:
    from scripts.job_application_sync.fetchers import hr_applicant_fetcher as hf
    return await hf.fetch_hr_applicants(out_dir, date_from, date_to, headless=True)


def _report_clipped() -> None:
    """65,536文字超で切り詰めた件数 (公開ログは件数だけ。プロパティ名は非公開側)。"""
    clipped = hrf.take_clipped()
    if clipped:
        plog.public(f"[applicant_sync] HR追加項目: 65,536文字超で切り詰め "
                    f"{len(clipped)}件")
        plog.detail("hr_props_clipped", names=sorted(set(clipped)),
                    count=len(clipped))


def _report_hr_extras(results, page_fields, detail, dstats, ledger, cli) -> None:
    """CSVの追加項目の取りこぼし件数と、詳細ページの書込み (公開ログには件数だけ)。"""
    dropped = sorted({n for r in results for n in r.dropped_props})
    n_dropped_rows = sum(1 for r in results if r.dropped_props)
    if dropped:
        plog.public(f"[applicant_sync] HR追加項目: HubSpotに無いプロパティ "
                    f"{len(dropped)}種を {n_dropped_rows}行で書かず")
        plog.detail("hr_props_dropped", names=dropped, rows=n_dropped_rows)
    _report_clipped()
    if detail is None or ledger is None:
        return
    appt_of = {r.hr_applicant_id: r.appointment_id for r in results
               if r.hr_applicant_id and r.appointment_id}
    written = nothing = errors = no_appt = 0
    for hr_id, parsed in detail.parsed.items():
        appt = appt_of.get(hr_id)
        if not appt:
            no_appt += 1          # 取込に失敗した人。次回また取る (失敗回数には数えない)
            continue
        out = hrf.apply_page_fields(cli, appt, parsed, page_fields)
        if out == "error":
            errors += 1
            hrf.record_detail_failure(ledger, hr_id)
        else:
            written += out == "written"
            nothing += out == "nothing"
            hrf.record_detail_done(ledger, hr_id)
    for hr_id in detail.failed:
        hrf.record_detail_failure(ledger, hr_id)
    _report_clipped()   # 詳細ページ分 (書込み時に切ったもの)
    plog.public(
        f"[applicant_sync] HR詳細ページ: 対象={dstats.get('selected', 0)} "
        f"取得={len(detail.parsed)} 書込={written} 変更なし={nothing} "
        f"未取得={len(detail.failed) + len(detail.not_reached)} "
        f"書込失敗={errors} 取込なし={no_appt} 諦め累計={dstats.get('gave_up', 0)} "
        f"再ログイン={detail.relogins} 中断={detail.stopped or 'なし'}")


async def _fetch_hr_csv_with_details(out_dir: Path, date_from: str, date_to: str,
                                     select_ids):
    from scripts.job_application_sync.fetchers import hr_applicant_fetcher as hf
    return await hf.fetch_hr_applicants_with_details(
        out_dir, date_from, date_to, select_ids, headless=True)


def _select_hr_detail_ids(csv_path, ledger, stats: dict) -> list:
    """CSVの応募者のうち、詳細ページをまだ取っていない人 (新しい応募から) を選ぶ。"""
    rows = [r for r in ai.load_applicants_csv(str(csv_path)) if r.hr_applicant_id]
    rows.sort(key=lambda r: r.apply_date, reverse=True)
    picked, done, gave_up = hrf.select_detail_ids(
        ledger, [r.hr_applicant_id for r in rows], _detail_max_per_run())
    stats.update(candidates=len(rows), done_before=done, gave_up=gave_up,
                 selected=len(picked))
    return picked


def _detail_max_per_run() -> int:
    return int(os.environ.get("JAS_HR_DETAIL_MAX", "20"))


def process_hr_batch(items, out_dir: Path, dry_run: bool = True,
                     date_from: str = "", date_to: str = "",
                     ledger=None) -> dict:
    """HR応募を日付範囲で1マスター取得→登録。
    date_from/to 未指定なら queue項目の日付範囲(最大60日にcap)から算出。"""
    token = os.environ.get("HUBSPOT_ACCESS_TOKEN", "")
    result = {"ok": False, "linked": 0, "unlinked": 0, "dup": 0, "error": "",
              "date_from": "", "date_to": ""}
    # 日付範囲決定
    if not (date_from and date_to):
        ds = sorted(d for d in (_q_date_to_iso(it.columns.get("D", ""))
                                for it in items) if d)
        if not ds:
            result["error"] = "HR項目に有効な日付なし"
            return result
        date_to = date_to or ds[-1]
        # 60日capで開始日を決定
        from datetime import date as _date, timedelta
        y, m, d = map(int, date_to.split("-"))
        cap = (_date(y, m, d) - timedelta(days=60)).isoformat()
        date_from = date_from or max(ds[0], cap)
    result["date_from"], result["date_to"] = date_from, date_to
    cli = None
    page_fields: dict = {}
    dstats: dict = {}
    detail = None
    try:
        if dry_run:
            csv_path = asyncio.run(_fetch_hr_csv(out_dir, date_from, date_to))
        else:
            cli = ai.RealHubSpotClient(token)
            # 詳細ページで取る項目のうち、対応先が決まっていて HubSpot に実在するもの。
            # 無ければ詳細ページは取りに行かない (Actions の時間を使わない)
            page_fields = hrf.active_page_fields(cli.known_appointment_props())
            select = None
            if page_fields and ledger is not None:
                def select(p):
                    return _select_hr_detail_ids(p, ledger, dstats)
            csv_path, detail = asyncio.run(_fetch_hr_csv_with_details(
                out_dir, date_from, date_to, select))
    except Exception as e:  # noqa: BLE001
        result["error"] = f"{type(e).__name__}: {str(e)[:120]}"
        return result
    if not dry_run:
        plog.public(f"[applicant_sync] HR詳細ページ: "
                    f"{'取得あり' if page_fields else 'スキップ (対応プロパティなし)'}")
    rows = ai.load_applicants_csv(str(csv_path))
    # 応募日時(時刻付き)を分析用に記録 (2026-08-05)。本流に影響しない副産物
    ai.append_apply_time_log(str(csv_path))
    if dry_run:
        result.update(ok=True, unlinked=len(rows), total=len(rows),
                      csv=csv_path.name)
        return result
    results = ai.run_import(rows, cli)
    from collections import Counter
    st = Counter(r.status for r in results)
    _report_hr_extras(results, page_fields, detail, dstats, ledger, cli)
    n_err = st.get("error", 0)
    # ★AW側と同じ判定に揃える (2026-08-08)。
    #   2026-08-07 に AW(process_aw_account) だけ是正し、HRを直し忘れていた。
    #   HRは ok=True がハードコードで error 件数を数えてすらいなかったため、
    #   何行落ちても「✅ HR: 応募取込 linked=0 unlinked=0 dup=0」と出て
    #   台帳DONE になり、二度と取りに行かなかった。
    #   実測: 2026-07-06 の32件がこれで11日間誰にも見えないまま消えていた
    #   (CSVの行index 1105〜1136。直前直後の行は作成成功しているので
    #    「到達したのに作成されなかった」ことが確定している)。
    #   1件でも成功していれば ok、全部エラーなら ok=False で再試行に回す。
    ok = (len(results) == 0) or (n_err < len(results))
    result.update(ok=ok, linked=st.get("linked", 0),
                  unlinked=st.get("unlinked", 0),
                  dup=st.get("skip_duplicate", 0),
                  error_rows=n_err, total=len(results))
    if n_err:
        result["error"] = f"HR: 取込エラー {n_err}/{len(results)}行"
        print(f"  ⚠️ HR: 取込エラー {n_err}/{len(results)}行 (ok={ok})",
              flush=True)
    return result


# ============================================================================
# メイン runner
# ============================================================================
def run(dry_run: bool = True, limit_accounts: Optional[int] = None,
        media_filter: str = "BOTH",
        hr_date_from: str = "", hr_date_to: str = "",
        source: str = "queue", hr_cutoff_iso: str = "") -> dict:
    lock = Lock()
    if not lock.acquire():
        print("[applicant_sync] 別インスタンス実行中 -> skip", flush=True)
        return {"skipped": True}
    ledger = Ledger(merge_from=LEDGER_MERGE_FROM)
    if ledger.merged:
        print(f"[applicant_sync] 回収runの台帳から {ledger.merged}件を反映", flush=True)
    out_dir = _REPO / "scratchpad" / "applicant_sync_csv"
    # unlinked       : 求人に紐付かなかった応募 (人が直す余地があるもの)
    # no_listing_old : 媒体の求人一覧に無い求人への応募 (紐付け先がどこにも無い)
    # no_auth        : 企業AirWorkのID・PWがシートに無く、ログインしなかった応募
    summary = {"accounts": 0, "done": 0, "failed": 0, "reported": 0,
               "unresolved": 0, "out_of_scope": 0, "linked": 0,
               "unlinked": 0, "no_listing_old": 0, "no_auth": 0, "held": 0}
    try:
        if source == "sheet1":
            # GAS queue座礁の迂回: シート1を直読み(F列マーカーで未処理判定)。
            # cutoff未指定なら直近14日(処理を軽く保つ。古いbacklogは別途catch-up)。
            if not hr_cutoff_iso:
                from datetime import date as _date, timedelta as _td
                hr_cutoff_iso = (_date.today() - _td(days=14)).isoformat()
                # ★専用PCへ移した日 (2026-11-19 決定)。PC は Actions の台帳を持たないので、
                #   この日より前の通知は読まない (Actions で済んだ通知を取り直さない)。
                #   14日たてば効かなくなる。HR だけの回でしか使わない。
                since = os.environ.get("JAS_HR_SINCE", "").strip()
                if (media_filter == "HR" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", since)
                        and since > hr_cutoff_iso):
                    hr_cutoff_iso = since
            print(f"[applicant_sync] シート1直読み "
                  f"(cutoff={hr_cutoff_iso}, dry_run={dry_run})", flush=True)
            # media_filter を素通し(BOTH=HR+AW を読む)。AWは後段 aw_groups で処理。
            # (旧: BOTHをHRへ潰してAW保留していたが、突合復活に伴い解除 2026-07-22)
            try:
                items = aq.read_new_items_from_sheet1(
                    cutoff_iso=hr_cutoff_iso, media_filter=media_filter)
            finally:
                _report_sheet1_health(ledger, hr_cutoff_iso, dry_run)
        else:
            print(f"[applicant_sync] queue検知... (dry_run={dry_run})", flush=True)
            items = aq.read_new_items()
        # 台帳で処理不要の項目を除外:
        #   DONE/SKIP = 完了・対象外。
        #   FAILED かつ試行上限超過 = 認証欠落/ログイン失敗の恒常エラー。除外しないと
        #   先頭スロットに居座り続け(実測156回リトライ)、後続の正常アカウントが永久に
        #   処理されずAWが詰まる(2026-07-23 発見)。上限超過はSlack報告済=手動対応待ち。
        try:
            _urgent_waiting = aw_urgent_queue.pending_companies()
        except Exception:  # noqa: BLE001 — 読めなければ待たずに取り直す
            _urgent_waiting = set()

        def _skip_item(it) -> bool:
            rid = it.row_id
            st = ledger.status(rid)
            if st in ("DONE", "SKIP"):
                return True
            if st == "WAIT_JOB":
                # 至急の取得がこの社の求人を取り終えたら (待ち行列から外れたら) 取り直す。
                # 待ちすぎたら取り直し、process 側が hold から外して求人なしで作る。
                return not wait_job_due(ledger.data.get(rid) or {}, _urgent_waiting)
            if st == "FAILED" and ledger.attempts(rid) >= MAX_ATTEMPTS:
                # ★恒久除外にしない (2026-08-07)。
                #   5分間隔なので3回失敗＝**15分で永久に見放す**設計だった。
                #   2026-08-04 に媒体側のレイアウト変更で「DLボタン未検出」が
                #   全社横断で発生し、A社/B社/C社/D社/
                #   E社/F社 の6社が15分で除外された。ボタンを
                #   直しても**自動では戻らない**(実測: 8/04以降ずっと未処理)。
                #   媒体側の一時障害と恒久的な設定不備を区別できないので、
                #   時間を置いて必ず再試行する。
                return not _retry_due(rid)
            return False

        def _retry_due(rid: str) -> bool:
            """上限超えの項目を再試行してよいか。最終更新からの経過で判断。

            指数バックオフ: 3回目=1h / 4回目=2h / 5回目=4h … 最大24h。
            媒体の一時障害は数時間で復旧するので、その頃に自然に戻る。
            """
            e = ledger.data.get(rid) or {}
            ts = e.get("updated")
            if not ts:
                return True
            try:
                last = datetime.fromisoformat(ts)
            except ValueError:
                return True
            n = max(0, e.get("attempts", MAX_ATTEMPTS) - MAX_ATTEMPTS)
            wait_h = min(24, 2 ** n)          # 1,2,4,8,16,24h
            return (datetime.now() - last).total_seconds() >= wait_h * 3600
        # ── 台帳がどれだけ除外しているかを必ず出す ──────────────────
        # なぜ要るか (2026-08-07): CIでは毎回 accounts:0 なのに、ローカルで
        # 同じ集約を回すと49社/145件が対象になる。差は台帳しかないが、台帳は
        # actions/cache の中にあり外から読めないため、**何件をどの理由で
        # 落としたかが誰にも見えなかった**。落とした事実を必ずログに残す。
        _before = len(items)
        _st = {"DONE": 0, "SKIP": 0, "FAILED_OVER": 0, "OTHER": 0}
        for _it in items:
            _s = ledger.status(_it.row_id)
            if _s == "DONE":
                _st["DONE"] += 1
            elif _s == "SKIP":
                _st["SKIP"] += 1
            elif _s == "FAILED" and ledger.attempts(_it.row_id) >= MAX_ATTEMPTS:
                _st["FAILED_OVER"] += 1
        items = [it for it in items if not _skip_item(it)]
        print(f"[applicant_sync] 台帳による除外: {_before}件 → {len(items)}件 "
              f"(DONE={_st['DONE']} SKIP={_st['SKIP']} "
              f"FAILED上限超={_st['FAILED_OVER']}) / 台帳の総記録数="
              f"{ledger.n_records():,}", flush=True)
        # セッション再利用が効いているか (BAN対策の本丸。設計書2026-07-07)。
        # 保存されていなければ毎回フルログイン = PW反復送信 = BANリスク源。
        try:
            _sess = list(SESSION_DIR.glob("*.json")) if SESSION_DIR.exists() else []
            print(f"[applicant_sync] AWセッション保存数: {len(_sess)}件 "
                  f"({SESSION_DIR})", flush=True)
        except OSError:
            pass
        resolver = aq.AccountResolver().build()
        grouped, unresolved = aq.aggregate_by_account(items, resolver)

        # 未突合 → 報告(放置ゼロ)。ただし**性質の違う2つを分ける**:
        #   (a) スコープ外の媒体 (アイデム/ジモティー等)
        #       取り込む実装がそもそも無い。毎回「エラー」で報告しても
        #       誰も動けず、本当に対処が要る(b)が埋もれる。件数だけ出す。
        #   (b) AW/HRなのにアカウントを特定できない
        #       顧客管理シートに会社名の登録が無い等。人が対処できる。
        # 2026-08-06 実測: (a)94件 / (b)93件。同じ扱いにしていたため
        # 187件の警告が毎回出て、内訳が誰にも分からなくなっていた。
        out_of_scope = [u for u in unresolved if u.media == "OTHER"]
        need_action = [u for u in unresolved if u.media != "OTHER"]
        summary["unresolved"] = len(need_action)
        summary["out_of_scope"] = len(out_of_scope)
        if out_of_scope:
            media_names = sorted({(u.company or "") for u in out_of_scope})
            print(f"[applicant_sync] スコープ外の媒体 {len(out_of_scope)}件 "
                  f"/ {len(media_names)}社 (取込対象外。社名は非公開ログ)", flush=True)
            plog.detail("out_of_scope_media", n=len(out_of_scope),
                        companies=media_names[:50])
        if need_action:
            # ★社ごとにまとめ、理由を書き、同じ社は1日1回だけ送る (2026-10-16)。
            #   以前は 5分ごとの回のたびに同じ内容を送り、同じ社を通知の数だけ並べ、
            #   「会社名の登録が無い可能性」としか書かなかった (何を直せばよいか不明)。
            by_co: dict = {}
            for u in need_action:
                k = (u.media, u.company, _norm_mail(u.login_id))
                by_co.setdefault(k, []).append(u)
            today = datetime.now().strftime("%Y-%m-%d")
            lines = []
            u_rows: list = []
            for (media, comp, _m), us in by_co.items():
                nk = company_key(f"{media}|{comp}|{_m}")
                if ledger.meta("unresolved_notified", nk).get("day") == today:
                    continue
                ledger.set_meta("unresolved_notified", nk, day=today)
                try:
                    why = resolver.explain(us[0])
                except Exception as e:  # noqa: BLE001 — 理由が取れなくても通知は送る
                    why = f"理由を判定できませんでした ({type(e).__name__})"
                media_ja = 'エアワーク' if media == 'AW' else 'HRハッカー' if media == 'HR' else media
                lines.append(f"・{comp[:24]} ({media_ja}・応募{len(us)}件): {why}")
                for u in us:
                    u_rows.append(report_sheet.row(
                        "応募の会社を特定できない", "NG", comp,
                        f"{media_ja} シート1 {u.sheet_row}行目" if u.sheet_row else media_ja,
                        why, "顧客管理シートを直すと、次の回から取り込みます"))
            if lines:
                slack_notify(dry_run=dry_run, message=
                    f"⚠️ 応募連携: 応募の会社を顧客管理シートで特定できません ({len(lines)}社)\n"
                    + "\n".join(lines[:15])
                    + (f"\n…ほか{len(lines) - 15}社" if len(lines) > 15 else "")
                    + "\n→ 取り込みはされていません。シートを直すと次の回から取り込みます。"
                      "同じ社のこの通知は1日1回です", rows=u_rows)

        # ---- HR: 1マスターで日付範囲一括 (リクロジアドレスで100%突合) ----
        hr_items = grouped.get("HR::master", [])
        if hr_items and media_filter in ("HR", "BOTH"):
            print(f"[applicant_sync] HR: {len(hr_items)}件を1マスターで処理",
                  flush=True)
            res = process_hr_batch(hr_items, out_dir, dry_run,
                                   date_from=hr_date_from, date_to=hr_date_to,
                                   ledger=ledger)
            # HRハッカーの管理アカウントのID・パスワードも公開ログに出さない
            res["error"] = scrub_secrets(res.get("error", ""),
                                         [os.environ.get("HRHACKER_USER", "")],
                                         passwords=[os.environ.get("HRHACKER_PASS", "")])
            if res["ok"]:
                # 放置ゼロ: 取得した日付範囲に入る項目だけ DONE。
                # 範囲外(古い/未来)は未登録なので NEW のまま残す(次の広い範囲で処理)。
                df, dt = res["date_from"], res["date_to"]
                covered = uncovered = 0
                covered_rows: list = []
                for it in hr_items:
                    d = _q_date_to_iso(it.columns.get("D", ""))
                    if d and df <= d <= dt:
                        ledger.mark(it.row_id, "DONE")
                        covered += 1
                        if it.sheet_row:
                            covered_rows.append(it.sheet_row)
                    else:
                        uncovered += 1  # NEW のまま
                # シート1直読み時: 重複防止の本命は台帳(ledger, row_id=内容ハッシュ,
                # 行削除に強い)。F列マーカーは"あれば尚可"の best-effort(書込権限が
                # 無ければ台帳のみで機能する。403等でrun全体を落とさない)。
                if source == "sheet1" and not dry_run and covered_rows:
                    try:
                        m = aq.mark_sheet1_rows(covered_rows)
                        print(f"  シート1 F列マーク: {m}行", flush=True)
                    except Exception as e:  # noqa: BLE001
                        # ★型名だけ出して黙るのをやめる (2026-08-07)。
                        #   スコープが readonly で403が返り続けていたが、
                        #   「skip」としか出ないため**本番で一度も書けて
                        #   いない事実に誰も気づけなかった**(実測: F列の
                        #   「受入済」= 0件)。現場はシート1を見ても処理済みか
                        #   判別できない状態が続いていた。理由を出し、
                        #   繰り返すならSlackへ上げる。
                        print(f"  ⚠️ シート1 F列マーク失敗: "
                              f"{type(e).__name__}: {str(e)[:120]}", flush=True)
                        slack_notify(dry_run=dry_run, message=
                            f"⚠️ シート1のF列に処理済みマークを書けません\n"
                            f"{type(e).__name__}: {str(e)[:150]}\n"
                            f"→ 現場がシート上で処理状況を判別できません")
                summary["done"] += covered
                summary["linked"] += res.get("linked", 0)
                print(f"  ✅ HR: 応募取込 linked={res.get('linked')} "
                      f"unlinked={res.get('unlinked')} dup={res.get('dup')} "
                      f"範囲={df}〜{dt} / queue項目 DONE={covered} "
                      f"範囲外残={uncovered}", flush=True)
            else:
                atts = 0
                for it in hr_items:
                    atts = ledger.bump(it.row_id, res["error"])
                summary["failed"] += len(hr_items)
                if atts >= MAX_ATTEMPTS and _first_report_today(ledger, "hr_fail_notified", "master"):
                    summary["reported"] += 1
                    cause, action = alert_text.classify_hr_error(res["error"])
                    slack_notify(dry_run=dry_run, message=alert_text.hr_failure_message(
                        res["error"], atts), rows=[report_sheet.row(
                            "HRハッカーの取り込み失敗", "NG", "", f"応募 {len(hr_items)}件",
                            f"{cause} ({atts}回目)", action)])
                print(f"  {'❌' if atts >= MAX_ATTEMPTS else '⏳'} HR: "
                      f"{res['error']} ({atts}/{MAX_ATTEMPTS}回)", flush=True)

        # ---- リクロジ (reclogi.jp): GAS が書いたタブ「リクロジ応募」を読む (2026-10-20) ----
        # HR を含む回だけ (Actions の --media HR)。AW 専用PC (--media AW) では走らせない。
        # 後段 (顧客シート転記・relink) より前に走らせ、この回で入った応募も後段に乗せる。
        # 本線 (HR/AW) を道連れにしない = 失敗しても握って続行する。黙らせはしない。
        if media_filter in ("HR", "BOTH"):
            try:
                summary["reclogi"] = reclogi.run(
                    dry_run=dry_run, ledger=ledger, max_attempts=MAX_ATTEMPTS,
                    notify=lambda m: slack_notify(m, dry_run=dry_run))
            except Exception as e:  # noqa: BLE001
                print(f"[applicant_sync] リクロジ応募の取り込み失敗(本線には影響なし): "
                      f"{type(e).__name__}: {str(e)[:120]}", flush=True)
                slack_notify(dry_run=dry_run, message=
                    f"⚠️ リクロジ応募の取り込みが失敗: {type(e).__name__}")

        # HR だけの回は AW を触らない。以前はここで return していたため、後ろの
        # 顧客シート転記と relink まで飛ばしていた (2026-10-13)。AW を空にして
        # 素通りさせ、台帳の保存と後段は通常どおり走らせる。
        aw_groups = ({k: v for k, v in grouped.items() if k.startswith("AW::")}
                     if media_filter in ("AW", "BOTH") else {})
        # ── 枠を数える前に、ログインしなくても結果が決まる社を外す (2026-10-08) ──
        #   以前は枠 (先頭12社) を取ってから認証を見ていたため、解約済・認証なしの
        #   社もログインする社と同じく1枠を使っていた。
        #   認証なし (IDかPWが空・ダッシュだけ) は、何度試しても結果が同じ。
        #   シートの認証値が変わるまで再試行せず、Slack も初回 (と値が変わったとき) だけ。
        runnable: list = []
        n_noauth_co = 0
        for key, group in aw_groups.items():
            company = key[len("AW::"):]
            acc = resolver.resolve(group[0])
            if acc is None or acc.closed:
                for it in group:
                    ledger.mark(it.row_id, "SKIP", "closed/unresolved")
                continue
            ck = company_key(company)
            if not has_aw_auth(acc.b_ids, acc.b_pw):
                n_noauth_co += 1
                summary["no_auth"] += len(group)
                fp = auth_fingerprint(acc.b_ids, acc.b_pw)
                if ledger.meta("aw_noauth", ck).get("auth") != fp:
                    ledger.set_meta("aw_noauth", ck, auth=fp)
                    summary["reported"] += 1
                    slack_notify(dry_run=dry_run, message=
                        f"⚠️ 応募取り込み: {company} の企業AirWorkのIDかPWが"
                        f"顧客管理シートに入っていません (応募{len(group)}件)\n"
                        f"→ シートに入れると、次の回から自動で取り込みます。"
                        f"入るまでこの社はログインせず、この通知も繰り返しません",
                        rows=[report_sheet.row(
                            "企業AirWorkのIDかPWが無い", "NG", company,
                            f"シート1 {it.sheet_row}行目" if it.sheet_row else "",
                            "顧客管理シートに企業AirWorkのIDかPWが入っていません",
                            "顧客管理シートに入れると、次の回から取り込みます")
                            for it in group])
                    print(f"  ❌ {plog.mask_name(company)}: 認証なし (応募{len(group)}件・"
                          f"ログインせず→Slack報告)", flush=True)
                    plog.detail("aw_no_auth", company=company, applicants=len(group))
                continue
            if ledger.meta("aw_noauth", ck).get("auth"):
                ledger.set_meta("aw_noauth", ck, auth="")   # 認証が入った
            runnable.append((key, acc))
        runnable = order_aw_groups(
            runnable,
            lambda k: ledger.meta("aw_fail", company_key(k[len("AW::"):])).get("failed"))
        n_failed_before = sum(
            1 for k, _a in runnable
            if ledger.meta("aw_fail", company_key(k[len("AW::"):])).get("failed"))
        # 1runのAWアカウント数の上限 (MAX_AW_ACCOUNTS_PER_RUN、AW_PARALLEL 並列で処理)
        cap = limit_accounts if limit_accounts else MAX_AW_ACCOUNTS_PER_RUN
        keys = runnable[:cap]
        if n_noauth_co:
            print(f"[applicant_sync] 認証なし {n_noauth_co}社 / 応募{summary['no_auth']}件は"
                  f"ログインせず枠も使わない", flush=True)
        if len(runnable) > len(keys) or n_failed_before:
            print(f"[applicant_sync] AW {len(runnable)}社中 今回{len(keys)}社処理 "
                  f"(残{len(runnable)-len(keys)}社は次サイクル。"
                  f"前回失敗した{n_failed_before}社は後ろへ)", flush=True)
        # 自己修復の1run習得budget: 求人習得(mode=full)は生成待ちを内包し重いため
        # 少数に cap。溢れた社は次サイクル(5分毎)で自動的に習得される。
        # ★2026-10-13 既定を 0 (応募の回では求人を取りに行かない) に変更 (ユーザー決定):
        #   「応募が来た案件を速攻で HubSpot に連携するのがスピードが必要。求人は
        #    1日1〜3回ゆっくり更新して差異を分析すればよい」。
        #   実測: 応募の回の中の求人取得は 1社で約10分 (栗山***、求人37件)。その間
        #   AirWork へのアクセスの順番を握るため、他社の応募の取り込みが止まる。
        #   求人の無い応募は従来どおり「対象外」で先に登録し、求人の巡回 (1日3回) で
        #   求人が入った後、HR の回 (5分ごと) の relink で紐付く。
        acquire_budget = int(os.environ.get("JAS_SELFHEAL_MAX_ACQUIRE", "0"))
        acquired_job_ids: list = []
        # 媒体の求人一覧に無かった求人ID (台帳に覚えている分 + この回に見つけた分)
        known_absent = ledger.meta_names("aw_absent_job")
        absent_before = set(known_absent)
        # ★社を並列で処理する (2026-10-13、AW_PARALLEL)。台帳・集計・表示は
        #   このスレッド (結果を受け取る側) だけが触る。各社の処理は自分の結果を返すだけ。
        #   自己修復の枠は、欠けている求人を実際に取りに行く社が取る (取った時点で数える)。
        _acq_lock = threading.Lock()
        _acq = {"n": 0}

        def _claim_acquire() -> bool:
            with _acq_lock:
                if _acq["n"] >= acquire_budget:
                    return False
                _acq["n"] += 1
                return True

        absent_snapshot = frozenset(known_absent)
        hold_snapshot = {j: float(ledger.meta("aw_hold_job", j).get("since") or 0)
                         for j in ledger.meta_names("aw_hold_job")}

        def _work(company, acc):
            t0 = time.monotonic()
            r = process_aw_account(
                company, acc.b_ids, acc.b_pw, out_dir, dry_run,
                allow_acquire=(_claim_acquire if not dry_run else False),
                known_absent=absent_snapshot, hold_since=hold_snapshot)
            r["elapsed"] = time.monotonic() - t0
            return r

        t_all = time.monotonic()
        pool = ThreadPoolExecutor(max_workers=min(AW_PARALLEL, max(1, len(keys))),
                                  thread_name_prefix="aw")
        futs = {pool.submit(_work, key[len("AW::"):], acc): (key, acc)
                for key, acc in keys}
        for fut in as_completed(futs):
            key, acc = futs[fut]
            group = aw_groups[key]
            company = key[len("AW::"):]
            ck = company_key(company)
            summary["accounts"] += 1
            try:
                res = fut.result()
            except Exception as e:  # noqa: BLE001 — 1社の予期しない例外で他社を止めない
                res = {"ok": False, "error": scrub_secrets(
                    f"{type(e).__name__}: {str(e)[:100]}", list(acc.b_ids or []),
                    passwords=[acc.b_pw]), "login_id": "", "elapsed": 0.0}
            known_absent.update(res.get("absent_new") or [])
            if res.get("jobs_fetched"):
                acquired_job_ids.extend(res.get("acquired_job_ids") or [])
            if res["ok"]:
                if ledger.meta("aw_fail", ck).get("failed"):
                    ledger.set_meta("aw_fail", ck, failed=False)
                held = res.get("held", 0)
                if held and not dry_run:
                    now_ts = time.time()
                    for j in res.get("held_job_ids") or []:
                        if not ledger.meta("aw_hold_job", j).get("since"):
                            ledger.set_meta("aw_hold_job", j, since=now_ts)
                    for it in group:
                        ledger.mark_wait(it.row_id, company,
                                         f"求人がHubSpotに無い応募{held}件: 求人の取得待ち")
                    summary["held"] += held
                    print(f"  ⏸ {plog.mask_name(company)}: 求人が HubSpot にまだ無い応募 {held}件は"
                          f"作らずに、求人の取得を待ちます (最長 {HOLD_MAX_MIN:.0f}分)", flush=True)
                else:
                    for it in group:
                        ledger.mark(it.row_id, "DONE")
                    summary["done"] += len(group)
                summary["linked"] += res.get("linked", 0)
                summary["unlinked"] += res.get("unlinked", 0)
                summary["no_listing_old"] += res.get("no_listing_old", 0)
                print(f"  ✅ {plog.mask_name(company)}: 応募{len(group)}件 "
                      f"linked={res.get('linked')} unlinked={res.get('unlinked')} "
                      f"一覧に無い求人への古い応募={res.get('no_listing_old', 0)} "
                      f"dup={res.get('dup')} 求人fetch={res.get('jobs_fetched')} (login={res.get('login_id')}) "
                      f"所要{res.get('elapsed', 0):.0f}秒 (AirWork {res.get('aw_sec', 0):.0f}秒"
                      f" / 求人取得 {res.get('selfheal_sec', 0):.0f}秒"
                      f" / 順番待ち {res.get('aw_wait_sec', 0):.0f}秒)"
                      f" HubSpot={res.get('hubspot', {})}", flush=True)
                miss = res.get("missing_job_ids") or []
                if miss and not dry_run:
                    try:
                        queued = aw_urgent_queue.add(res.get("_urgent_login_id") or "", company, miss)
                    except Exception as e:  # noqa: BLE001
                        queued = []
                        print(f"  ⚠️ すぐ取りに行く待ち行列に積めません: {type(e).__name__}", flush=True)
                    if queued:
                        print(f"  → {plog.mask_name(company)}: HubSpot に無い求人 {len(queued)}件。"
                              f"求人をすぐ取りに行く待ち行列に積みました", flush=True)
                plog.detail("aw_account_ok", company=company, applicants=len(group),
                            linked=res.get("linked"), unlinked=res.get("unlinked"),
                            no_listing_old=res.get("no_listing_old", 0),
                            dup=res.get("dup"), jobs_fetched=res.get("jobs_fetched"))
            else:
                ledger.set_meta("aw_fail", ck, failed=True)
                # 失敗 → リトライ回数を数え、上限超過で Slack 報告
                atts = 0
                for it in group:
                    atts = ledger.bump(it.row_id, res["error"])
                summary["failed"] += len(group)
                if atts >= MAX_ATTEMPTS:
                    sent = _first_report_today(ledger, "aw_fail_notified", ck)
                    if sent:
                        summary["reported"] += 1
                        cause, action = alert_text.classify_aw_error(
                            res["error"], blocked_403=aw_pace.is_blocked())
                        slack_notify(dry_run=dry_run, message=alert_text.aw_failure_message(
                            company, res["error"], atts, blocked_403=aw_pace.is_blocked()),
                            rows=[report_sheet.row(
                                "エアワークの応募の取り込み失敗", "NG", company,
                                f"シート1 {it.sheet_row}行目" if it.sheet_row else "",
                                f"{cause} ({atts}回目)", action) for it in group])
                    print(f"  ❌ {plog.mask_name(company)}: {plog.redact(res['error'])} "
                          f"({atts}回→{'Slack報告' if sent else 'Slack報告は本日済み'})", flush=True)
                else:
                    print(f"  ⏳ {plog.mask_name(company)}: {plog.redact(res['error'])} "
                          f"({atts}/{MAX_ATTEMPTS}回, 次サイクル再試行)", flush=True)
                plog.detail("aw_account_failed", company=company, error=res["error"],
                            attempts=atts)
        pool.shutdown(wait=True)
        if keys:
            try:
                from scripts.job_application_sync.fetchers import aw_pace as _pace
                pace = dict(_pace.stats)
                print("[applicant_sync] AirWork 側のリクエスト内訳: "
                      + json.dumps(dict(sorted(_pace.by_kind.items(),
                                               key=lambda x: -x[1])), ensure_ascii=False),
                      flush=True)
            except Exception:  # noqa: BLE001
                pace = {}
            print(f"[applicant_sync] AW {len(keys)}社を{min(AW_PARALLEL, len(keys))}並列で"
                  f" {time.monotonic() - t_all:.0f}秒 (AirWorkへの同時アクセス"
                  f"{AW_BROWSER_PARALLEL}社まで / リクエスト={pace})", flush=True)
        # 自己修復の仕上げ: 今回求人を習得した場合、過去に取りこぼした(対象外)応募を
        # 習得した求人IDに絞ったピンポイントrelinkで即救出する。全走査+sortは
        # HubSpot検索のページング途切れで取りこぼすため、IDで直接引く(確実・軽量)。
        for jid in sorted(known_absent - absent_before):
            ledger.set_meta("aw_absent_job", jid, seen=True)
        if acquired_job_ids and not dry_run:
            try:
                relink(dry_run=False, target_job_ids=acquired_job_ids)
            except Exception as e:  # noqa: BLE001
                print(f"[自己修復relink] 失敗(次回の定期relinkで回収): "
                      f"{type(e).__name__}: {str(e)[:80]}", flush=True)
        if not dry_run:
            ledger.save()  # dry-runは台帳を汚さない
    finally:
        lock.release()
    # ---- 顧客シート転記 (2026-08-04 MVP12社) ----
    # 本線(HubSpot登録)完了後に実行。転記の失敗は本線を道連れにしない。
    # 許可リスト(CUSTOMER_SHEET_ALLOW)が空なら何もしない。
    # ★後段 (顧客シート転記と relink) は HR を含む回 (HR/BOTH) だけで走らせる (2026-10-13)。
    #   AW は専用PC (--media AW)、Actions は --media HR に分ける。両方で走らせると
    #   転記と relink が二重になる。顧客シート用のSAと許可リストは Actions の
    #   secrets にあるので Actions 側 (HR) に寄せ、AW だけの回では走らせない。
    #   AW で入った応募は、次の HR の回 (5分ごと) の転記・relink で拾われる。
    run_post = not dry_run and media_filter in ("HR", "BOTH")
    if run_post:
        try:
            try:
                from . import customer_sheet_sync as css
            except ImportError:
                # CIは `python scripts/job_application_sync/applicant_sync.py`
                # のスクリプト直実行で親パッケージが無い (2026-08-04 本番初回で検知)
                import customer_sheet_sync as css  # type: ignore
            cs = css.run_all(dry_run=False)
            summary["customer_sheet"] = {k: cs[k] for k in
                                         ("sheets", "ok", "fail", "wrote")}
            if cs.get("fail"):
                slack_notify(dry_run=dry_run, message=
                    f"⚠️ 顧客シート転記: 失敗{cs['fail']}社 "
                    f"(成功{cs['ok']}社/追記{cs['wrote']}行) "
                    f"{'; '.join(cs['errors'][:3])}",
                    rows=[report_sheet.row("顧客シート転記の失敗", "NG", "",
                                           f"シート {e.split(':', 1)[0]}",
                                           e.split(':', 1)[-1].strip(),
                                           "シートの共有 (サービスアカウントの編集権限) と"
                                           "タブ名を確認してください")
                          for e in cs["errors"]])
        except Exception as e:  # noqa: BLE001
            print(f"[customer_sheet_sync] 全体失敗(本線には影響なし): "
                  f"{type(e).__name__}: {str(e)[:100]}", flush=True)
            slack_notify(dry_run=dry_run, message=
                f"⚠️ 顧客シート転記が全体失敗: {type(e).__name__}")
    # ── 求人未特定の応募を、この回のうちに拾い直す ──────────────────
    # なぜ毎回やるか (2026-08-07 ユーザー指示):
    #   応募の取り込みは5分ごと、求人の取り込みは日3回。**同じ朝でも応募の
    #   ほうが先に走る**ため、その日に新しく掲載された求人へ来た応募は
    #   「求人が無い」状態でHubSpotに入る。
    #   実例: ある応募者の応募 07:47:32 → 求人の作成 07:51:09 (3分37秒差)。
    #   relink は日1回だったため紐付いたのは22:24で、現場は16:56に
    #   「求人票が紐づいていない」と報告していた。**約15時間、現場は
    #   紐づいていない画面を見ていた**。
    #   処理としては正しく最終的に紐付くが、現場が作業する時間帯に
    #   間に合っていなかった。設計に「現場がいつ見るか」が無かった。
    #
    # 対象は「対象外」の応募のみ(実測180件)なので毎回走らせても軽い。
    # 本線(応募の取り込み)には影響させない = 失敗しても握って続行する。
    if run_post:
        try:
            rl = relink(dry_run=False, limit=RELINK_LIMIT_PER_SYNC)
            summary["relinked"] = rl.get("relinked", 0)
            if rl.get("relinked"):
                print(f"[applicant_sync] 求人未特定だった応募を "
                      f"{rl['relinked']}件 紐付けました", flush=True)
        except Exception as e:  # noqa: BLE001
            # 本線は成功しているので落とさない。ただし黙らせない。
            print(f"[applicant_sync] relink失敗(本線には影響なし): "
                  f"{type(e).__name__}: {str(e)[:120]}", flush=True)
        # ★定期実行から外した (2026-08-09)。
        #   実測で埋まった件数が 0〜2件で、効果を実証できなかった。
        #   原因は伝播元が空なこと: 直近7日で要否が空の応募139件に対し、
        #   紐付く求人側に値があるのは0件だった(求人81件中1件のみ)。
        #   「48件埋まる」と見積もったが、あれは7日ガードを適用せずに
        #   数えた値で、ガードを入れた実装での実効値ではなかった。
        #   実績ゼロのまま5分ごとにAPIを3回叩くのは、今日さんざん問題に
        #   なった「効いていないのに動いているように見えるもの」そのもの。
        #   関数と --propagate は残してあるので、伝播元(求人側の要否既定)が
        #   埋まるようになったら戻せる。
        #   propagate_from_listing(dry_run=False)
    print(f"[applicant_sync-done] {summary}", flush=True)
    return summary


def relink_media(media: str) -> tuple:
    """応募の媒体名 → (求人を引くプロパティ, get_oubosaki_props に渡す媒体名)。

    リクロジメディアの応募は oubokyuujinmemo にリクロジ求人ID を持つので
    id_reclogi で引く (2026-10-20 ユーザー決定: リクロジは専用の求人)。
    以前の判定 ("HR"/"ハッカー" を含むか) では AirWork 扱いになり、
    id_airwork で引いて永久に紐付かなかった。
    媒体名はそのまま渡す (HRハッカーとして渡すと応募先求人URLが
    HRハッカーの URL で上書きされる)。
    """
    media = media or ""
    if media == ai.RECLOGI_MEDIA:
        return "id_reclogi", ai.RECLOGI_MEDIA
    if "HR" in media or "ハッカー" in media:
        return "id_hrhakkaa", "HRハッカー"
    return "id_airwork", "AirWork"


def relink(dry_run: bool = False, limit: int = 1000,
           target_job_ids: Optional[list] = None) -> dict:
    """再紐付けスイープ (順序問題の恒久解決).

    「求人が登録される前に来た応募」は対象外で記録される(dedupで残る)。
    その後 求人巡回が LISTING を作れば、本スイープが oubokyuujinmemo(媒体求人ID)で
    LISTINGを引いて Association(typeId=5) を張り、対象外→未転記 に解除する。
    → 求人と応募の到着順序に依存せず、必ず後から紐付く。求人巡回の後に定期実行。

    target_job_ids: 指定時はピンポイント救出(自己修復用)。習得したばかりの求人IDに
    絞って対象外を直接検索する。全走査+sortはHubSpot検索のページング途切れ
    (実測 checked=100/400 で停止)で取りこぼすため、IDで直接引くのが確実。
    """
    import re as _re
    token = os.environ.get("HUBSPOT_ACCESS_TOKEN", "")
    H = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    cli = ai.RealHubSpotClient(token)

    # 1) 対象外APPOINTMENTを収集して (appt_id, jid, 引くプロパティ, 応募日, 媒体) を作る
    targets = []  # [(appt_id, jid, prop, apply_date, media)]
    checked = 0

    def _collect(o) -> None:
        nonlocal checked
        checked += 1
        p = o.get("properties") or {}
        jid = (p.get("oubokyuujinmemo") or "").strip()
        if not jid:  # 旧backlogは bikou_hiaringu から抽出
            m = _re.search(r"媒体求人ID=(\S+)", p.get("bikou_hiaringu") or "")
            jid = m.group(1) if m else ""
        if not jid:
            return
        prop, media = relink_media(p.get("oubobaitaimei") or "")
        targets.append((o["id"], jid, prop,
                        str(p.get("yingmuri") or "")[:10], media))

    # yingmuri(応募日) は「古い応募に一次対応を付けない」ガードに使う (2026-08-07)
    _PROPS = ["oubokyuujinmemo", "oubobaitaimei", "bikou_hiaringu", "yingmuri"]
    if target_job_ids:
        ids = sorted({str(j).strip() for j in target_job_ids if str(j).strip()})
        # (a) oubokyuujinmemo に求人IDを持つ対象外 (IN でバッチ検索)
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            r = _http.post(
                "https://api.hubapi.com/crm/v3/objects/0-421/search",
                headers=H, json={"filterGroups": [{"filters": [
                    {"propertyName": "kokyakushiitotenkijoukyou",
                     "operator": "EQ", "value": "対象外"},
                    {"propertyName": "oubokyuujinmemo",
                     "operator": "IN", "values": chunk}]}],
                    "properties": _PROPS, "limit": 200}, timeout=30).json()
            for o in r.get("results", []):
                _collect(o)
        # (b) 旧backlog(oubokyuujinmemo空, bikou_hiaringuにID記載)はトークン検索で補完
        for jid in ids:
            r = _http.post(
                "https://api.hubapi.com/crm/v3/objects/0-421/search",
                headers=H, json={"filterGroups": [{"filters": [
                    {"propertyName": "kokyakushiitotenkijoukyou",
                     "operator": "EQ", "value": "対象外"},
                    {"propertyName": "oubokyuujinmemo",
                     "operator": "NOT_HAS_PROPERTY"},
                    {"propertyName": "bikou_hiaringu",
                     "operator": "CONTAINS_TOKEN", "value": jid}]}],
                    "properties": _PROPS, "limit": 100}, timeout=30).json()
            for o in r.get("results", []):
                _collect(o)
    else:
        after = None
        while checked < limit:
            body = {"filterGroups": [{"filters": [
                {"propertyName": "kokyakushiitotenkijoukyou",
                 "operator": "EQ", "value": "対象外"}]}],
                # 新しい順スキャン(2026-07-23): 求人を習得したばかりの新鮮な応募ほど
                # 紐付く可能性が高い。※sort付きはページングが途切れる癖あり(実測)。
                # 確実な救出は target_job_ids のピンポイントモードを使う。
                "sorts": [{"propertyName": "hs_createdate",
                           "direction": "DESCENDING"}],
                "properties": _PROPS, "limit": 100}
            if after:
                body["after"] = after
            r = _http.post(
                "https://api.hubapi.com/crm/v3/objects/0-421/search",
                headers=H, json=body, timeout=30).json()
            for o in r.get("results", []):
                _collect(o)
            after = r.get("paging", {}).get("next", {}).get("after")
            if not after:
                break

    # 2) 求人IDを媒体別に集約し、LISTINGをバッチ IN検索 (100件/req) して map化
    #    値=(listing_id, 一次対応フラグ)。曖昧(複数一致)は None。
    def _listing_map(job_ids, prop):
        m = {}
        ids = sorted(set(job_ids))
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            r = _http.post(
                "https://api.hubapi.com/crm/v3/objects/0-420/search",
                headers=H, json={"filterGroups": [{"filters": [
                    {"propertyName": prop, "operator": "IN", "values": chunk}]}],
                    "properties": [prop, "ichijitaiounoumu_deforuto",
                                   "hubspot_owner_id"],
                    "limit": 200}, timeout=30).json()
            for o in r.get("results", []):
                p = o.get("properties") or {}
                v = p.get(prop)
                if not v:
                    continue
                m[v] = None if v in m else (
                    o["id"], p.get("ichijitaiounoumu_deforuto"),
                    p.get("hubspot_owner_id"))  # 2件目=曖昧
        return m
    maps = {prop: _listing_map([j for _, j, pr, _d, _m in targets if pr == prop], prop)
            for prop in sorted({pr for _, _j, pr, _d, _m in targets})}

    # 3) 突合できた対象外だけ Association + 対象外解除 + 一次対応引き継ぎ
    relinked = still = ambiguous = 0
    note_copied = 0
    for appt_id, jid, prop, apply_date, media in targets:
        hit = maps[prop].get(jid, "__miss__")
        if hit == "__miss__":
            still += 1
            continue
        if hit is None:            # 曖昧(複数LISTING)は§24で紐付けない
            ambiguous += 1
            continue
        lid, ichijitaiou, _l_owner = hit
        if not dry_run:
            cli.associate_appointment_to_listing(appt_id, lid)
            props = {"kokyakushiitotenkijoukyou": "未転記"}
            if ichijitaiou in ("必要", "不要"):
                props["ichijitaiounoumu"] = ichijitaiou   # 求人→応募 引き継ぎ
            # ★古い応募には要否を付けない (作成時と同じガード)。
            #   このスイープの対象は「求人未特定だった応募」で、CSV一括取込で
            #   入った過去分が大量に含まれる。ここを塞がないと、求人を習得した
            #   瞬間に何ヶ月も前の応募が「必要」でBPOの未対応キューへ流れ込む。
            ai.strip_ichijitaiou_if_stale(props, apply_date)
            # 担当者: 作成時と同じ applicant_owner_id (2026-11-12)。HR は取引のコンサル担当、
            # AirWork は取引の担当者。他媒体は従来どおり求人から継承
            own = (ai.applicant_owner_id(cli, lid, media)
                   if media in (ai.HR_MEDIA, ai.AW_MEDIA) else _l_owner)
            if own:
                props["hubspot_owner_id"] = own
            # 応募先求人情報11項目も引き継ぐ (AWのlogin_idは対象外appt側に無いため
            # LISTING直読み+HR関連付けのみ。best-effort)
            try:
                props.update(cli.get_oubosaki_props(lid, media, "", jid))
            except Exception:  # noqa: BLE001
                pass
            _http.patch(
                f"https://api.hubapi.com/crm/v3/objects/0-421/{appt_id}",
                headers=H, json={"properties": props}, timeout=20)
            # ②求人のピン留め暗黙知Noteを応募へ複製 (一次対応コーラー用, best-effort)
            if cli.copy_listing_note(lid, appt_id):
                note_copied += 1
        relinked += 1
    summary = {"checked": checked, "relinked": relinked,
               "still_unlinked": still, "ambiguous": ambiguous,
               "note_copied": note_copied}
    if relinked and not dry_run:
        slack_notify(f"🔗 再紐付けスイープ: {relinked}件の対象外応募を求人に紐付け "
                     f"(確認{checked}件/未紐付け{still}/曖昧{ambiguous}/"
                     f"暗黙知Note複製{note_copied})")
    print(f"[relink] {summary}", flush=True)
    return summary


# 求人→応募 の継承項目を後から埋めるスイープの対象日数と1run上限
PROPAGATE_DAYS = int(os.environ.get("JAS_PROPAGATE_DAYS", "14"))
PROPAGATE_LIMIT = int(os.environ.get("JAS_PROPAGATE_LIMIT", "300"))


def _propagate_props(appt: dict, listings: list, deal_owner: Optional[str] = None,
                     listing_fallback: bool = False) -> dict:
    """応募へ書き込むべき継承項目だけを返す純関数（テスト対象）。

    不変条件:
      - 応募側に既に値があるなら**触らない**(人が入れた値を上書きしない)
      - 求人側が空なら何もしない
      - 一次対応の要否は作成時と同じ7日ガードを通す(古い応募をキューに積まない)
    """
    props: dict = {}
    if not (appt.get("ichijitaiounoumu") or "").strip():
        v = next((x.get("ichijitaiounoumu_deforuto") for x in listings
                  if (x.get("ichijitaiounoumu_deforuto") or "").strip()), None)
        if v in ("必要", "不要"):
            props["ichijitaiounoumu"] = v
            ai.strip_ichijitaiou_if_stale(
                props, str(appt.get("yingmuri") or "")[:10])
    # 担当者は呼び出し側が取引から読んで渡す (2026-11-12 ユーザー指示)。
    # listing_fallback=True (HR・他媒体) なら、決まらないとき従来どおり求人の Owner
    if not (appt.get("hubspot_owner_id") or "").strip():
        w = deal_owner
        if not w and listing_fallback:
            w = next((x.get("hubspot_owner_id") for x in listings
                      if (x.get("hubspot_owner_id") or "").strip()), None)
        if w:
            props["hubspot_owner_id"] = w
    return props


def propagate_from_listing(dry_run: bool = False, days: int = 0,
                           limit: int = 0) -> dict:
    """既に求人へ紐付いている応募の、継承項目の空欄を後から埋める。

    ★なぜ要るか (2026-08-08 実測)
      継承(一次対応の要否・担当者)は**応募の作成時にしか入らない**。
      応募が先に入り、あとから求人側(LISTING)に値が入っても応募へは伝播しない。
      relink() は kokyakushiitotenkijoukyou=="対象外" の応募しか拾わないため、
      既に紐付いている応募は永久に空のままだった。

      実測 (応募日 2026-08-02以降 652件):
        一次対応の要否が空 179件 → うち **48件** は求人側に値がある
        担当者が空        151件 → うち **15件** は求人側に値がある
      残り(131/136件)は求人側も空で、これは取引側の入力マター(別問題)。

    安全側の設計:
      - **既に値がある応募には触らない**(人が入れた値を上書きしない)
      - 求人側が空なら何もしない
      - 一次対応の要否は古い応募に付けない(作成時と同じ7日ガードを通す)
      - 対象は直近 days 日の応募だけ(過去分は遡らない)
    """
    days = days or PROPAGATE_DAYS
    limit = limit or PROPAGATE_LIMIT
    token = os.environ.get("HUBSPOT_ACCESS_TOKEN", "")
    H = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    B = "https://api.hubapi.com"
    from datetime import date as _date, timedelta as _td, timezone as _tz
    since = _date.today() - _td(days=days)
    since_ms = str(int(datetime(since.year, since.month, since.day,
                                tzinfo=_tz.utc).timestamp() * 1000))
    def _post(url, body):
        r = requests.post(url, headers=H, json=body, timeout=30)
        return r.json() if r.status_code in (200, 207) else {}
    # 1) 直近の応募で「要否が空」または「担当者が空」のものを集める
    #    filterGroups は OR。yingmuri の範囲は各群に入れる(群内はAND)。
    common = [{"propertyName": "yingmuri", "operator": "GTE", "value": since_ms}]
    body = {"filterGroups": [
        {"filters": common + [{"propertyName": "ichijitaiounoumu",
                               "operator": "NOT_HAS_PROPERTY"}]},
        {"filters": common + [{"propertyName": "hubspot_owner_id",
                               "operator": "NOT_HAS_PROPERTY"}]}],
        "properties": ["ichijitaiounoumu", "hubspot_owner_id", "yingmuri",
                       "oubobaitaimei"],
        "limit": 100}
    targets, after = [], None
    while len(targets) < limit:
        if after:
            body["after"] = after
        r = _post(f"{B}/crm/v3/objects/0-421/search", body)
        targets += r.get("results", [])
        after = (r.get("paging") or {}).get("next", {}).get("after")
        if not after:
            break
    targets = targets[:limit]
    if not targets:
        return {"checked": 0, "filled_ichijitaiou": 0, "filled_owner": 0}
    # 2) 紐付く求人と、その継承元の値
    a = _post(f"{B}/crm/v4/associations/0-421/0-420/batch/read",
              {"inputs": [{"id": o["id"]} for o in targets]})
    assoc = {str(x["from"]["id"]): [str(t["toObjectId"]) for t in (x.get("to") or [])]
             for x in a.get("results", [])}
    lids = sorted({x for v in assoc.values() for x in v})
    lp: dict = {}
    for i in range(0, len(lids), 100):
        d = _post(f"{B}/crm/v3/objects/0-420/batch/read",
                  {"properties": ["ichijitaiounoumu_deforuto", "hubspot_owner_id"],
                   "inputs": [{"id": x} for x in lids[i:i + 100]]})
        for res in d.get("results", []):
            lp[str(res["id"])] = res.get("properties", {})
    # 3) 空いている項目だけ埋める。担当者は作成時と同じ applicant_owner_id
    #    (HR は取引のコンサル担当で求人が1件に決まるときだけ、AirWork は取引の担当者)
    cli = ai.RealHubSpotClient(token)
    n_i = n_o = 0
    for o in targets:
        p = o.get("properties") or {}
        my_lids = assoc.get(o["id"]) or []
        L = [lp.get(x, {}) for x in my_lids]
        media = p.get("oubobaitaimei") or ""
        d_owner = None
        if not (p.get("hubspot_owner_id") or "").strip():
            if media == ai.AW_MEDIA:
                d_owner = next((w for w in (cli.get_deal_owner(x, media, "") for x in my_lids)
                                if w), None)
            elif media == ai.HR_MEDIA and len(my_lids) == 1:
                d_owner = ai.applicant_owner_id(cli, my_lids[0], media)
        props = _propagate_props(p, L, d_owner,
                                 listing_fallback=(media != ai.AW_MEDIA))
        if not props:
            continue
        if "ichijitaiounoumu" in props:
            n_i += 1
        if "hubspot_owner_id" in props:
            n_o += 1
        if not dry_run:
            requests.patch(f"{B}/crm/v3/objects/0-421/{o['id']}",
                           headers=H, json={"properties": props}, timeout=20)
    out = {"checked": len(targets), "filled_ichijitaiou": n_i,
           "filled_owner": n_o}
    print(f"[propagate] {out}", flush=True)
    return out


def reconcile(dry_run: bool = False) -> dict:
    """照合スイープ (放置ゼロの最後の砦, 日次想定).

    台帳とqueueを突合し「詰まった項目」を検出してSlack報告する:
      - FAILED で試行上限に達した項目 (自動回復せず放置になりかけ)
      - 長期 NEW のまま処理されていない項目 (queueにあるが未着手)
    黙って宙に浮く項目をゼロにするための人手トリガー。
    """
    ledger = Ledger()
    stuck_failed = [rid for rid, e in ledger.data.items()
                    if e.get("status") == "FAILED"
                    and e.get("attempts", 0) >= MAX_ATTEMPTS]
    try:
        items = aq.read_new_items()
    except Exception as e:  # noqa: BLE001
        slack_notify(f"⚠️ 照合スイープ: queue読取失敗 {e}", dry_run)
        return {"error": str(e)}
    # queueにあるが台帳で未DONE/未FAILEDのまま溜まっている件数
    pending = [it for it in items if ledger.status(it.row_id) in ("NEW",)]
    report = {"stuck_failed": len(stuck_failed), "pending_new": len(pending)}
    if stuck_failed or len(pending) > 200:
        slack_notify(
            f"🔎 照合スイープ: 要確認 — リトライ上限失敗={len(stuck_failed)}件 / "
            f"未処理NEW滞留={len(pending)}件 (放置ゼロ点検)", dry_run,
            rows=[report_sheet.row(
                "照合スイープ", "NG", "", f"台帳 {rid[:16]}",
                f"{ledger.data[rid].get('attempts', 0)}回失敗 "
                f"(最後 {str(ledger.data[rid].get('updated', ''))[:16]}): "
                f"{ledger.data[rid].get('last_error', '')}",
                "理由を見て直すか、直せない応募なら台帳から外してください")
                for rid in stuck_failed])
    print(f"[reconcile] {report}", flush=True)
    return report


def _parse_args(argv=None):
    p = argparse.ArgumentParser(description="応募連携 本線 runner")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    g.add_argument("--actual", dest="dry_run", action="store_false")
    p.add_argument("--limit-accounts", type=int, default=None)
    p.add_argument("--media", choices=["AW", "HR", "BOTH"], default="BOTH")
    p.add_argument("--hr-date-from", default="")
    p.add_argument("--hr-date-to", default="")
    p.add_argument("--reconcile", action="store_true",
                   help="照合スイープ(日次): 詰まった項目を検出しSlack報告")
    p.add_argument("--relink", action="store_true",
                   help="再紐付けスイープ: 対象外応募を後から出来た求人に紐付け")
    p.add_argument("--propagate", action="store_true",
                   help="継承スイープ: 求人側の一次対応要否/担当者を応募の空欄へ伝播")
    p.add_argument("--source", choices=["queue", "sheet1"], default="queue",
                   help="応募の入力元。sheet1=GAS queue座礁を迂回しシート1を直読み")
    p.add_argument("--hr-cutoff", default="",
                   help="シート1直読み時、この日付(YYYY-MM-DD)以降の応募のみ処理")
    return p.parse_args(argv)


def _main() -> None:
    a = _parse_args()
    if a.relink:
        relink(dry_run=a.dry_run)
        return
    if a.propagate:
        propagate_from_listing(dry_run=a.dry_run)
        return
    if a.reconcile:
        reconcile(dry_run=a.dry_run)
        return
    run(dry_run=a.dry_run, limit_accounts=a.limit_accounts,
        media_filter=a.media, hr_date_from=a.hr_date_from,
        hr_date_to=a.hr_date_to, source=a.source, hr_cutoff_iso=a.hr_cutoff)


if __name__ == "__main__":
    try:
        _main()
    finally:
        plog.flush()
