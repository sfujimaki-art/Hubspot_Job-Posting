"""AirWork の有料広告実績 (週次) を HubSpot の LISTING (0-420) に書き込む.

入力: fetchers/aw_billing_fetcher.py が保存した ZIP
      <dir>/<週の月曜 YYYY-MM-DD>/billing_<ハッシュ>_<週>.zip
      (中の sponsor_*.csv = 有料分。all_ / organic_ は使わない)
      ハッシュ → ログインID は <dir>/billing_manifest.json で引く。

同一求人の判定: (airwork_account_login_id, id_airwork) の **両方** が一致すること。
  CSV の「参照番号」= id_airwork。別アカウントの同じ id には絶対に書かない。
  求人名では突合しない。HRハッカーの LISTING とは結び付けない (id_airwork だけが対象)。

CSV は 求人 × 期間全体 の 1 行 (日次ではない)。週ごとに (口座, 参照番号, 週) で合算する。

書き込むプロパティ (HubSpot に先に作ってある前提。このスクリプトは作らない):
  airwork_weekly_perf                       JSON (indeed_weekly_perf と同形、source=airwork)
  airwork_cost_last4w, airwork_applications_last4w, airwork_cpa_last4w (応募0なら空),
  airwork_cost_last_week, airwork_last_week_start, airwork_cost_total
「直近4週」= その LISTING の最新の取込週を含む 4 週。

★有料広告が無かった週は 0 を書く (2026-10-19、ユーザー指示)。
  受け取りが済んだ週 (ZIP がある週 + aw_billing_empty.json の「その週は実績なし」) について、
  その口座の公開中の求人で有料分の行が無いものに、費用 0・応募 0 の行を足す。
  空欄 = まだ取れていない、0 = 取れていて有料広告は無かった、と見分けられるようにする。
  取れていた実績の行を 0 で上書きはしない。求人を作る前の週には足さない。

★schema_version 2 (2026-12-03、HR_HR docs/job-copy/media-performance-expansion-2026-12-02.md 4.1・4.3・4.5):
  --schema 2 (または環境変数 AW_BILLING_SCHEMA=2) のときだけ。既定は今の 1。
  ZIP の all・sponsor・organic の 3 つを読み、行の上の数 = all (合計、basis "total")、
  sponsored = sponsor、organic = organic (課金は 0)。応募開始数も残す。
  sponsor + organic = all にならない求人は、その求人ごと書かずに数える。
  ★HR_HR の画面・サーバーが v2 を読めるようになる (段1) まで 2 で書かない (課金の表示が消える)。
  要約の新しい2項目 (airwork_apply_starts_last4w・airwork_organic_applications_last4w) は
  --new-summary のときだけ書く (HubSpot に項目を作ってから)。

既定は dry-run (書かない)。--apply で書く。出力は件数のみ (名前は出さない)。

  HUBSPOT_ACCESS_TOKEN=... python scripts/job_application_sync/airwork_billing_import.py --limit 3
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime
import io
import json
import os
import re
import sys
import time
import zipfile
from pathlib import Path

HUBSPOT = "https://api.hubapi.com"
LISTINGS = "0-420"
PERF = "airwork_weekly_perf"
SUMMARY = ["airwork_cost_last4w", "airwork_applications_last4w", "airwork_cpa_last4w",
           "airwork_cost_last_week", "airwork_last_week_start", "airwork_cost_total"]
PROP_REF = "id_airwork"
PROP_LOGIN = "airwork_account_login_id"
PROP_START = "koukai_kaishi_nichiji"      # 掲載開始日 (ZIP の初回掲載日時。2026-12-04)
FIRST_POSTED_COL = "初回掲載日時"
READ_PROPERTIES = [PROP_REF, PROP_LOGIN, PERF, PROP_START] + SUMMARY
PROP_STATUS = "kyuujin_status"
OPEN_STATUS = "公開中"
DEFAULT_EMPTY_FILE = str(Path(__file__).resolve().parents[2] / "data" / "job_application_sync"
                         / "aw_billing_empty.json")
DEFAULT_DIR = str(Path.home() / "airwork-exports" / "billing")
MANIFEST_NAME = "billing_manifest.json"
HUBSPOT_INTERVAL = 0.5
BATCH = 100

DATE_RE = re.compile(r"(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})")


# ---- CSV parsing -------------------------------------------------------------------------------

def parse_number(text):
    """'' / '-' -> None; '50018.0' -> 50018; '¥1,234' -> 1234; '0.0684' -> 0.0684."""
    value = (text or "").strip().replace("¥", "").replace("￥", "").replace(",", "")
    if value in ("", "-"):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return int(number) if number == int(number) else number


def add_known(a, b):
    """None は欠損。両方欠損のときだけ None。"""
    if a is None:
        return b
    if b is None:
        return a
    return a + b


def parse_period(text):
    """'2025/05/05 - 2025/05/11' 等 -> (start_iso, end_iso) / 読めなければ None."""
    found = DATE_RE.findall(text or "")
    if len(found) < 2:
        return None
    try:
        a = datetime.date(*map(int, found[0]))
        b = datetime.date(*map(int, found[1]))
    except ValueError:
        return None
    if a > b:
        return None
    return a.isoformat(), b.isoformat()


def read_sponsor_csv(text, fallback_week):
    """sponsor CSV の本文 -> {(ref, period_start): row}. 同じ参照番号・週の行は合算.

    fallback_week: (start_iso, end_iso)。「抽出期間」が読めない行に使う。
    """
    totals = {}
    for row in csv.DictReader(io.StringIO(text)):
        ref = (row.get("参照番号") or "").strip()
        if not ref:
            continue
        period = parse_period(row.get("抽出期間")) or fallback_week
        if period is None:
            continue
        item = totals.setdefault((ref, period[0]), {
            "period_start": period[0], "period_end": period[1],
            "impressions": None, "clicks": None, "cost_yen": None, "applications": None})
        item["impressions"] = add_known(item["impressions"], parse_number(row.get("表示回数")))
        item["clicks"] = add_known(item["clicks"], parse_number(row.get("クリック数")))
        item["cost_yen"] = add_known(item["cost_yen"], parse_number(row.get("利用金額")))
        item["applications"] = add_known(item["applications"], parse_number(row.get("応募数")))
    return totals


def sponsor_text_from_zip(path):
    """ZIP から sponsor_*.csv の本文 (UTF-8 BOM 除去済み) を返す。無ければ None."""
    with zipfile.ZipFile(str(path)) as z:
        for name in z.namelist():
            base = name.rsplit("/", 1)[-1].lower()
            if base.startswith("sponsor_") and base.endswith(".csv"):
                return z.read(name).decode("utf-8-sig")
    return None


# ---- schema_version 2: all / sponsor / organic ---------------------------------------------------

V2_FIELDS = (("impressions", "表示回数"), ("clicks", "クリック数"), ("apply_starts", "応募開始数"),
             ("applications", "応募数"), ("cost_yen", "利用金額"))
V2_KINDS = ("all", "sponsor", "organic")
NEW_SUMMARY = ["airwork_apply_starts_last4w", "airwork_organic_applications_last4w"]


def texts_from_zip(path):
    """ZIP -> {"all"|"sponsor"|"organic": CSV 本文}。無い種類は入らない。"""
    out = {}
    with zipfile.ZipFile(str(path)) as z:
        for name in z.namelist():
            base = name.rsplit("/", 1)[-1].lower()
            kind = base.split("_", 1)[0]
            if kind in V2_KINDS and base.endswith(".csv"):
                out[kind] = z.read(name).decode("utf-8-sig")
    return out


def read_counts_csv(text, fallback_week):
    """CSV 本文 -> {(ref, period_start): {"period_end", 5つの数}}。同じ参照番号・週は合算。"""
    totals = {}
    for row in csv.DictReader(io.StringIO(text)):
        ref = (row.get("参照番号") or "").strip()
        if not ref:
            continue
        period = parse_period(row.get("抽出期間")) or fallback_week
        if period is None:
            continue
        item = totals.setdefault((ref, period[0]), dict(
            {"period_end": period[1]}, **{k: None for k, _ in V2_FIELDS}))
        for key, col in V2_FIELDS:
            item[key] = add_known(item[key], parse_number(row.get(col)))
    return totals


def _five(item, cost_zero=False):
    d = {k: (item or {}).get(k) for k, _ in V2_FIELDS}
    if cost_zero:
        d["cost_yen"] = 0     # 無料 (organic) の課金は 0 円 (依頼書 4.5)。CSV に額があれば合計の確認で外れる
    return d


def build_v2_row(start, end, total, sponsor, organic):
    """3 つの CSV の数 -> v2 の行。合計が合わなければ None。

    sponsor / organic の行が無いのは、ZIP は読めていてその種類の実績が無い = 0。
    """
    s = _five(sponsor) if sponsor else {k: 0 for k, _ in V2_FIELDS}
    o = _five(organic, cost_zero=True) if organic else {k: 0 for k, _ in V2_FIELDS}
    t = _five(total)
    for key, _ in V2_FIELDS:
        if round((t[key] or 0) - (s[key] or 0) - (o[key] or 0), 6) != 0:
            return None
    paid = (s["impressions"] or 0) > 0 or (s["cost_yen"] or 0) > 0
    return {"period_start": start, "period_end": end, **t,
            "sponsored": s, "organic": o, "no_paid_ads": not paid}


def zero_row_v2(week_start):
    start, end = week_from_dirname(week_start)
    zero = {k: 0 for k, _ in V2_FIELDS}
    return {"period_start": start, "period_end": end, **zero,
            "sponsored": dict(zero), "organic": dict(zero), "no_paid_ads": True}


def upgrade_row(row):
    """v1 の行 -> v2 の形。v2 の行はそのまま。

    v1 は有料 (sponsor CSV) の数だけなので、上の数を sponsored に移し、上の数 (合計) と
    organic は null にする (2026-12-04 ユーザー指示)。応募開始数は v1 に無いので null。
    ただし課金だけは上にも入れる (無料の課金は 0 円なので 合計 = 有料。HR_HR は上の cost_yen
    だけを読む。2026-12-07 HR_HR 担当からの依頼)。
    すでに v2 で、上の課金が null・organic が null (この関数で作り直した週) なら課金を埋める。
    その週の ZIP を読み直せる場合は、merge_rows で ZIP から作った行に置き換わる。
    """
    if "apply_starts" in row:
        sp = row.get("sponsored") or {}
        if row.get("cost_yen") is None and row.get("organic") is None and sp.get("cost_yen") is not None:
            return dict(row, cost_yen=sp["cost_yen"])
        return row
    out = {k: row.get(k) for k in ("period_start", "period_end")}
    out.update({k: None for k, _ in V2_FIELDS})
    out["cost_yen"] = row.get("cost_yen")
    out["sponsored"] = {k: row.get(k) for k, _ in V2_FIELDS}   # apply_starts は None
    out["organic"] = None
    if "no_paid_ads" in row:
        out["no_paid_ads"] = row["no_paid_ads"]
    return out


def row_cost(row):
    """週の課金。合計が null (v1 から作り直した週) なら sponsored の課金 (無料の分は 0 円なので同じ)。"""
    if row.get("cost_yen") is not None:
        return row["cost_yen"]
    return (row.get("sponsored") or {}).get("cost_yen") or 0


def week_from_dirname(name):
    try:
        start = datetime.date.fromisoformat(name)
    except ValueError:
        return None
    return start.isoformat(), (start + datetime.timedelta(days=6)).isoformat()


PROD_FIRST_WEEK = "2026-10-05"   # 本番の置き場で取り込む最も古い週 (2026-12-07)


def _is_prod_dir(directory):
    try:
        return Path(directory).resolve() == Path(DEFAULT_DIR).resolve()
    except OSError:
        return False


def _drop_old_weeks(data):
    """本番の置き場に入り込んだ 10/05 より前の週 (過去分の作成のファイル) を取り込まない。"""
    dropped = 0
    for key in list(data):
        for start in [s for s in data[key] if s < PROD_FIRST_WEEK]:
            del data[key][start]
            dropped += 1
        if not data[key]:
            del data[key]
    return dropped


def _drop_weeks_from(data, cutoff):
    """cutoff の週とそれより新しい週を取り込まない (過去分の置き場から古い週だけ入れるとき。2026-12-08)。"""
    dropped = 0
    for key in list(data):
        for start in [s for s in data[key] if s >= cutoff]:
            del data[key][start]
            dropped += 1
        if not data[key]:
            del data[key]
    return dropped


def first_posted_all(directory, extra_dirs=()):
    """first_posted を複数の置き場で合わせ、いちばん早い日を返す (2026-12-08)。

    本番の置き場と過去分の置き場で初回掲載日がずれる求人を、遅い日で上書きしないため。
    """
    out = first_posted(directory)
    for extra in extra_dirs or ():
        if not extra or not Path(extra).is_dir():
            continue
        for key, day in first_posted(extra).items():
            if key not in out or day < out[key]:
                out[key] = day
    return out


def extra_first_dirs_from_env():
    raw = os.environ.get("AW_FIRST_POSTED_EXTRA_DIRS", "")
    return [os.path.expanduser(p.strip()) for p in raw.split(os.pathsep) if p.strip()]


def load_dir(directory, schema=1):
    """-> ({(login_id, ref): {period_start: row}}, stats).

    ログインIDは manifest で引く。引けない ZIP は unknown_account に数えて飛ばす。
    利用金額も表示回数も 0 / 欠損の週は残さない (インプレッションが無い = 配信実績なし)。
    schema=2: all・sponsor・organic を読む。合計が合わない (口座, 参照番号) は
      stats["sum_mismatch_keys"] に入れ、呼び出し側が書かない。
    """
    if schema == 2:
        return _load_dir_v2(directory)
    root = Path(directory)
    try:
        manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        manifest = {}
    stats = collections.Counter()
    out = {}
    for week_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        week = week_from_dirname(week_dir.name)
        if week is None:
            continue
        for zpath in sorted(week_dir.glob("billing_*.zip")):
            m = re.match(r"^billing_([0-9a-f]{8})_", zpath.name)
            login = manifest.get(m.group(1)) if m else None
            if not login:
                stats["unknown_account"] += 1
                continue
            stats["files"] += 1
            try:
                text = sponsor_text_from_zip(zpath)
            except zipfile.BadZipFile:
                stats["bad_zip"] += 1
                continue
            if text is None:
                stats["no_sponsor_csv"] += 1
                continue
            for (ref, start), item in read_sponsor_csv(text, week).items():
                if not ((item["impressions"] or 0) > 0 or (item["cost_yen"] or 0) > 0):
                    continue
                out.setdefault((login, ref), {})[start] = item
    return out, stats


def _load_dir_v2(directory):
    root = Path(directory)
    try:
        manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        manifest = {}
    stats = collections.Counter()
    bad_keys = set()
    out = {}
    for week_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        week = week_from_dirname(week_dir.name)
        if week is None:
            continue
        for zpath in sorted(week_dir.glob("billing_*.zip")):
            m = re.match(r"^billing_([0-9a-f]{8})_", zpath.name)
            login = manifest.get(m.group(1)) if m else None
            if not login:
                stats["unknown_account"] += 1
                continue
            stats["files"] += 1
            try:
                texts = texts_from_zip(zpath)
            except zipfile.BadZipFile:
                stats["bad_zip"] += 1
                continue
            if set(texts) != set(V2_KINDS):
                stats["missing_csv_kind"] += 1
                continue
            parts = {k: read_counts_csv(texts[k], week) for k in V2_KINDS}
            for ref, start in sorted(set().union(*parts.values())):
                total = parts["all"].get((ref, start))
                row = build_v2_row(start, (total or {}).get("period_end") or week_from_dirname(start)[1],
                                   total, parts["sponsor"].get((ref, start)),
                                   parts["organic"].get((ref, start))) if total else None
                if row is None:
                    stats["sum_mismatch_rows"] += 1
                    bad_keys.add((login, ref))
                    continue
                if not ((row["impressions"] or 0) > 0 or (row["cost_yen"] or 0) > 0):
                    continue
                out.setdefault((login, ref), {})[start] = row
    stats["sum_mismatch_keys"] = len(bad_keys)
    for key in bad_keys:
        out.pop(key, None)
    return out, stats, bad_keys


def _collected(directory):
    weeks = collected_weeks(directory)
    if _is_prod_dir(directory):
        weeks = {k: {w for w in v if w >= PROD_FIRST_WEEK} for k, v in weeks.items()}
    return weeks


def collected_weeks(directory):
    """{login_id: {週の月曜 ISO}}: 受け取りが済んだ週 (ログインIDの分かる ZIP がある週)。"""
    root = Path(directory)
    try:
        manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        manifest = {}
    out = {}
    if not root.exists():
        return out
    for week_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        week = week_from_dirname(week_dir.name)
        if week is None:
            continue
        for zpath in week_dir.glob("billing_*.zip"):
            m = re.match(r"^billing_([0-9a-f]{8})_", zpath.name)
            login = manifest.get(m.group(1)) if m else None
            if login:
                out.setdefault(login, set()).add(week[0])
    return out


def load_empty_weeks(path):
    """aw_billing_empty.json -> {login_id: {週の月曜 ISO}} (「その週は実績なし」と分かった週)。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for login, weeks in (data or {}).items():
        for w in weeks or []:
            if week_from_dirname(str(w)):
                out.setdefault(login, set()).add(str(w))
    return out


def zero_row(week_start):
    start, end = week_from_dirname(week_start)
    return {"period_start": start, "period_end": end, "impressions": 0, "clicks": 0,
            "cost_yen": 0, "applications": 0, "no_paid_ads": True}


# ---- merge and summary -------------------------------------------------------------------------

def parse_existing(raw):
    if not raw or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        return None
    return data


def merge_rows(existing, new_rows):
    """同じ週は新しい行で置き換え。週の昇順で返す。"""
    by_week = {}
    for row in (existing or {}).get("rows", []):
        if isinstance(row, dict) and isinstance(row.get("period_start"), str):
            by_week[row["period_start"]] = row
    for row in new_rows:
        by_week[row["period_start"]] = row
    return [by_week[key] for key in sorted(by_week)]


def build_collection(ref, rows, captured_at, existing, schema=1):
    """変化が無いときは captured_at を据え置く (再取込で書き込みを発生させない)。"""
    if (existing and existing.get("rows") == rows and existing.get("job_id") == ref
            and existing.get("schema_version") == schema):
        captured_at = existing.get("captured_at", captured_at)
    if schema == 2:
        return {"schema_version": 2, "source": "airwork", "job_id": ref,
                "captured_at": captured_at, "basis": "total", "rows": rows}
    return {"schema_version": 1, "source": "airwork", "job_id": ref,
            "captured_at": captured_at, "rows": rows}


def summarize(rows, new_summary=False):
    """人が読む要約。cpa は応募 0 のとき ''。new_summary で v2 の2項目も足す。"""
    if not rows:
        return None
    latest = max(row["period_start"] for row in rows)
    cutoff = (datetime.date.fromisoformat(latest) - datetime.timedelta(days=21)).isoformat()
    last4 = [row for row in rows if row["period_start"] >= cutoff]
    cost4 = sum(row_cost(row) for row in last4)
    apps4 = sum(row.get("applications") or 0 for row in last4)
    last = next(row for row in rows if row["period_start"] == latest)
    return {
        "airwork_cost_last4w": cost4,
        "airwork_applications_last4w": apps4,
        "airwork_cpa_last4w": round(cost4 / apps4) if apps4 > 0 else "",
        "airwork_cost_last_week": row_cost(last),
        "airwork_last_week_start": latest,
        "airwork_cost_total": sum(row_cost(row) for row in rows),
        **({"airwork_apply_starts_last4w": sum(row.get("apply_starts") or 0 for row in last4),
            "airwork_organic_applications_last4w": sum(
                (row.get("organic") or {}).get("applications") or 0 for row in last4)}
           if new_summary else {}),
    }


def norm(value):
    if value is None:
        return ""
    text = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", text):
        return text[:10]
    if re.fullmatch(r"\d{12,}", text):
        return datetime.datetime.fromtimestamp(
            int(text) / 1000, datetime.timezone.utc).date().isoformat()
    try:
        number = float(text)
        return str(int(number)) if number == int(number) else str(number)
    except ValueError:
        return text


def plan_listing(ref, props, new_rows, captured_at, zero_rows=(), schema=1,
                 new_summary=False):
    """-> 書くプロパティ (変化なしなら None)。

    zero_rows: 有料広告が無かった週の 0 の行。すでに行がある週 (取れていた実績) は上書きしない。
    schema=2: 既存の v1 の行は v2 の形に作り直す (CSV がある週は新しい行で置き換わる)。
    """
    existing = parse_existing(props.get(PERF))
    base = existing
    if schema == 2 and existing:
        base = dict(existing, rows=[upgrade_row(r) for r in existing.get("rows", [])
                                    if isinstance(r, dict)])
    rows = merge_rows(base, new_rows)
    have = {row["period_start"] for row in rows}
    extra = [z for z in zero_rows if z["period_start"] not in have]
    if extra:
        rows = merge_rows({"rows": rows}, extra)
    collection = build_collection(ref, rows, captured_at, existing, schema=schema)
    wanted = {PERF: json.dumps(collection, ensure_ascii=False, separators=(",", ":")),
              **summarize(rows, new_summary=new_summary)}
    keys = SUMMARY + (NEW_SUMMARY if new_summary else [])
    same = norm(props.get(PERF)) == norm(wanted[PERF]) and all(
        norm(props.get(k)) == norm(wanted[k]) for k in keys)
    return None if same else wanted


def match_records(records, keys):
    """検索結果 -> {(login_id, ref): [record,...]}。keys にある (login, ref) だけ残す。

    id_airwork が同じでも airwork_account_login_id が違う LISTING は対象外。
    """
    wanted = set(keys)
    found = collections.defaultdict(list)
    for record in records:
        props = record.get("properties") or {}
        key = ((props.get(PROP_LOGIN) or "").strip(), (props.get(PROP_REF) or "").strip())
        if key in wanted:
            found[key].append(record)
    return found


# ---- HubSpot -----------------------------------------------------------------------------------

class HubSpotClient:
    def __init__(self, token, session=None, sleep=time.sleep, clock=time.monotonic):
        import requests
        self.session = session or requests.Session()
        self.session.trust_env = False
        self.headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        self.sleep, self.clock, self.last = sleep, clock, None

    def call(self, method, path, body=None, attempts=6):
        for attempt in range(attempts):
            if self.last is not None:
                wait = HUBSPOT_INTERVAL - (self.clock() - self.last)
                if wait > 0:
                    self.sleep(wait)
            self.last = self.clock()
            response = self.session.request(method, HUBSPOT + path, headers=self.headers,
                                            json=body, timeout=60)
            if response.status_code == 429:
                try:
                    delay = float(response.headers.get("Retry-After", "1"))
                except ValueError:
                    delay = 1.0
                self.sleep(max(delay, 1.0))
                continue
            if response.status_code >= 500 and attempt < attempts - 1:
                self.sleep(2.0)
                continue
            return response
        raise RuntimeError("hubspot_rate_limited")

    def find_by_refs(self, refs):
        """id_airwork が refs に含まれる LISTING (100 件ずつ)。口座の絞り込みは呼び出し側。"""
        found = []
        for index in range(0, len(refs), BATCH):
            chunk = refs[index:index + BATCH]
            after = None
            while True:
                body = {"filterGroups": [{"filters": [
                    {"propertyName": PROP_REF, "operator": "IN", "values": chunk}]}],
                    "properties": READ_PROPERTIES + list(getattr(self, "extra_props", [])),
                    "limit": 100}
                if after:
                    body["after"] = after
                response = self.call("POST", f"/crm/v3/objects/{LISTINGS}/search", body)
                if response.status_code != 200:
                    raise RuntimeError("hubspot_search_failed_%d" % response.status_code)
                data = response.json()
                found.extend(data.get("results", []))
                after = ((data.get("paging") or {}).get("next") or {}).get("after")
                if not after:
                    break
        return found

    def open_listings(self, logins):
        """口座 (airwork_account_login_id) が logins にある公開中の AirWork の LISTING。"""
        found = []
        for index in range(0, len(logins), BATCH):
            chunk = logins[index:index + BATCH]
            after = None
            while True:
                body = {"filterGroups": [{"filters": [
                    {"propertyName": PROP_LOGIN, "operator": "IN", "values": chunk},
                    {"propertyName": PROP_STATUS, "operator": "EQ", "value": OPEN_STATUS},
                    {"propertyName": PROP_REF, "operator": "HAS_PROPERTY"}]}],
                    "properties": READ_PROPERTIES + list(getattr(self, "extra_props", []))
                    + ["hs_createdate"], "limit": 100}
                if after:
                    body["after"] = after
                response = self.call("POST", f"/crm/v3/objects/{LISTINGS}/search", body)
                if response.status_code != 200:
                    raise RuntimeError("hubspot_search_failed_%d" % response.status_code)
                data = response.json()
                found.extend(data.get("results", []))
                after = ((data.get("paging") or {}).get("next") or {}).get("after")
                if not after:
                    break
        return found

    def read_ids(self, ids):
        """id の LISTING (100 件ずつ)。"""
        found = []
        for index in range(0, len(ids), BATCH):
            response = self.call("POST", f"/crm/v3/objects/{LISTINGS}/batch/read",
                                 {"inputs": [{"id": x} for x in ids[index:index + BATCH]],
                                  "properties": READ_PROPERTIES})
            if response.status_code not in (200, 207):
                raise RuntimeError("hubspot_read_failed_%d" % response.status_code)
            found.extend(response.json().get("results", []))
        return found

    def listings_with_perf(self):
        """airwork_weekly_perf が入っている AirWork の LISTING 全部 (版1の作り直し用)。"""
        found, after = [], None
        while True:
            body = {"filterGroups": [{"filters": [
                {"propertyName": PROP_REF, "operator": "HAS_PROPERTY"},
                {"propertyName": PERF, "operator": "HAS_PROPERTY"}]}],
                "properties": READ_PROPERTIES, "limit": 100,
                "sorts": [{"propertyName": "hs_object_id", "direction": "ASCENDING"}]}
            if after:
                body["after"] = after
            response = self.call("POST", f"/crm/v3/objects/{LISTINGS}/search", body)
            if response.status_code != 200:
                raise RuntimeError("hubspot_search_failed_%d" % response.status_code)
            data = response.json()
            found.extend(data.get("results", []))
            after = ((data.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return found

    def batch_update(self, inputs):
        response = self.call("POST", f"/crm/v3/objects/{LISTINGS}/batch/update", {"inputs": inputs})
        if response.status_code == 207:
            return not response.json().get("errors")
        return response.status_code in (200, 201, 204)


def _zero_rows_for(records, weeks_by_login, schema=1):
    """公開中の LISTING ごとの 0 の行 -> ({(login, ref): [zero_row,...]}, {(login, ref): record}, ambiguous)。

    求人を作った週より前の週には足さない (まだ無かった求人に 0 を付けない)。
    """
    zeros, recs, seen, ambiguous = {}, {}, collections.Counter(), set()
    for record in records:
        props = record.get("properties") or {}
        key = ((props.get(PROP_LOGIN) or "").strip(), (props.get(PROP_REF) or "").strip())
        if not all(key) or key[0] not in weeks_by_login:
            continue
        seen[key] += 1
        if seen[key] > 1:
            ambiguous.add(key)
            continue
        created = norm(props.get("hs_createdate"))[:10]
        make = zero_row_v2 if schema == 2 else zero_row
        rows = [make(w) for w in sorted(weeks_by_login[key[0]])
                if not created or week_from_dirname(w)[1] >= created]
        if rows:
            zeros[key], recs[key] = rows, record
    for key in ambiguous:
        zeros.pop(key, None)
        recs.pop(key, None)
    return zeros, recs, len(ambiguous)


def first_posted(directory):
    """ZIP の CSV (all・sponsor) の「初回掲載日時」-> {(login_id, ref): "YYYY-MM-DD"} (いちばん早い日)。"""
    root = Path(directory)
    try:
        manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        manifest = {}
    out = {}
    for week_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        if week_from_dirname(week_dir.name) is None:
            continue
        for zpath in sorted(week_dir.glob("billing_*.zip")):
            m = re.match(r"^billing_([0-9a-f]{8})_", zpath.name)
            login = manifest.get(m.group(1)) if m else None
            if not login:
                continue
            try:
                texts = texts_from_zip(zpath)
            except zipfile.BadZipFile:
                continue
            for kind in ("all", "sponsor"):
                for row in csv.DictReader(io.StringIO(texts.get(kind) or "")):
                    ref = (row.get("参照番号") or "").strip()
                    d = DATE_RE.search(row.get(FIRST_POSTED_COL) or "")
                    if not ref or not d:
                        continue
                    try:
                        day = datetime.date(int(d.group(1)), int(d.group(2)), int(d.group(3))).isoformat()
                    except ValueError:
                        continue
                    key = (login, ref)
                    if key not in out or day < out[key]:
                        out[key] = day
    return out


def start_props(props, day):
    """掲載開始日 (koukai_kaishi_nichiji、日時型) に ZIP の初回掲載日を書く。同じなら {}。

    HRハッカーの取り込みと同じく、その日の UTC 0 時のミリ秒で書く。
    """
    if not day or norm((props or {}).get(PROP_START))[:10] == day:
        return {}
    d = datetime.date.fromisoformat(day)
    ms = int(datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc).timestamp() * 1000)
    return {PROP_START: str(ms)}


def existing_schema(props):
    return ((parse_existing((props or {}).get(PERF)) or {}).get("schema_version")) or 1


def run(hubspot, directory, apply=False, limit=None, now=None, zero_fill=False,
        empty_weeks=None, schema=1, new_summary=False, only_ids=None, convert_v1=False,
        first_dirs=(), before_week=None):
    """zero_fill=True で、受け取りが済んだ週に有料広告が無かった公開中の求人へ 0 を書く。

    empty_weeks: {login_id: {週}} (「その週は実績なし」と分かった週。ZIP が無い週)。
    schema=2: v2 で書く (all・sponsor・organic)。合計が合わない求人は書かない。
    schema=1 でも、すでに v2 で入っている求人は v2 のまま更新する (v1 に戻さない。2026-12-04)。
    only_ids: この LISTING の id だけ書く (取引を指定した試し書き)。
    convert_v1: schema=2 で、今回の ZIP に実績の無い版1の求人も全部 v2 に作り直す
        (2026-12-07 ユーザー依頼「全件 schema_version 2 に切り替え」。一回限りの切り替え用)。
    ZIP に「初回掲載日時」がある求人は koukai_kaishi_nichiji にも書く (2026-12-04 ユーザー決定)。
    first_dirs: 初回掲載日を合わせて見るほかの置き場 (いちばん早い日を使う。2026-12-08)。
    before_week: この週とそれより新しい週は取り込まない (過去分の置き場から入れるとき。2026-12-08)。
    """
    data1, load_stats = load_dir(directory)
    data2, load_stats2, bad_keys = load_dir(directory, schema=2)
    old_rows = 0
    if _is_prod_dir(directory):
        old_rows = _drop_old_weeks(data1) + _drop_old_weeks(data2)
    new_rows_dropped = 0
    if before_week:
        new_rows_dropped = _drop_weeks_from(data1, before_week) + _drop_weeks_from(data2, before_week)
    primary = data2 if schema == 2 else data1
    firsts = first_posted_all(directory, first_dirs)
    if new_summary:
        hubspot.extra_props = list(NEW_SUMMARY)   # 要約の新しい2項目も読んで比べる
    captured_at = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats = collections.Counter(files=load_stats.get("files", 0), pairs=len(primary))
    errors = collections.Counter({k: v for k, v in (load_stats2 if schema == 2 else load_stats).items()
                                  if k in ("unknown_account", "bad_zip", "no_sponsor_csv",
                                           "missing_csv_kind", "sum_mismatch_rows",
                                           "sum_mismatch_keys") and v})
    all_keys = set(data1) | set(data2) | set(bad_keys)
    refs = sorted({ref for _, ref in all_keys})
    by_key = match_records(hubspot.find_by_refs(refs), all_keys) if refs else {}
    zeros, zero_recs = {}, {}
    if zero_fill:
        weeks = _collected(directory)
        for login, ws in (empty_weeks or {}).items():
            weeks.setdefault(login, set()).update(ws)
        if weeks:
            zeros, zero_recs, amb = _zero_rows_for(hubspot.open_listings(sorted(weeks)), weeks)
            if amb:
                errors["ambiguous_key_open"] += amb
    only = {str(x) for x in only_ids} if only_ids is not None else None
    pending = []
    for key in sorted(all_keys | set(zeros)):
        records = by_key.get(key, [])
        if key in primary or key in data1 or key in data2 or key in bad_keys:
            if not records:
                if key in primary:
                    stats["unmatched"] += 1
                continue
            if len(records) > 1:
                if key in primary:
                    errors["ambiguous_key"] += 1
                continue
            record = records[0]
        else:
            record = zero_recs[key]
        props = record.get("properties") or {}
        target = 2 if schema == 2 or existing_schema(props) == 2 else 1
        data = data2 if target == 2 else data1
        if only is not None and str(record["id"]) not in only:
            continue
        if target == 2 and key in bad_keys:
            if schema != 2:
                errors["sum_mismatch_keys_v2_kept"] += 1
            continue      # 合計が合わない求人は 0 の行も含めて書かない
        zrows = zeros.get(key, [])
        if target == 2:
            zrows = [zero_row_v2(z["period_start"]) for z in zrows]
        if key not in data and not zrows:
            continue
        if key in data:
            stats["matched"] += 1
            if target == 2 and schema != 2:
                stats["kept_v2"] += 1
        real = list(data.get(key, {}).values())
        wanted = plan_listing(key[1], props, real, captured_at,
                              zero_rows=zrows, schema=target, new_summary=new_summary)
        extra = start_props(props, firsts.get(key)) if key in data else {}
        if wanted is None and not extra:
            stats["skipped_same"] += 1
            continue
        wanted = dict(wanted or {}, **extra)
        if extra:
            stats["start_date"] += 1
        if limit is not None and stats["to_write"] >= limit:
            continue
        stats["to_write"] += 1
        if key not in data:
            stats["zero_filled"] += 1
        if PERF in wanted and any((r or {}).get("no_paid_ads")
                                  for r in json.loads(wanted[PERF]).get("rows", [])):
            stats["with_no_paid_ads"] += 1
        pending.append({"id": record["id"], "properties": wanted})
    rest = None
    if schema == 2 and only is not None and hasattr(hubspot, "read_ids"):
        done = {str(p["id"]) for p in pending}
        rest = hubspot.read_ids(sorted(only - done))
    elif schema == 2 and convert_v1:
        done = {str(p["id"]) for p in pending}
        rest = [r for r in hubspot.listings_with_perf() if str(r["id"]) not in done]
    if rest is not None:
        # 取引を指定して v2 で書くとき、今回の ZIP に実績が無い v1 の求人 (公開終了で 0 の週だけ等) も
        # v2 に作り直す (2026-12-04 ユーザー指示「この 86 件を v2 で書いて」)。
        # ZIP がある週の 0 の行は ZIP どおり合計・有料・無料とも 0 にし、それ以外の週は上の数を sponsored へ。
        weeks = _collected(directory)
        for record in rest:
            props = record.get("properties") or {}
            existing = parse_existing(props.get(PERF))
            if not existing:
                continue
            if existing_schema(props) == 2 and all(
                    upgrade_row(r) == r for r in existing.get("rows", []) if isinstance(r, dict)):
                continue          # 版2で直すところも無い
            key = ((props.get(PROP_LOGIN) or "").strip(), (props.get(PROP_REF) or "").strip())
            if key in bad_keys:
                continue
            have = weeks.get(key[0], set())
            redo = [zero_row_v2(r["period_start"]) for r in existing.get("rows", [])
                    if isinstance(r, dict) and r.get("no_paid_ads") and r.get("period_start") in have]
            wanted = plan_listing(key[1], props, redo, captured_at, schema=2, new_summary=new_summary)
            if wanted is None:
                stats["skipped_same"] += 1
                continue
            stats["to_write"] += 1
            stats["converted_v1" if existing_schema(props) == 1 else "repaired_v2_cost"] += 1
            if any((r or {}).get("no_paid_ads") for r in json.loads(wanted[PERF]).get("rows", [])):
                stats["with_no_paid_ads"] += 1
            pending.append({"id": record["id"], "properties": wanted})
    if apply:
        for index in range(0, len(pending), BATCH):
            chunk = pending[index:index + BATCH]
            if hubspot.batch_update(chunk):
                stats["written"] += len(chunk)
            else:
                errors["hubspot_write_failed"] += len(chunk)
    return {"mode": "apply" if apply else "dry-run", "schema": schema, "files": stats["files"],
            "pairs": stats["pairs"], "matched": stats["matched"],
            "unmatched": stats["unmatched"], "to_write": stats["to_write"],
            "written": stats["written"], "skipped_same": stats["skipped_same"],
            "zero_fill_listings": len(zeros), "zero_filled_to_write": stats["zero_filled"],
            "kept_v2": stats["kept_v2"], "start_date_to_write": stats["start_date"],
            "converted_v1": stats["converted_v1"], "repaired_v2_cost": stats["repaired_v2_cost"],
            "with_no_paid_ads": stats["with_no_paid_ads"], "old_week_rows_ignored": old_rows,
            "new_week_rows_ignored": new_rows_dropped,
            "errors": dict(errors),
            "listing_ids": [item["id"] for item in pending] if limit is not None else None}


def listings_of_deals(hubspot, deal_ids):
    """取引に付いた LISTING の id。"""
    response = hubspot.call("POST", f"/crm/v4/associations/deals/{LISTINGS}/batch/read",
                            {"inputs": [{"id": str(d)} for d in deal_ids]})
    if response.status_code not in (200, 207):
        raise RuntimeError("hubspot_assoc_failed_%d" % response.status_code)
    return sorted({str(t["toObjectId"]) for r in response.json().get("results", [])
                   for t in r.get("to", [])})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", default=DEFAULT_DIR, help="fetcher の保存先 (週ごとの ZIP)")
    parser.add_argument("--apply", action="store_true", help="HubSpot に書く (既定は dry-run)")
    parser.add_argument("--limit", type=int, help="書き込む LISTING を最大 N 件に (試走)")
    parser.add_argument("--no-zero-fill", action="store_true",
                        help="有料広告が無かった週に 0 を書かない (既定は書く)")
    parser.add_argument("--empty-file", default=DEFAULT_EMPTY_FILE,
                        help="「その週は実績なし」の記録 (aw_billing_empty.json)")
    parser.add_argument("--schema", type=int, choices=[1, 2],
                        default=int(os.environ.get("AW_BILLING_SCHEMA", "1") or "1"),
                        help="書く形 (既定 1。2 は HR_HR が v2 を読めるようになってから)")
    parser.add_argument("--new-summary", action="store_true",
                        help="要約の新しい2項目も書く (HubSpot に項目を作ってから。--schema 2 のときだけ)")
    parser.add_argument("--deal", action="append", default=[],
                        help="この取引に付いた求人だけ書く (試し書き)")
    parser.add_argument("--convert-v1", action="store_true",
                        help="今回の ZIP に実績の無い版1の求人も v2 に作り直す (--schema 2 のときだけ。一回限り)")
    parser.add_argument("--also-first-posted", action="append", default=None,
                        help="初回掲載日を合わせて見るほかの置き場 (早い日を使う)。"
                             "既定は環境変数 AW_FIRST_POSTED_EXTRA_DIRS")
    parser.add_argument("--before-week", help="この週 (YYYY-MM-DD) とそれより新しい週は取り込まない")
    args = parser.parse_args(argv)
    if args.convert_v1 and args.schema != 2:
        parser.error("--convert-v1 は --schema 2 のときだけ")
    if args.new_summary and args.schema != 2:
        parser.error("--new-summary は --schema 2 のときだけ")
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    except Exception:  # noqa: BLE001
        pass
    token = os.environ.get("HUBSPOT_ACCESS_TOKEN", "").strip()
    if not token:
        print(json.dumps({"error": "missing_hubspot_token"}))
        return 1
    try:
        client = HubSpotClient(token)
        only = listings_of_deals(client, args.deal) if args.deal else None
        summary = run(client, args.dir, apply=args.apply, limit=args.limit,
                      zero_fill=not args.no_zero_fill,
                      empty_weeks=load_empty_weeks(args.empty_file),
                      schema=args.schema, new_summary=args.new_summary, only_ids=only,
                      convert_v1=args.convert_v1,
                      first_dirs=(args.also_first_posted if args.also_first_posted is not None
                                  else extra_first_dirs_from_env()),
                      before_week=args.before_week)
    except RuntimeError as error:
        print(json.dumps({"error": str(error)}))
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
