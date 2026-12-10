"""応募CSV (HR/AW由来) を APPOINTMENT (0-421) に取込み、LISTING (0-420) と紐付ける。

============================================================
v0.2 §24 遵守ガード (最重要)
============================================================
§24-1: 求人未特定時にタイトル類似度マッチングで勝手に紐付けない。
§24-2: 求人未特定時に本文/職種類似度で勝手に紐付けない。
求人未特定 (LISTING 検索ヒットゼロ) の応募は必ず:
  - APPOINTMENT を kokyakushiitotenkijoukyou="対象外" + 内部メモ「求人未特定」で作成
  - Association は **張らない** (タイトル名寄せ等で代替紐付けしない)
  - 別ログ unlinked_applicants_{timestamp}.json に出力し人間レビューへ
本ファイル全体で「類似度」「name match」「fuzzy」関数は実装しないこと。
============================================================

Phase 0 確定事項 (docs/wbs_outputs/1.11.9_媒体CSV同期実装/Phase0_*.md):
- Association typeId=5 (USER_DEFINED 「応募先求人」, APPT→LISTING)
- Association typeId=6 (USER_DEFINED 「応募」, LISTING→APPT)
- 媒体求人ID は APPOINTMENT 側に持たない (LISTING側 id_hrhakkaa/id_airwork 検索でルックアップ)
- AW LISTING は id_airwork + airwork_account_login_id の複合ユニーク
- oubobaitaimei: HRハッカー / AirWork / jobギア / ジモティー / Indeed / ぶるる /
                 エンゲージ / ジョブオプLite / 求人ボックス / ガテン系求人 / その他 / 未設定 /
                 リクロジメディア (2026-10-20 追加。reclogi_applicants.py が取り込む)

CLI:
  --csv <path>    必須。応募CSV (cp932/utf-8 両対応試行)
  --dry-run       既定。HubSpot書込を行わずプランを JSON 出力。
  --actual        実際にHubSpotへ書込。
  --limit <N>     先頭N行のみ処理 (テスト用)。
  --login-id <s>  AW時の client_code (例: 1658755)。LISTING の airwork_account_login_id に
                  入っている値 (SSO email ではない。aw_orchestrator の _extract_client_code 参照)。
                  CSV行側の airwork_account_login_id が空の場合のフォールバックとして使う。

AW LISTING 突合ルール (レビューHIGH是正 2026-07-03):
  - login_id あり → (id_airwork AND airwork_account_login_id) 複合キー検索
  - login_id 無し → id_airwork 単独 EQ 検索 + 一意性ガード:
      ヒット0 → unlinked / ヒット1 → linked /
      ヒット2以上 → unlinked + "ambiguous: N listings matched, login_id必須"
    (顧客横断の誤紐付け絶対禁止 = v0.2 §24 準拠)

入力CSVスキーマ:
  汎用: 応募者氏名, カナ, 電話, メール, 応募日, 媒体名, 媒体求人ID, airwork_account_login_id
  実媒体生ヘッダ (2026-07-03 実物確認済) も直接受付可:
    - HRハッカー応募CSV (cp932, 33列): 応募者id/応募求人先/名前/... → HR_APPLICANT_COLUMNS で変換
    - AirWORK応募CSV (utf-8 BOM, 59列): 応募ID/応募求人ID/応募者名/... → AW_APPLICANT_COLUMNS で変換
  detect_media_from_header がヘッダから自動判定。汎用ヘッダは従来通り無変換。

出力:
  scripts/job_application_sync/logs/applicant_import_{ts}.json
  scripts/job_application_sync/logs/unlinked_applicants_{ts}.json (求人未特定のみ)
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field, asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional, Protocol

from scripts.job_application_sync import hr_applicant_fields as hrf
from scripts.job_application_sync.http_session import http as _http
from scripts.job_application_sync import map_address as _map_address


# ---- Association type IDs (Phase 0 実測確定) ------------------------------
ASSOC_TYPE_ID_APPT_TO_LISTING = 5  # USER_DEFINED 「応募先求人」

# 一次対応の要否を付ける応募日の上限日数 (2026-08-07 追加, 既定7日)。
# ★これを超える古い応募は登録するが「要否」を設定しない = BPOの未対応キューに入れない。
ICHIJITAIOU_MAX_AGE_DAYS = int(
    os.environ.get("JAS_ICHIJITAIOU_MAX_AGE_DAYS", "7"))

# 応募者パイプライン「応募管理」と初期ステージ「応募受付」(2026-07-27 実API取得のID。
# IDはラベル改名に耐える安定参照。ステージ未設定だとボード表示に現れない)
APPLICANT_PIPELINE_ID = "t_3c8f8179ebedb62c890f1cf2c73ff9c8"
APPLICANT_STAGE_OUBOUKETSUKE = "1343099551"  # 応募受付
ASSOC_TYPE_ID_LISTING_TO_APPT = 6  # USER_DEFINED 「応募」

# HR個別求人URL テンプレ (求人IDを付けるだけ, hrhacker_import と同一)
HR_JOB_URL_TMPL = "https://hr-hacker.com/f-a-c-rikurozi/job-offers/show/{}"

try:
    from . import deal_master as DM
except ImportError:  # pragma: no cover — CIはスクリプト直実行
    import deal_master as DM  # type: ignore

DELIVERY_PIPELINE = "21596025"   # 納品管理PL
# 取引から読む項目: 今の契約の属性 + 並べ替えの根拠 + 一次対応8項目(暗黙知)
# consultant (コンサル担当・OWNER参照) はリクロジ行のシート1「担当CS」に使う (2026-10-20)
DEAL_READ_PROPS = (["dealname", "contract_plan", "service1", "itijitaiou",
                    "dealstage", "pipeline", "contract_start_date", "createdate",
                    DM.PROP_CODE, "hrhacker_shop_ids", "consultant", "hubspot_owner_id"]
                   + list(DM.ANMOKUCHI_PROPS))


def deal_current_props(deal_ids: list, deals: dict) -> dict:
    """求人に紐付く取引群 → 応募へ写す「今の契約」の属性 (純関数)。

    ★2026-10-02: 取引名の枝番(deal_series)で選ぶのをやめ、deal_master.latest_live
      (生きている取引を優先 → 契約開始日 → 作成日) に置き換えた。枝番で選ぶと
      生きているかを見ないため、25コードで終わった取引の取引名・要否を応募へ
      写していた (2026-10-01 実測)。
    """
    did = DM.latest_live(deal_ids, deals)
    if not did:
        return {}
    dp = deals[did]
    out: dict = {}
    for src, dst in [("dealname", "oubosaki_torihiki_name"),
                     ("contract_plan", "oubosaki_contract_plan"),
                     ("service1", "oubosaki_riyou_service")]:
        if dp.get(src):
            out[dst] = dp[src]
    # 1次対応: Dealのitijitaiou(true/false)から直接 必要/不要 を決める。
    # LISTING.ichijitaiounoumu_deforuto(sync_ichijitaiouが後で埋める値)に
    # 依存せず、応募紐付け時点で確定できる=順序非依存(逆証明Dの根治)。
    it = dp.get("itijitaiou")
    if it == "true":
        out["ichijitaiounoumu"] = "必要"
    elif it == "false":
        out["ichijitaiounoumu"] = "不要"
    return out


def consultant_owner_id(deal_ids: list, deals: dict) -> Optional[str]:
    """「今の契約」(deal_current_props と同じ latest_live) の取引のコンサル担当 (owner ID)。
    応募者の「担当コンサルタント」に名前を写すのに使う (2026-11-02 ユーザー指示:
    応募者の担当者=取引担当者は残しつつ、コンサル担当も応募者に入れる)。純関数。
    2026-11-12 から HR 応募の担当者 (hubspot_owner_id) もこの人にする
    (applicant_owner_id・sync_appointment_owner)。"""
    did = DM.latest_live(deal_ids, deals)
    if not did:
        return None
    return str(deals[did].get("consultant") or "").strip() or None


HR_MEDIA = "HRハッカー"
AW_MEDIA = "AirWork"


def applicant_owner_id(client, listing_id: Optional[str], media: str,
                       login_id: str = "") -> Optional[str]:
    """応募の Owner (hubspot_owner_id) に入れる人。求人が決まらなければ None。

    HRハッカー (2026-11-12 ユーザー指示): 求人 → 取引群の「今の契約」(latest_live) の
      **コンサル担当** (consultant) を直接入れる。担当の変更は取引で行っており、
      求人の Owner は夜間に取引担当者へ合わせるだけなので今の担当ではないため。
      コンサル担当が決まらない・無効なユーザーなら、従来どおり求人の Owner。
    AirWork (2026-11-12 ユーザー指示、専用PCの版): 求人 → 取引群の「今の契約」の
      **取引の担当者** (hubspot_owner_id)。決まらなければ未設定 (求人の Owner は使わない)。
    その他の媒体: 従来どおり求人の Owner。
    """
    if not listing_id:
        return None
    if media == HR_MEDIA:
        get_c = getattr(client, "get_listing_consultant", None)
        cid = get_c(listing_id, media, login_id) if get_c else None
        active = getattr(client, "owner_is_active", None)
        if cid and (active is None or active(cid)):
            return cid
    elif media == AW_MEDIA:
        get_d = getattr(client, "get_deal_owner", None)
        if get_d:
            return get_d(listing_id, media, login_id)
    return client.get_listing_owner(listing_id)


def owner_display_name(owner: dict) -> Optional[str]:
    """owners API の1件 → 「姓名」(空白なし・NFKC)。部首の文字で入っている名前があるため NFKC。"""
    name = (str(owner.get("lastName") or "").strip()
            + str(owner.get("firstName") or "").strip())
    name = unicodedata.normalize("NFKC", name).replace(" ", "").replace("　", "")
    return name or None


def anmokuchi_transfer_props(deal_ids: list, deals: dict,
                             now_ms: Optional[int] = None) -> dict:
    """取引群 → 応募へ写す一次対応8項目 + 転記済みの印 (純関数)。

    2026-10-01 定例MTG決定:
      - マスター = 契約期間が最も新しく、かつ中身が入っている取引
      - 一度応募に連携したら、親の値が後で変わっても上書きしない
        → 印 (anmokuchi_tenki_nichiji) を必ず一緒に書き、印のある応募は
          以後どの処理も触らない (backfill_appointment_anmokuchi が守る)
    マスターが無い (どの取引も空/テンプレートのまま) なら {} = 印も付けない。
    印を付けないので、後で取引に中身が入った晩に1回だけ転記される。
    """
    mid = DM.anmokuchi_master(deal_ids, deals)
    if not mid:
        return {}
    vals = DM.anmokuchi_values(deals[mid])
    if not vals:
        return {}
    vals[DM.APPT_TRANSFERRED_AT] = str(
        now_ms if now_ms is not None else int(time.time() * 1000))
    vals[DM.APPT_TRANSFERRED_FROM] = str(mid)
    return vals

# AW login_id → 管理用メールアドレス の遅延キャッシュ (Deal解決用)
_AW_LOGIN_MAIL_CACHE: dict = {}
_AW_LOGIN_MAIL_LOCK = threading.Lock()


def _aw_login_to_mail(login_id: str) -> str:
    """AW login_id → 管理用メールアドレス。account_loaderを1回だけ読んでキャッシュ。

    ★社を並列で処理する (2026-10-13)。読み込み途中の辞書を別スレッドが
      「読み込み済み」と見て空文字を返さないよう、鍵の中で読む。
    """
    with _AW_LOGIN_MAIL_LOCK:
        if "__loaded__" not in _AW_LOGIN_MAIL_CACHE:
            _load_aw_login_mail()
    return _AW_LOGIN_MAIL_CACHE.get(login_id, "")


def _load_aw_login_mail() -> None:
    if True:
        try:
            from scripts.job_application_sync.fetchers import account_loader as _al
            for a in _al.iter_aw_accounts(active_only=False):
                lid = (a.get("login_id") or "").strip()
                km = (a.get("manage_mail") or "").strip().lower()
                if lid and km:
                    _AW_LOGIN_MAIL_CACHE.setdefault(lid, km)
            _AW_LOGIN_MAIL_CACHE.setdefault("__loaded__", "1")
        except Exception:  # noqa: BLE001
            _AW_LOGIN_MAIL_CACHE.setdefault("__loaded__", "1")

# ---- oubobaitaimei enum 値 (Phase 0 実測 12択 + リクロジメディア) -------------
# 自社求人サイト reclogi.jp。求人はリクロジ専用の LISTING (id_reclogi) で引く
# (2026-10-20 ユーザー決定: 媒体ごとに求人を分ける。HRハッカーの求人には紐付けない)
RECLOGI_MEDIA = "リクロジメディア"
# リクロジの応募の応募経路 (yingmujinglu)。ユーザーの指示は「もともとある自社媒体」だが
# 選択肢は website/job_board/... しか無く未決。仮に website (自社サイト)。決まったらここだけ直す
RECLOGI_YINGMUJINGLU = "website"
OUBO_BAITAI_VALUES = {
    "HRハッカー", "AirWork", "jobギア", "ジモティー", "Indeed", "ぶるる",
    "エンゲージ", "ジョブオプLite", "求人ボックス", "ガテン系求人", "その他", "未設定",
    RECLOGI_MEDIA,
}

# ---- 入力CSVの媒体名表記ゆれを enum 正規値に正規化 -------------------------
MEDIA_NAME_ALIAS = {
    "hrハッカー": "HRハッカー",
    "hr hacker": "HRハッカー",
    "hrhacker": "HRハッカー",
    "airwork": "AirWork",
    "air work": "AirWork",
    "エアワーク": "AirWork",
    "リクロジ": RECLOGI_MEDIA,
    "reclogi": RECLOGI_MEDIA,
}

# ---- 必須ヘッダ (暫定。Phase 0b で実物確認後に確定) -----------------------
REQUIRED_CSV_COLS = ["応募者氏名", "電話", "メール", "応募日", "媒体名", "媒体求人ID"]

# ============================================================================
# 実媒体CSV (生ヘッダ) → 汎用スキーマ マッピング層 (2026-07-03 実CSVヘッダで確定)
# ============================================================================
# HRハッカー応募CSV (cp932, 33列)。生列名 → 汎用キー。
# キーは媒体求人ID (応募求人先) のみ。タイトル/本文は使わない (v0.2 §24)。
HR_APPLICANT_COLUMNS = {
    "応募求人先": "媒体求人ID",
    "名前": "応募者氏名",
    "名前フリガナ": "カナ",
    "電話番号": "電話",
    "メールアドレス": "メール",
    "応募日時": "応募日",
    # 応募者属性 (2026-07-27 ユーザー要望: 分析用に住所3分割+基本属性を格納)
    "性別": "性別",
    "生年月日": "生年月日",
    "郵便番号": "郵便番号",
    "都道府県": "都道府県",
    "市区町村": "市区町村",
    # 丁目/番地/建物名 は _convert_raw_media_rows で「以下住所」に結合
}

# AirWORK応募CSV (utf-8 BOM, 59列, 全セル二重引用符)。生列名 → 汎用キー。
AW_APPLICANT_COLUMNS = {
    "応募求人ID": "媒体求人ID",
    "応募者名": "応募者氏名",
    "ふりがな": "カナ",
    "電話番号": "電話",
    "メールアドレス": "メール",
    "応募日時": "応募日",
    # 応募者属性。AWの住所は1フィールド → _to_applicant_row で3分割パース
    "性別": "性別",
    "生年月日": "生年月日",
    "年齢": "年齢",
    "郵便番号": "郵便番号",
    "住所": "住所全体",
}

# detect_media_from_header の戻り値 → 列マッピング
RAW_MEDIA_COLUMN_MAPS = {
    "HRハッカー": HR_APPLICANT_COLUMNS,
    "AirWORK": AW_APPLICANT_COLUMNS,
}


def detect_media_from_header(header_cols: Iterable[str]) -> Optional[str]:
    """生媒体CSVのヘッダから媒体を判定する純関数。

    - 「応募者id」+「応募求人先」あり → "HRハッカー"
    - 「応募ID」+「応募求人ID」あり → "AirWORK"
    - どちらでもない → None (既存汎用スキーマとして処理継続)
    """
    cols = set(header_cols)
    if "応募者id" in cols and "応募求人先" in cols:
        return "HRハッカー"
    if "応募ID" in cols and "応募求人ID" in cols:
        return "AirWORK"
    return None


def _convert_raw_media_rows(raw_rows: list[dict], media: str) -> list[dict]:
    """生媒体CSV行を汎用スキーマ行に変換する。媒体名は固定値で付与。"""
    colmap = RAW_MEDIA_COLUMN_MAPS[media]
    out = []
    for r in raw_rows:
        g = {generic: str(r.get(raw) or "").strip() for raw, generic in colmap.items()}
        g["媒体名"] = media  # normalize_media で enum 正規値 (AirWORK→AirWork) に揃う
        if media == "HRハッカー":
            # 丁目/番地/建物名 → 市区町村以下住所 に結合 (HRは住所が分離済み)
            g["以下住所"] = " ".join(
                s for s in (str(r.get(c) or "").strip()
                            for c in ("丁目", "番地", "建物名")) if s)
            # CSVの他の列は hr_applicant_fields の対応表で使う (後段 load_applicants_csv)
            g["__hr_raw"] = {k: str(v or "").strip() for k, v in r.items()
                             if k is not None}
        out.append(g)
    return out


# ============================================================================
# データクラス
# ============================================================================
@dataclass
class ApplicantRow:
    """正規化済み応募1行。"""
    name: str
    kana: str
    phone: str
    email: str
    apply_date: str            # YYYY-MM-DD
    media: str                 # 正規化済み (oubobaitaimei の値)
    media_job_id: str
    airwork_login_id: str = ""  # AW のみ
    raw_lineno: int = 0
    # 応募者属性 (2026-07-27: 分析用。空=CSVに無し→プロパティ送信しない)
    gender: str = ""           # 男/女/その他/未回答 (正規化済み)
    birthdate: str = ""        # YYYY-MM-DD
    age: str = ""              # 数値文字列 (AW直接 or 生年月日から計算)
    postal: str = ""           # 郵便番号
    pref: str = ""             # 都道府県
    city: str = ""             # 市区町村
    addr_rest: str = ""        # 市区町村以下住所 (丁目番地建物)
    # HR固有 (hr_applicant_fields の対応表。HRのCSV以外では空)
    hr_applicant_id: str = ""  # 応募者id (詳細ページ /admin/applicants/edit/<id> のキー)
    extra: dict = field(default_factory=dict)  # {HubSpotプロパティ名: 値} 空値は入れない


@dataclass
class ProcessResult:
    status: str                # 'linked' / 'unlinked' / 'held' / 'skip_duplicate' / 'error'
    applicant_key: str
    media: str
    media_job_id: str
    listing_id: Optional[str] = None
    appointment_id: Optional[str] = None
    appointment_properties: dict = field(default_factory=dict)
    message: str = ""
    # ②求人由来暗黙知Noteの複製結果 (複製したnote_id / None=skip・該当なし・失敗)
    note_copied: Optional[str] = None
    # HR: 詳細ページの取得・書込みを appointment_id に結びつけるキー
    hr_applicant_id: str = ""
    # 0-421 に無くて書かなかったプロパティ名 (公開ログには件数だけ)
    dropped_props: list = field(default_factory=list)


# ============================================================================
# HubSpot クライアント プロトコル (テストでモック差替え用)
# ============================================================================
class HubSpotClient(Protocol):
    def search_listing_hr(self, media_job_id: str) -> Optional[str]: ...
    def search_listing_reclogi(self, reclogi_job_id: str) -> Optional[str]: ...
    def search_listing_aw(self, media_job_id: str, airwork_login_id: str) -> Optional[str]: ...
    def search_listing_aw_by_id(self, media_job_id: str) -> list[str]: ...
    def find_prepared_reclogi_listings(self, hr_job_id: str) -> list[str]: ...
    def update_listing(self, listing_id: str, properties: dict) -> None: ...
    def find_existing_appointment(
        self, media: str, media_job_id: str, phone: str, email: str, apply_date: str = ""
    ) -> Optional[str]: ...
    def create_appointment(self, properties: dict) -> str: ...
    def associate_appointment_to_listing(self, appointment_id: str, listing_id: str) -> None: ...
    def get_listing_ichijitaiou(self, listing_id: str) -> Optional[str]: ...
    def get_listing_owner(self, listing_id: str) -> Optional[str]: ...
    # 応募の担当者 = 求人に紐付く取引 (今の契約) の担当者。2026-11-12 ユーザー指示:
    #   求人レコードの担当者ではなく、取引レコードをその都度読む
    def get_deal_owner(self, listing_id: str, media: str, login_id: str) -> Optional[str]: ...
    def update_appointment(self, appointment_id: str, properties: dict) -> None: ...
    def get_appointment_props(self, appointment_id: str,
                              properties: list) -> dict: ...
    # 失敗時に {} を返さず例外を上げる版 (「空」と見て上書きしないため)
    def get_appointment_props_strict(self, appointment_id: str,
                                     properties: list) -> dict: ...
    # 0-421 に実在するプロパティ名の集合。取れなければ None
    def known_appointment_props(self) -> Optional[set]: ...
    def get_oubosaki_props(self, listing_id: str, media: str, login_id: str, media_job_id: str) -> dict: ...
    def copy_listing_note(self, listing_id: str, appointment_id: str) -> Optional[str]: ...


# ============================================================================
# ドライランクライアント (--dry-run 既定で使用)
# ============================================================================
class DryRunClient:
    """HubSpot書込なし。検索結果はインメモリ辞書から返す。

    テスト/dry-run共用。本番呼出を行わないので副作用なし。
    """
    def __init__(
        self,
        listings_hr: Optional[dict] = None,   # {id_hrhakkaa: listing_id}
        listings_aw: Optional[dict] = None,   # {(id_airwork, login_id): listing_id}
        existing_appts: Optional[dict] = None,
        # existing_appts のキー形式 (2026-07-03 dedup修正後):
        #   (media, apply_date, "email", normalize_email(email)) または
        #   (media, apply_date, "phone", format_jp_phone(phone))
        # 照合セマンティクスは RealHubSpotClient.find_existing_appointment と同一:
        #   media 必須一致 / apply_date 非空なら一致必須 / email優先・phoneフォールバック
    ):
        self.listings_hr = listings_hr or {}
        self.listings_aw = listings_aw or {}
        self.listings_reclogi: dict = {}       # {id_reclogi: listing_id} (テストで差し込む)
        self.existing_appts = existing_appts or {}
        self.search_log: list = []
        self.created_appts: list = []
        self.associations: list = []
        self.note_copies: list = []
        self._next_id = 1000000

    def search_listing_hr(self, media_job_id: str) -> Optional[str]:
        self.search_log.append({"op": "search_listing_hr", "key": {"id_hrhakkaa": media_job_id}})
        return self.listings_hr.get(media_job_id)

    def search_listing_reclogi(self, reclogi_job_id: str) -> Optional[str]:
        self.search_log.append({"op": "search_listing_reclogi",
                                "key": {"id_reclogi": reclogi_job_id}})
        return self.listings_reclogi.get(reclogi_job_id)

    def find_prepared_reclogi_listings(self, hr_job_id: str) -> list[str]:
        """HR_HR が先に作った「id_reclogi が空のリクロジ求人」 (テストで prepared_reclogi に差し込む)。"""
        self.search_log.append({"op": "find_prepared_reclogi_listings",
                                "key": {"reclogi_moto_hr_kyuujin_id": hr_job_id}})
        return list(getattr(self, "prepared_reclogi", {}).get(hr_job_id, []))

    def update_listing(self, listing_id: str, properties: dict) -> None:
        if not hasattr(self, "updated_listings"):
            self.updated_listings = []
        self.updated_listings.append({"id": listing_id, "properties": dict(properties)})

    def search_listing_aw(self, media_job_id: str, airwork_login_id: str) -> Optional[str]:
        # 必ず id_airwork + airwork_account_login_id の両方を使う (v0.2 AW LISTING 複合ユニーク)
        self.search_log.append({
            "op": "search_listing_aw",
            "key": {"id_airwork": media_job_id, "airwork_account_login_id": airwork_login_id},
        })
        return self.listings_aw.get((media_job_id, airwork_login_id))

    def search_listing_aw_by_id(self, media_job_id: str) -> list[str]:
        # login_id 無し時の id_airwork 単独検索 (一意性ガードは呼出側で実施)
        self.search_log.append({
            "op": "search_listing_aw_by_id",
            "key": {"id_airwork": media_job_id},
        })
        return [lid for (jid, _login), lid in self.listings_aw.items() if jid == media_job_id]

    def find_existing_appointment(
        self, media: str, media_job_id: str, phone: str, email: str, apply_date: str = ""
    ) -> Optional[str]:
        em = normalize_email(email)
        ph = format_jp_phone(phone) if phone else ""
        if not em and not ph:
            return None  # dedup不能 → 作成に進む (Real側と同一セマンティクス)
        for key, appt_id in self.existing_appts.items():
            k_media, k_date, k_kind, k_val = key
            if k_media != media:
                continue
            if apply_date and k_date != apply_date:
                continue
            if em:
                if k_kind == "email" and k_val == em:
                    return appt_id
            else:
                if k_kind == "phone" and k_val == ph:
                    return appt_id
        return None

    def create_appointment(self, properties: dict) -> str:
        self._next_id += 1
        appt_id = f"DRY-{self._next_id}"
        self.created_appts.append({"id": appt_id, "properties": properties})
        return appt_id

    def associate_appointment_to_listing(self, appointment_id: str, listing_id: str) -> None:
        self.associations.append({
            "appointment_id": appointment_id,
            "listing_id": listing_id,
            "type_id": ASSOC_TYPE_ID_APPT_TO_LISTING,
        })

    def get_listing_ichijitaiou(self, listing_id: str) -> Optional[str]:
        return None  # ドライランでは求人フラグ取得なし

    def get_listing_owner(self, listing_id: str) -> Optional[str]:
        # ドライランでは注入辞書(listing_owners)から返す (テスト用)。既定None
        return getattr(self, "listing_owners", {}).get(listing_id)

    def get_deal_owner(self, listing_id: str, media: str, login_id: str) -> Optional[str]:
        # ドライランでは注入辞書(deal_owners)から返す (テスト用)。既定None
        return getattr(self, "deal_owners", {}).get(listing_id)

    def get_listing_consultant(self, listing_id: str, media: str = "",
                               login_id: str = "") -> Optional[str]:
        # ドライランでは注入辞書(listing_consultants)から返す (テスト用)。既定None
        return getattr(self, "listing_consultants", {}).get(listing_id)

    def owner_is_active(self, owner_id: str) -> bool:
        # テストで inactive_owners に入れた owner だけ無効扱い
        return owner_id not in getattr(self, "inactive_owners", set())

    def update_appointment(self, appointment_id: str, properties: dict) -> None:
        # dup時の欠損補完 (記録のみ)
        if not hasattr(self, "updated_appts"):
            self.updated_appts = []
        self.updated_appts.append({"id": appointment_id,
                                   "properties": properties})

    def get_appointment_props(self, appointment_id: str,
                              properties: list) -> dict:
        # ドライランでは注入辞書(existing_appt_props)から返す (テスト用)。既定{}
        return getattr(self, "existing_appt_props", {}).get(appointment_id, {})

    def get_appointment_props_strict(self, appointment_id: str,
                                     properties: list) -> dict:
        if getattr(self, "strict_read_fails", False):
            raise RuntimeError("read failed (test)")
        return getattr(self, "existing_appt_props", {}).get(appointment_id, {})

    def known_appointment_props(self) -> Optional[set]:
        # ドライランでは注入集合(known_props)。未注入=一覧が取れなかった扱い
        return getattr(self, "known_props", None)

    def get_oubosaki_props(self, listing_id: str, media: str,
                           login_id: str, media_job_id: str) -> dict:
        return {}  # ドライランでは求人情報コピーなし

    def copy_listing_note(self, listing_id: str,
                          appointment_id: str) -> Optional[str]:
        # ドライランでは実コピーせず記録のみ (②検証用)
        self.note_copies.append({"listing_id": listing_id,
                                 "appointment_id": appointment_id})
        return None


# ============================================================================
# 本番クライアント (HubSpot REST API)
# ============================================================================
class RealHubSpotClient:
    """実HubSpot REST API クライアント。--actual 指定時のみ使用。"""
    BASE = "https://api.hubapi.com"

    def __init__(self, token: str):
        # 遅延 import (テスト時に requests/dotenv 不要)
        # ★接続を使い回す (2026-10-13)。モジュールの requests.post 等は毎回
        #   新しい TCP+TLS 接続を張り、CA 束を読み直す (専用PCの実測で 1 回 約1.1秒、
        #   使い回すと 0.46 秒)。http_session はスレッドごとの Session を使う。
        self._requests = _http
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def _post(self, path: str, body: dict) -> Any:
        for attempt in range(3):
            r = self._requests.post(f"{self.BASE}{path}", headers=self.headers, json=body, timeout=60)
            if r.status_code == 429:
                time.sleep(float(r.headers.get("Retry-After", 2 ** attempt)))
                continue
            if r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            return r
        return r  # type: ignore[name-defined]

    def search_listing_hr(self, media_job_id: str) -> Optional[str]:
        body = {
            "filterGroups": [{"filters": [
                {"propertyName": "id_hrhakkaa", "operator": "EQ", "value": media_job_id},
            ]}],
            "properties": ["hs_object_id"],
            "limit": 2,
        }
        r = self._post("/crm/v3/objects/0-420/search", body)
        if r.status_code >= 300:
            return None
        results = r.json().get("results", [])
        return results[0]["id"] if results else None

    def search_listing_reclogi(self, reclogi_job_id: str) -> Optional[str]:
        """リクロジの求人 (id_reclogi)。2件以上なら決めない (None)。"""
        body = {
            "filterGroups": [{"filters": [
                {"propertyName": "id_reclogi", "operator": "EQ", "value": str(reclogi_job_id)},
            ]}],
            "properties": ["hs_object_id"],
            "limit": 2,
        }
        r = self._post("/crm/v3/objects/0-420/search", body)
        if r.status_code >= 300:
            return None
        results = r.json().get("results", [])
        return results[0]["id"] if len(results) == 1 else None

    def find_prepared_reclogi_listings(self, hr_job_id: str) -> list[str]:
        """元 HRハッカー求人ID が同じで id_reclogi が空のリクロジ求人 (HR_HR が先に作ったもの)。

        失敗は例外 (「0件」と見て二重に作らないため)。"""
        body = {
            "filterGroups": [{"filters": [
                {"propertyName": "reclogi_moto_hr_kyuujin_id", "operator": "EQ",
                 "value": str(hr_job_id)},
                {"propertyName": "id_reclogi", "operator": "NOT_HAS_PROPERTY"},
            ]}],
            "properties": ["hs_object_id"],
            "limit": 100,
        }
        r = self._post("/crm/v3/objects/0-420/search", body)
        r.raise_for_status()
        return sorted(str(x["id"]) for x in r.json().get("results", []))

    def update_listing(self, listing_id: str, properties: dict) -> None:
        r = self._requests.patch(f"{self.BASE}/crm/v3/objects/0-420/{listing_id}",
                                 headers=self.headers, json={"properties": properties},
                                 timeout=30)
        r.raise_for_status()

    def search_listing_aw(self, media_job_id: str, airwork_login_id: str) -> Optional[str]:
        body = {
            "filterGroups": [{"filters": [
                {"propertyName": "id_airwork", "operator": "EQ", "value": media_job_id},
                {"propertyName": "airwork_account_login_id", "operator": "EQ", "value": airwork_login_id},
            ]}],
            "properties": ["hs_object_id"],
            "limit": 2,
        }
        r = self._post("/crm/v3/objects/0-420/search", body)
        if r.status_code >= 300:
            return None
        results = r.json().get("results", [])
        return results[0]["id"] if results else None

    def search_listing_aw_by_id(self, media_job_id: str) -> list[str]:
        """login_id 無し時の id_airwork 単独 EQ 検索。ヒットID全件を返す (一意性ガードは呼出側)。"""
        body = {
            "filterGroups": [{"filters": [
                {"propertyName": "id_airwork", "operator": "EQ", "value": media_job_id},
            ]}],
            "properties": ["hs_object_id"],
            "limit": 10,
        }
        r = self._post("/crm/v3/objects/0-420/search", body)
        if r.status_code >= 300:
            return []
        # limit=10 で切り捨てられても、2件以上返れば呼出側の ambiguous 判定は成立する
        return [x["id"] for x in r.json().get("results", [])]

    def find_existing_appointment(
        self, media: str, media_job_id: str, phone: str, email: str, apply_date: str = ""
    ) -> Optional[str]:
        """重複APPOINTMENT検索 (2026-07-03 実測に基づく修正).

        実測事実:
        - denwaseikika は Search API の EQ フィルタに使うと検索自体がエラー
          (読取専用/計算プロパティ) → 使用禁止。
        - meeruadoresu の EQ フィルタは正常動作 (実ヒット確認済)。
        - denwabangou には format_jp_phone 整形後の値が格納されている。

        照合キー = (媒体, 媒体求人ID, 応募日, メール or 電話)。
        要件定義のユニークキー「(媒体, 媒体求人ID, 応募者キー)」に合わせている。

        ★2026-08-08 是正: 媒体求人IDが引数にあるのに検索条件へ入っておらず、
          かつメールがあると電話を一切見ていなかった。そのため:
            - 同一人物が**同じ日に別の求人**へ応募 → メールが同じなら誤って重複扱い
            - 同一人物が**同じ求人**に、indeedemail のエイリアス末尾違い
              (..._x66@ と ..._f54@) や 実メールとエイリアスの両方で記録
              → 別人扱いで2レコード作成
          実測 (応募日2026-07-25以降 1,230件): 同一媒体内の重複 26組/余剰30件。
          うち9組は求人IDが違う=正しい別応募、14組が同じ求人IDでのメール揺れ。
          求人IDを条件に入れたうえで email OR phone にすると、両方を正しく捌ける。

        媒体求人IDの充足率は直近100% (2026-07-25以降 1,230/1,230)、全体85%。
        空の場合は条件に入れない(従来動作にフォールバック)。
        email も phone も空なら dedup不能 → None (作成に進む)。
        """
        em = normalize_email(email)
        ph = format_jp_phone(phone) if phone else ""
        if not em and not ph:
            return None
        filters = [{"propertyName": "oubobaitaimei", "operator": "EQ", "value": media}]
        if media_job_id:
            filters.append({"propertyName": "oubokyuujinmemo",
                            "operator": "EQ", "value": str(media_job_id)})
        if apply_date:
            # date型プロパティのEQは "YYYY-MM-DD" 文字列だと検索400 (既知教訓:
            # saishuu_csv_kenshutsu_bi でも同事象)。UTC深夜0時の epoch millis に変換必須。
            try:
                from datetime import datetime as _dt, timezone as _tz
                ms = int(_dt.strptime(apply_date, "%Y-%m-%d")
                         .replace(tzinfo=_tz.utc).timestamp() * 1000)
                filters.append({"propertyName": "yingmuri", "operator": "EQ",
                                "value": str(ms)})
            except ValueError:
                pass  # 不正日付はフィルタに含めない (media+email/phone で照合)
        # メール or 電話 のどちらかが一致すれば重複。filterGroups は OR、
        # group内の filters は AND なので、共通条件+メール / 共通条件+電話 の2群にする。
        # 旧実装は「emailがあれば電話を見ない」だったため、同じ求人への応募でも
        # メール表記が揺れると別レコードになっていた (indeedemail のエイリアス等)。
        groups = []
        if em:
            groups.append({"filters": filters + [
                {"propertyName": "meeruadoresu", "operator": "EQ", "value": em}]})
        if ph:
            # 格納値は format_jp_phone 整形済のため、dedup検索も同形式で照合
            groups.append({"filters": filters + [
                {"propertyName": "denwabangou", "operator": "EQ", "value": ph}]})
        body = {
            "filterGroups": groups,
            "properties": ["hs_object_id"],
            "limit": 2,
        }
        r = self._post("/crm/v3/objects/0-421/search", body)
        if r.status_code >= 300:
            # ★検索に失敗したのに「重複なし」と見て作ると二重登録になる
            #   (429 を 3 回受けた場合など)。行のエラーにして次の回でやり直す。
            raise RuntimeError(f"重複の検索に失敗 (HTTP {r.status_code})")
        results = r.json().get("results", [])
        return results[0]["id"] if results else None

    def create_appointment(self, properties: dict) -> str:
        r = self._post("/crm/v3/objects/0-421", {"properties": properties})
        if r.status_code == 400 and "INVALID_PHONE_NUMBER" in r.text:
            # フォールバック: 電話が依然不正なら電話抜きで作成し備考へ退避 (レコード喪失防止)
            p2 = {k: v for k, v in properties.items() if k != "denwabangou"}
            note = p2.get("bikou_hiaringu", "")
            raw_phone = properties.get("denwabangou", "")
            p2["bikou_hiaringu"] = ((note + " / ") if note else "") + \
                f"電話番号(HubSpot形式不正で退避): {raw_phone}"
            r = self._post("/crm/v3/objects/0-421", {"properties": p2})
        r.raise_for_status()
        return r.json()["id"]

    def associate_appointment_to_listing(self, appointment_id: str, listing_id: str) -> None:
        body = [{"associationCategory": "USER_DEFINED",
                 "associationTypeId": ASSOC_TYPE_ID_APPT_TO_LISTING}]
        url = (f"{self.BASE}/crm/v4/objects/0-421/{appointment_id}"
               f"/associations/0-420/{listing_id}")
        r = self._requests.put(url, headers=self.headers, json=body, timeout=60)
        r.raise_for_status()

    def get_listing_ichijitaiou(self, listing_id: str) -> Optional[str]:
        """紐付く求人(LISTING)の一次対応フラグ(必要/不要)を取得。取得失敗はNone。"""
        try:
            url = (f"{self.BASE}/crm/v3/objects/0-420/{listing_id}"
                   f"?properties=ichijitaiounoumu_deforuto")
            r = self._requests.get(url, headers=self.headers, timeout=30)
            r.raise_for_status()
            return (r.json().get("properties") or {}).get("ichijitaiounoumu_deforuto")
        except Exception:  # noqa: BLE001
            return None

    def get_listing_owner(self, listing_id: str) -> Optional[str]:
        """紐付く求人(LISTING)の所有者(親取引から継承)を取得。取得失敗はNone。"""
        try:
            url = (f"{self.BASE}/crm/v3/objects/0-420/{listing_id}"
                   f"?properties=hubspot_owner_id")
            r = self._requests.get(url, headers=self.headers, timeout=30)
            r.raise_for_status()
            return (r.json().get("properties") or {}).get("hubspot_owner_id")
        except Exception:  # noqa: BLE001
            return None

    def update_appointment(self, appointment_id: str, properties: dict) -> None:
        """既存APPOINTMENTのプロパティ更新 (dup時の欠損補完用)。"""
        url = f"{self.BASE}/crm/v3/objects/0-421/{appointment_id}"
        r = self._requests.patch(url, headers=self.headers,
                                 json={"properties": properties}, timeout=30)
        r.raise_for_status()

    def get_appointment_props(self, appointment_id: str,
                              properties: list) -> dict:
        """既存APPOINTMENTの現在値取得 (dup補完の既存値保護判定用)。失敗は None。

        ★以前は失敗時に {} を返し、呼び出し側が全項目を「空」と見て補完の
          PATCH で既存の値を上書きしていた (既存値の保護が 429 で破れる)。
        """
        try:
            url = (f"{self.BASE}/crm/v3/objects/0-421/{appointment_id}"
                   f"?properties={','.join(properties)}")
            r = self._requests.get(url, headers=self.headers, timeout=30)
            r.raise_for_status()
            return r.json().get("properties") or {}
        except Exception:  # noqa: BLE001
            return None

    def get_appointment_props_strict(self, appointment_id: str,
                                     properties: list) -> dict:
        """現在値の取得。失敗は例外 (空と見て人の入力を上書きしないため)。"""
        url = (f"{self.BASE}/crm/v3/objects/0-421/{appointment_id}"
               f"?properties={','.join(properties)}")
        r = self._requests.get(url, headers=self.headers, timeout=30)
        r.raise_for_status()
        return r.json().get("properties") or {}

    def known_appointment_props(self) -> Optional[set]:
        """0-421 に実在するプロパティ名 (名前だけ)。1実行1回。取れなければ None。"""
        if not hasattr(self, "_known_props"):
            try:
                r = self._requests.get(f"{self.BASE}/crm/v3/properties/0-421",
                                       headers=self.headers, timeout=30)
                r.raise_for_status()
                self._known_props = {p["name"] for p in r.json().get("results", [])}
            except Exception:  # noqa: BLE001
                self._known_props = None
        return self._known_props

    def _read_deals(self, deal_ids: list) -> dict:
        """取引をまとめて読む {id: props}。失敗は {} (best-effort)。"""
        out: dict = {}
        ids = list(dict.fromkeys(str(x) for x in deal_ids if x))
        for i in range(0, len(ids), 100):
            try:
                r = self._requests.post(
                    f"{self.BASE}/crm/v3/objects/0-3/batch/read",
                    headers=self.headers,
                    json={"inputs": [{"id": x} for x in ids[i:i + 100]],
                          "properties": DEAL_READ_PROPS}, timeout=20)
                r.raise_for_status()
                for o in r.json().get("results", []):
                    out[str(o["id"])] = o.get("properties") or {}
            except Exception:  # noqa: BLE001
                pass
        return out

    def _deals_by_code(self, code: str) -> dict:
        """同じ取引先コードの納品管理PL取引 {id: props}。失敗は {}。"""
        try:
            r = self._requests.post(
                f"{self.BASE}/crm/v3/objects/0-3/search",
                headers=self.headers, json={"filterGroups": [{"filters": [
                    {"propertyName": DM.PROP_CODE, "operator": "EQ", "value": code},
                    {"propertyName": "pipeline", "operator": "EQ",
                     "value": DELIVERY_PIPELINE}]}],
                    "properties": DEAL_READ_PROPS, "limit": 100}, timeout=20)
            r.raise_for_status()
            return {str(o["id"]): o.get("properties") or {}
                    for o in r.json().get("results", [])}
        except Exception:  # noqa: BLE001
            return {}

    def _shop_is_shared(self, shop_id: str) -> bool:
        """店舗IDを別々の取引先コードの取引が持っているか。失敗時は True (安全側)。"""
        if not str(shop_id or "").strip():
            return False
        try:
            r = self._requests.post(
                f"{self.BASE}/crm/v3/objects/0-3/search",
                headers=self.headers, json={"filterGroups": [{"filters": [
                    {"propertyName": "hrhacker_shop_ids", "operator": "CONTAINS_TOKEN",
                     "value": str(shop_id).strip()},
                    {"propertyName": "pipeline", "operator": "EQ",
                     "value": DELIVERY_PIPELINE}]}],
                    "properties": [DM.PROP_CODE, "hrhacker_shop_ids"], "limit": 100},
                timeout=20)
            r.raise_for_status()
            deals = {str(o["id"]): o.get("properties") or {}
                     for o in r.json().get("results", [])}
        except Exception:  # noqa: BLE001
            return True
        return DM.is_shared_shop(shop_id, DM.shop_code_index(deals))

    def _resolve_deal_group(self, listing_id: str, media: str,
                            login_id: str) -> tuple:
        """求人に紐付く取引群を解決する → (取引ID一覧, {id: props})。

        HR/AW共通: LISTING→Deal の関連付けを辿る。
        AW で関連付けが無いとき: airwork_account_login_id → 管理用メールアドレス
            → Deal.kanri_mail_address で突合 (sync_ichijitaiou と同経路)。
        ★2026-10-02: 見つかった取引と**同じ取引先コード**の納品管理PL取引も
          群に加える (2026-10-01 MTG「関連取引すべて」)。求人が終わった取引に
          しか付いていなくても、生きている後継の取引から今の属性を取れる。
        取得失敗は ([], {}) (best-effort)。
        """
        ids: list = []
        try:
            a = self._requests.get(
                f"{self.BASE}/crm/v4/objects/0-420/{listing_id}/associations/0-3",
                headers=self.headers, timeout=20).json().get("results", [])
            ids = [str(x.get("toObjectId")) for x in a if x.get("toObjectId")]
        except Exception:  # noqa: BLE001
            pass
        deals = self._read_deals(ids) if ids else {}
        if not ids and "Air" in media and login_id:
            km = _aw_login_to_mail(login_id)
            if km:
                try:
                    r = self._requests.post(
                        f"{self.BASE}/crm/v3/objects/0-3/search",
                        headers=self.headers, json={"filterGroups": [{"filters": [
                            {"propertyName": "kanri_mail_address",
                             "operator": "EQ", "value": km}]}],
                            "properties": DEAL_READ_PROPS, "limit": 10},
                        timeout=20).json()
                    for o in r.get("results", []):
                        deals[str(o["id"])] = o.get("properties") or {}
                except Exception:  # noqa: BLE001
                    pass
        codes = {str(p.get(DM.PROP_CODE) or "").strip() for p in deals.values()}
        for c in sorted(codes - {""}):
            deals.update(self._deals_by_code(c))
        return list(deals), deals

    def _resolve_deal_props(self, listing_id: str, media: str,
                            login_id: str) -> dict:
        """取引群のうち「今の契約」(deal_master.latest_live) の取引プロパティ。"""
        ids, deals = self._resolve_deal_group(listing_id, media, login_id)
        did = DM.latest_live(ids, deals)
        return deals.get(did, {}) if did else {}

    def get_oubosaki_props(self, listing_id: str, media: str,
                           login_id: str, media_job_id: str) -> dict:
        """紐付く求人(LISTING)+取引(Deal)から、応募側の応募先求人情報11項目を構築。

        LISTING直読み8 + Deal経由3。HR URLは求人IDから個別URLを生成。
        best-effort: 取得失敗した項目は入れない(空で潰さない)。
        """
        props: dict = {}
        try:
            lp = self._requests.get(
                f"{self.BASE}/crm/v3/objects/0-420/{listing_id}?properties="
                "hs_name,shigotonaiyou,zhizhong,qinwude,kinmujikan,"
                "kinmukeitai,kyuuyokeitai,url_airwork,url_reclogi,id_shop_hrhakkaa,"
                "kinmuchi_juusho,todoufuken,shikuchouson,"
                f"{DM.LISTING_OWNER}",
                headers=self.headers, timeout=20).json().get("properties") or {}
        except Exception:  # noqa: BLE001
            lp = {}
        _m = [("hs_name", "oubosaki_kyuujin_title"),
              ("shigotonaiyou", "oubosaki_shigotonaiyou"),
              ("zhizhong", "oubosaki_shokushu"),
              ("qinwude", "oubosaki_kinmuchi"),
              ("kinmujikan", "oubosaki_kinmujikan"),
              ("kinmukeitai", "oubosaki_kinmukeitai"),
              ("kyuuyokeitai", "oubosaki_kyuuyokeitai")]
        for src, dst in _m:
            v = lp.get(src)
            if v:
                props[dst] = v
        # 地図用の応募先の住所 (2026-11-26): 求人票の住所と応募先勤務地の長いほう
        addr = _map_address.pick(_map_address.job_address(lp),
                                 props.get("oubosaki_kinmuchi"))
        if addr:
            props[_map_address.PROP_APPLICANT_JOB_ADDRESS] = addr
        # URL: HR=求人IDから個別URL生成 / AW=LISTINGのurl_airwork
        if media == "HRハッカー" and media_job_id:
            props["oubosaki_kyuujin_url"] = HR_JOB_URL_TMPL.format(media_job_id)
        elif media == RECLOGI_MEDIA:
            if lp.get("url_reclogi"):
                props["oubosaki_kyuujin_url"] = lp["url_reclogi"]
        elif lp.get("url_airwork"):
            props["oubosaki_kyuujin_url"] = lp["url_airwork"]
        # Deal経由3 + 1次対応(Deal直読み=sync_ichijitaiouの実行順序に依存しない)
        # + 一次対応8項目(暗黙知)。取引群は1回だけ解決して両方に使う。
        grp = self._current_deal_group(listing_id, media, login_id, lp)
        if grp:
            ids, deals = grp
            props.update(deal_current_props(ids, deals))
            props.update(anmokuchi_transfer_props(ids, deals))
            # 担当コンサルタント (文字項目) = 今の契約のコンサル担当の名前。決まらなければ入れない
            cid = consultant_owner_id(ids, deals) or ""
            cname = self.get_owner_full_name(cid)
            if cname:
                props["dandangkonsarutanto"] = cname
            # 応募獲得者 (2026-12-10) = 作成時点のコンサル担当。ユーザー項目なので有効なユーザーだけ
            #   (無効な ID を入れると応募の作成ごと断られる)。あとで変えない (sync_consultant も空のときだけ)
            act = self._active_owners() if cid else None
            if cid and act and cid in act:
                props["oubo_kakutokusha"] = cid
        return props

    def _current_deal_group(self, listing_id: str, media: str, login_id: str,
                            lp: Optional[dict] = None) -> Optional[tuple]:
        """求人の「今の契約」を選ぶ取引群 (取引ID一覧, {id: props})。決まらなければ None。

        応募先求人情報・担当者・コンサル担当で同じ取引群を使う。同じクライアントの中では
        求人ごとに 1 回だけ解決する (応募 1 件で何度も読まない)。
        """
        cache = self.__dict__.setdefault("_deal_group_cache", {})
        key = (str(listing_id), media or "", login_id or "")
        if key in cache:
            return cache[key]
        if lp is None:
            try:
                lp = self._requests.get(
                    f"{self.BASE}/crm/v3/objects/0-420/{listing_id}?properties="
                    f"id_shop_hrhakkaa,{DM.LISTING_OWNER}",
                    headers=self.headers, timeout=20).json().get("properties") or {}
            except Exception:  # noqa: BLE001
                return None    # 読めなかったときは覚えない
        ids, deals = self._listing_deal_group(lp, listing_id, media, login_id)
        grp = (ids, deals) if ids else None
        cache[key] = grp
        return grp

    def _listing_deal_group(self, lp: dict, listing_id: str, media: str,
                            login_id: str) -> tuple:
        """求人の「今の契約」を選ぶ元になる取引群 → (取引ID一覧, {id: props})。
        決められないときは ([], {})。キャッシュは _current_deal_group が持つ。"""
        # ★求人に持ち主コードが判定済み (resolve_listing_owner・2026-10-05) なら、
        #   そのコードの取引群を使う。店舗IDの共有は関係ない。
        owner = (lp.get(DM.LISTING_OWNER) or "").strip()
        if owner:
            deals = self._deals_by_code(owner)
            return list(deals), deals
        # ★店舗IDを別会社と共有している求人は、どの会社の契約か決まらない。
        #   別会社の取引名・要否・一次対応の条件・担当者を入れるより、空で人に回す。
        if self._shop_is_shared(lp.get("id_shop_hrhakkaa")):
            return [], {}
        ids, deals = self._resolve_deal_group(listing_id, media, login_id)
        if DM.spans_codes(ids, deals):
            # 別会社の取引に同時に紐付いている / 管理用メールを別会社と共有
            return [], {}
        return ids, deals

    def _active_owners(self) -> Optional[set]:
        """有効なユーザーの ID (owners API が既定で返すもの)。取れなければ None。"""
        if "_active_owner_ids" in self.__dict__:
            return self._active_owner_ids
        out: set = set()
        params: dict = {"limit": 100}
        try:
            while True:
                r = self._requests.get(f"{self.BASE}/crm/v3/owners",
                                       headers=self.headers, params=params, timeout=30)
                r.raise_for_status()
                d = r.json()
                out |= {str(o.get("id")) for o in d.get("results", []) if o.get("id")}
                after = (d.get("paging") or {}).get("next", {}).get("after")
                if not after:
                    break
                params["after"] = after
        except Exception:  # noqa: BLE001
            return None        # 次の呼び出しで取り直す
        self._active_owner_ids = out
        return out

    def get_deal_owner(self, listing_id: str, media: str, login_id: str) -> Optional[str]:
        """応募の担当者 = 求人に紐付く取引群の「今の契約」(latest_live) の担当者。

        2026-11-12 ユーザー指示: 求人レコードの担当者ではなく、取引をその都度読む。
        求人の担当者は夜の同期でしか取引に追いつかないため、新しい求人では空、
        取引の担当替えの直後は古い人になっていた。
        決まらない (取引群が決まらない・担当者が空・無効なユーザー・一覧が取れない) ときは None
        (無効なユーザーを書くと作成ごと失敗しうるので書かない)。
        """
        if not listing_id:
            return None
        grp = self._current_deal_group(listing_id, media, login_id)
        if not grp:
            return None
        ids, deals = grp
        did = DM.latest_live(ids, deals)
        ow = str((deals.get(did) or {}).get("hubspot_owner_id") or "").strip() if did else ""
        if not ow:
            return None
        active = self._active_owners()
        return ow if active and ow in active else None

    def get_listing_consultant(self, listing_id: str, media: str = "",
                               login_id: str = "") -> Optional[str]:
        """求人の「今の契約」(応募へ取引名を写すのと同じ latest_live) のコンサル担当 (owner ID)。
        決まらない・空・取得失敗は None。"""
        grp = self._current_deal_group(listing_id, media, login_id)
        if not grp:
            return None
        ids, deals = grp
        did = DM.latest_live(ids, deals)
        return (str(deals[did].get("consultant") or "").strip() or None) if did else None

    def _owner_record(self, owner_id: str) -> Optional[dict]:
        """owners API の1件。同じ owner は1実行1回だけ引く。無効化されたユーザーも引く。取れなければ None。"""
        cache = self.__dict__.setdefault("_owner_rec", {})
        oid = str(owner_id or "").strip()
        if not oid:
            return None
        if oid not in cache:
            cache[oid] = None
            for archived in ("false", "true"):
                try:
                    r = self._requests.get(
                        f"{self.BASE}/crm/v3/owners/{oid}?idProperty=id&archived={archived}",
                        headers=self.headers, timeout=20)
                except Exception:  # noqa: BLE001
                    break
                if r.status_code == 200:
                    cache[oid] = r.json()
                    break
                if r.status_code != 404:
                    break
        return cache[oid]

    def get_owner_full_name(self, owner_id: str) -> Optional[str]:
        """owner の「姓名」。取れなければ None。"""
        rec = self._owner_record(owner_id)
        return owner_display_name(rec) if rec else None

    def get_owner_last_name(self, owner_id: str) -> Optional[str]:
        """owner の姓。取れなければ None (取得とキャッシュは _owner_record)。"""
        rec = self._owner_record(owner_id)
        return (str(rec.get("lastName") or "").strip() or None) if rec else None

    # ---- リクロジの求人を作って取引に付けるための読み書き (2026-10-20) ----
    def read_listing(self, listing_id: str, properties: list) -> dict:
        """求人のプロパティ。取れなければ {}。"""
        try:
            r = self._requests.get(
                f"{self.BASE}/crm/v3/objects/0-420/{listing_id}"
                f"?properties={','.join(properties)}", headers=self.headers, timeout=20)
            r.raise_for_status()
            return r.json().get("properties") or {}
        except Exception:  # noqa: BLE001
            return {}

    def get_listing_deals(self, listing_id: str) -> list:
        """求人に紐付く取引ID (昇順)。取れなければ []。"""
        try:
            a = self._requests.get(
                f"{self.BASE}/crm/v4/objects/0-420/{listing_id}/associations/0-3",
                headers=self.headers, timeout=20).json().get("results", [])
        except Exception:  # noqa: BLE001
            return []
        return sorted({str(x.get("toObjectId")) for x in a if x.get("toObjectId")})

    def deals_with_shop(self, shop_id: str) -> dict:
        """納品管理PLで hrhacker_shop_ids に店舗IDを持つ取引 {id: props}。失敗は例外。"""
        r = self._requests.post(
            f"{self.BASE}/crm/v3/objects/0-3/search", headers=self.headers,
            json={"filterGroups": [{"filters": [
                {"propertyName": "hrhacker_shop_ids", "operator": "CONTAINS_TOKEN",
                 "value": str(shop_id).strip()},
                {"propertyName": "pipeline", "operator": "EQ", "value": DELIVERY_PIPELINE}]}],
                "properties": DEAL_READ_PROPS, "limit": 100}, timeout=20)
        r.raise_for_status()
        return {str(o["id"]): o.get("properties") or {} for o in r.json().get("results", [])}

    def deals_by_code(self, code: str) -> dict:
        return self._deals_by_code(code)

    def owner_is_active(self, owner_id: str) -> bool:
        """有効なユーザーか (owners API の archived=false で引けるか)。"""
        try:
            r = self._requests.get(
                f"{self.BASE}/crm/v3/owners/{owner_id}?idProperty=id&archived=false",
                headers=self.headers, timeout=20)
            return r.status_code == 200
        except Exception:  # noqa: BLE001
            return False

    def create_listing(self, properties: dict) -> str:
        r = self._post("/crm/v3/objects/0-420", {"properties": properties})
        r.raise_for_status()
        return str(r.json()["id"])

    def associate_listing_deals(self, listing_id: str, deal_ids: list) -> int:
        """求人→取引の default 紐付け。作れた本数を返す (sync_deal_association と同じ作り方)。"""
        try:
            from . import sync_deal_association as SDA
        except ImportError:  # pragma: no cover
            import sync_deal_association as SDA  # type: ignore
        ok, _fail = SDA.associate_batch([(str(listing_id), str(d)) for d in deal_ids])
        return len(ok)

    def remove_appointment_listing(self, appointment_id: str, listing_id: str) -> None:
        r = self._requests.delete(
            f"{self.BASE}/crm/v4/objects/0-421/{appointment_id}/associations/0-420/{listing_id}",
            headers=self.headers, timeout=20)
        r.raise_for_status()

    def get_appointment_listings(self, appointment_id: str) -> list:
        """応募者に紐付く求人すべて (昇順)。取れなければ []。"""
        try:
            a = self._requests.get(
                f"{self.BASE}/crm/v4/objects/0-421/{appointment_id}/associations/0-420",
                headers=self.headers, timeout=20).json().get("results", [])
        except Exception:  # noqa: BLE001
            return []
        return sorted({str(x.get("toObjectId")) for x in a if x.get("toObjectId")})

    def get_appointment_listing(self, appointment_id: str) -> Optional[str]:
        """応募者に紐付く求人 (先頭1件)。無い・取得失敗は None。"""
        try:
            a = self._requests.get(
                f"{self.BASE}/crm/v4/objects/0-421/{appointment_id}/associations/0-420",
                headers=self.headers, timeout=20).json().get("results", [])
        except Exception:  # noqa: BLE001
            return None
        ids = sorted(str(x.get("toObjectId")) for x in a if x.get("toObjectId"))
        return ids[0] if ids else None


    def copy_listing_note(self, listing_id: str,
                          appointment_id: str) -> Optional[str]:
        """②LISTINGの暗黙知テンプレNote本文を応募へ複製 (best-effort)。

        失敗はサイレントにせず warn 出力する ([[feedback_always_report_execution_result]])。
        """
        try:
            try:  # INT-01: script実行/パッケージ両対応の二重import
                from scripts.job_application_sync.notes import (
                    copy_listing_note_to_appointment)
            except ImportError:
                from notes import copy_listing_note_to_appointment
            token = self.headers["Authorization"].split(" ", 1)[1]
            return copy_listing_note_to_appointment(
                listing_id, appointment_id, dry_run=False, token=token)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] ②Note複製 失敗 listing={listing_id} "
                  f"appt={appointment_id}: {e}", flush=True)
            return None


# ============================================================================
# 正規化ヘルパ
# ============================================================================
def normalize_phone(s: str) -> str:
    """電話番号: 数字のみ抽出。空文字は空のまま。"""
    if not s:
        return ""
    return re.sub(r"\D", "", str(s))


def format_jp_phone(s: str) -> str:
    """HubSpot電話型(denwabangou)が受理する国番号付き E.164 形式へ整形.

    2026-07-07 実書込テストで判明: HubSpot denwabangou は国番号(+81)必須。
    国内形式(080-1234-5678 / 08012345678)は INVALID_PHONE_NUMBER で400、
    フォールバックで電話がドロップされ全応募の電話が消えていた → +81 に修正。
    - 0始まり 10/11桁 → 先頭0を除き +81 を付与 (E.164)  例 08012345678 → +818012345678
    - 既に 81始まり → + を付与
    - それ以外は原文 strip (冪等)
    """
    digits = re.sub(r"\D", "", str(s or ""))
    if not digits:
        return str(s or "").strip()
    if digits.startswith("0") and len(digits) in (10, 11):
        return "+81" + digits[1:]
    if digits.startswith("81") and len(digits) in (11, 12):
        return "+" + digits
    return str(s or "").strip()


def normalize_email(s: str) -> str:
    if not s:
        return ""
    return str(s).strip().lower()


def normalize_media(s: str) -> str:
    """媒体名を oubobaitaimei enum 正規値に。未マッチは原文 strip 返却。"""
    if not s:
        return "未設定"
    raw = str(s).strip()
    if raw in OUBO_BAITAI_VALUES:
        return raw
    low = raw.lower().replace(" ", "")
    return MEDIA_NAME_ALIAS.get(low, raw)


_PREFS = ("北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県",
          "茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県",
          "新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県", "岐阜県",
          "静岡県", "愛知県", "三重県", "滋賀県", "京都府", "大阪府", "兵庫県",
          "奈良県", "和歌山県", "鳥取県", "島根県", "岡山県", "広島県", "山口県",
          "徳島県", "香川県", "愛媛県", "高知県", "福岡県", "佐賀県", "長崎県",
          "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県")
# 市区町村: 「〇〇郡△△町」は郡ごと1単位。政令市の「〇〇市△△区」は市まで。
_CITY_RE = re.compile(r"^(.+?郡.+?[町村]|.+?[市区町村])")


def split_jp_address(addr: str) -> tuple[str, str, str]:
    """日本の住所文字列を (都道府県, 市区町村, 以下住所) に分割 (AW用ベストエフォート)。

    都道府県が先頭に無い場合は空、市区町村が切り出せない場合は残り全部を以下住所へ
    (誤分割で情報を失わない方針)。"""
    addr = (addr or "").strip()
    if not addr:
        return "", "", ""
    pref = next((p for p in _PREFS if addr.startswith(p)), "")
    rest = addr[len(pref):].strip()
    m = _CITY_RE.match(rest)
    if m:
        return pref, m.group(1), rest[m.end():].strip()
    return pref, "", rest


def normalize_gender(s: str) -> str:
    """性別を enum 正規値 (男/女/その他/未回答) に。不明値は空 (送信しない)。"""
    v = (s or "").strip()
    if v in ("男", "男性"):
        return "男"
    if v in ("女", "女性"):
        return "女"
    if v in ("その他", "未回答"):
        return v
    return ""


def compute_age(birthdate_iso: str, on_date_iso: str) -> str:
    """生年月日(YYYY-MM-DD)から on_date 時点の満年齢。計算不能は空。"""
    try:
        b = datetime.strptime(birthdate_iso, "%Y-%m-%d")
        o = datetime.strptime(on_date_iso, "%Y-%m-%d")
        age = o.year - b.year - ((o.month, o.day) < (b.month, b.day))
        return str(age) if 0 <= age <= 120 else ""
    except (ValueError, TypeError):
        return ""


def normalize_date(s: str) -> str:
    """応募日: YYYY-MM-DD で返す。失敗時は原文 strip 返却。"""
    if not s:
        return ""
    raw = str(s).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日", "%Y.%m.%d",
                "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):  # 実媒体CSVの応募日時 (時刻付き)
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return raw


# ============================================================================
# CSV 読込
# ============================================================================
APPLY_TIME_LOG = Path("data/job_application_sync/apply_time_log.jsonl")


def append_apply_time_log(csv_path, log_path=None) -> int:
    """生CSVから応募日時(時刻付き)だけを抽出して jsonl へ追記する。

    なぜ必要か (2026-08-05):
      媒体CSVの「応募日時」は秒まで持つが、normalize_date() が日付へ切り捨てる
      ため HubSpot 側に時刻が残らない。一次対応のリソースを応募が実際に来る
      曜日・時間帯へ配置するには時刻が要るので、取込のついでに記録しておく。
      (data/ 配下は Actions cache で永続化される。scratchpad は run 終了で消える)

    記録するのは日時・媒体・応募IDのみ。**氏名/電話/メール等のPIIは書かない**
    (本番リポはPUBLIC)。同一応募IDは再追記しない (冪等)。

    Returns: 追記した件数
    """
    log = Path(log_path) if log_path else APPLY_TIME_LOG
    try:
        raw_rows: list[dict] = []
        for enc in ("utf-8-sig", "cp932", "utf-8"):
            try:
                with open(csv_path, encoding=enc, newline="") as f:
                    raw_rows = list(csv.DictReader(f))
                break
            except UnicodeDecodeError:
                continue
        if not raw_rows:
            return 0
        media = detect_media_from_header(raw_rows[0].keys()) or ""
        # 生ヘッダのまま「応募日時」を読む (変換後は日付へ潰れるため変換前に取る)
        col = next((c for c in ("応募日時", "応募受付日時")
                    if c in raw_rows[0]), None)
        if not col:
            return 0
        idcol = next((c for c in ("応募ID", "応募者ID") if c in raw_rows[0]), None)
        seen = set()
        if log.exists():
            with log.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        seen.add(json.loads(line).get("id") or "")
                    except Exception:  # noqa: BLE001 — 壊れ行は無視して継続
                        continue
        added = 0
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as f:
            for r in raw_rows:
                dt = str(r.get(col) or "").strip()
                if not dt or len(dt) <= 10:      # 日付のみ = 時刻なしは記録しない
                    continue
                rid = str(r.get(idcol) or "").strip() if idcol else ""
                if rid and rid in seen:
                    continue
                if rid:
                    seen.add(rid)
                f.write(json.dumps({"id": rid, "media": media, "dt": dt},
                                   ensure_ascii=False) + "\n")
                added += 1
        return added
    except Exception:  # noqa: BLE001 — 分析用の副産物。本流を絶対に止めない
        return 0


def load_applicants_csv(path: Path) -> list[ApplicantRow]:
    """応募CSVを読込み、正規化済 ApplicantRow リストを返す。

    エンコーディングは utf-8-sig strict → 失敗なら cp932 の順で自動判定
    (AW=UTF-8 BOM / HR=Shift-JIS 実物確認済 2026-07-03)。

    ヘッダが実媒体CSVの生ヘッダ (HRハッカー/AirWORK) なら汎用スキーマに
    変換してから処理する。汎用ヘッダなら従来通り。後段 (run_import 等) は無改変。
    """
    raw_rows: list[dict] = []
    last_err: Optional[Exception] = None
    for enc in ("utf-8-sig", "cp932", "utf-8"):
        try:
            with open(path, encoding=enc, newline="") as f:
                raw_rows = list(csv.DictReader(f))
            break
        except UnicodeDecodeError as e:
            last_err = e
            continue
    else:
        raise RuntimeError(f"CSV decode failed: {last_err}")

    if raw_rows:
        raw_media = detect_media_from_header(raw_rows[0].keys())
        if raw_media is not None:
            raw_rows = _convert_raw_media_rows(raw_rows, raw_media)
        missing = [c for c in REQUIRED_CSV_COLS if c not in raw_rows[0]]
        if missing:
            raise ValueError(f"必須列が欠落: {missing} (実際の列: {list(raw_rows[0].keys())})")

    out = []
    for i, r in enumerate(raw_rows, start=2):  # 2 = header行を1としてデータ先頭
        def s(key):
            return str(r.get(key) or "").strip()
        apply_date = normalize_date(r.get("応募日"))
        birthdate = normalize_date(r.get("生年月日"))
        if len(birthdate) != 10:   # 失敗時は原文返却仕様のためISO形のみ採用
            birthdate = ""
        # 住所: HRは分離済み列 / AWは「住所全体」1フィールドをパース
        pref, city, addr_rest = s("都道府県"), s("市区町村"), s("以下住所")
        if not (pref or city or addr_rest) and s("住所全体"):
            pref, city, addr_rest = split_jp_address(s("住所全体"))
        age = s("年齢") if s("年齢").isdigit() else compute_age(birthdate, apply_date)
        hr_raw = r.get("__hr_raw") or {}
        out.append(ApplicantRow(
            name=s("応募者氏名"),
            kana=s("カナ"),
            phone=normalize_phone(r.get("電話")),
            email=normalize_email(r.get("メール")),
            apply_date=apply_date,
            media=normalize_media(r.get("媒体名")),
            media_job_id=s("媒体求人ID"),
            airwork_login_id=s("airwork_account_login_id"),
            raw_lineno=i,
            gender=normalize_gender(s("性別")),
            birthdate=birthdate,
            age=age,
            postal=s("郵便番号"),
            pref=pref if pref in _PREFS else "",
            city=city,
            addr_rest=addr_rest,
            hr_applicant_id=str(hr_raw.get(hrf.HR_ID_COLUMN) or "").strip(),
            extra=hrf.csv_extra_from_raw(hr_raw) if hr_raw else {},
        ))
    return out


# ============================================================================
# APPOINTMENT プロパティ構築
# ============================================================================
def strip_ichijitaiou_if_stale(props: dict, apply_date: str,
                               today: str = "") -> bool:
    """応募日が古ければ「一次対応の要否」を落とす。落としたら True。

    ★なぜ必要か (2026-08-07 実測で判明)
      AWの応募CSVは「その顧客の全応募(最大1000件)」を返す。したがって
      1社の取得に成功するたび、過去の応募がまとめて取り込まれる。
      実測: 見本製紙1社で32件・ミホン運輸1社で13件が同時に流入し、
            そのうち70件(72%)は応募日が8/01より前の過去分だった。

      一方で要否は取引の itijitaiou を**そのまま引き継ぐだけ**で、
      応募日を一切見ていなかった。itijitaiou=true の顧客を遡って
      取り込むと、何ヶ月も前の応募が全部「必要」になり、BPOの
      未対応キューに一気に積み上がる(現場が捌けない)。

      レコードは登録する(記録は残す)。要否だけ付けない=キューに入れない。
      新しい応募は従来どおり要否が付くので、日常運用は変わらない。

    Args:
        props: 作成予定のプロパティ(この場で書き換える)
        apply_date: 応募日 'YYYY-MM-DD'。空/不正な形式なら**落とさない**
                    (日付が読めないことを理由に対応対象から外さない)
        today: 判定基準日 'YYYY-MM-DD'。既定は実行日
    """
    if "ichijitaiounoumu" not in props:
        return False
    if not apply_date or len(apply_date) != 10:
        return False              # 日付不明 → 従来どおり(安全側=対応対象に残す)
    try:
        d = datetime.strptime(apply_date, "%Y-%m-%d").date()
        base = (datetime.strptime(today, "%Y-%m-%d").date() if today
                else datetime.now().date())
    except ValueError:
        return False              # 形式不正 → 落とさない
    if (base - d).days <= ICHIJITAIOU_MAX_AGE_DAYS:
        return False
    props.pop("ichijitaiounoumu", None)
    return True


def _yingmujinglu(media: str) -> str:
    """応募経路。求人媒体経由は job_board 固定、リクロジ (自社媒体) は RECLOGI_YINGMUJINGLU。"""
    return RECLOGI_YINGMUJINGLU if media == RECLOGI_MEDIA else "job_board"


def build_appointment_properties(
    row: ApplicantRow, *, linked: bool, ichijitaiou: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> dict:
    """ApplicantRow から APPOINTMENT 書込用プロパティを構築。

    linked=False (求人未特定) の場合:
      kokyakushiitotenkijoukyou="対象外" + bikou_hiaringu に「求人未特定」記録
    ichijitaiou: 紐付いた求人(LISTING)の ichijitaiounoumu_deforuto を引き継ぐ
      (必要/不要)。取引→求人で連動済のフラグを応募者に持たせる。
    """
    phone_fmt = format_jp_phone(row.phone)
    props = {
        "hs_appointment_name": row.name,
        "ouboshashimei": row.name,
        "ouboshashimei_kana": row.kana,
        "denwabangou": phone_fmt,
        # denwaseikika は書込黙殺 (読取専用/計算プロパティ、格納値None実測) のため送らない
        "meeruadoresu": row.email,
        "yingmuri": row.apply_date,
        "oubobaitaimei": row.media,
        # 媒体求人ID を応募求人メモに保持 (全応募)。求人が後から出来た時の
        # 再紐付けスイープ(applicant_sync --relink)がこの値でLISTINGを引く。
        "oubokyuujinmemo": row.media_job_id,
        # パイプライン初期ステージ = 応募管理/応募受付 (2026-07-27 ユーザー確定)。
        # 未設定だとボード表示のどの列にも現れず「登録されていない」ように見える。
        "hs_pipeline": APPLICANT_PIPELINE_ID,
        "hs_pipeline_stage": APPLICANT_STAGE_OUBOUKETSUKE,
        # 応募者属性 (2026-07-27: 分析用。住所は3分割=都道府県/市区町村/以下住所)
        "seibetsu": row.gender,
        "seinengappi": row.birthdate,
        "nenrei": row.age,
        "yuubinbangou": row.postal,
        "todoufuken": row.pref,
        "shikuchouson": row.city,
        "shikuchousonikajuusho": row.addr_rest,
        # 応募経路: 全応募が求人媒体経由のため job_board 固定 (媒体の詳細は
        # oubobaitaimei が保持。2026-07-27 ユーザー確定)
        "yingmujinglu": _yingmujinglu(row.media),
        # 応募開始(デフォルトカード表示用)。00:00 UTC=09:00 JST で日付ズレなし
        "hs_appointment_start": (f"{row.apply_date}T00:00:00Z"
                                 if len(row.apply_date) == 10 else ""),
    }
    # 担当者 = applicant_owner_id の結果 (HR は取引のコンサル担当、AirWork は取引の担当者、他は求人の所有者)。未特定時は未設定
    if owner_id:
        props["hubspot_owner_id"] = owner_id
    # 求人側の一次対応フラグ(必要/不要)を応募者に引き継ぐ。unset/None は入れない。
    if ichijitaiou in ("必要", "不要"):
        props["ichijitaiounoumu"] = ichijitaiou
    if not linked:
        # v0.2 §24 ガード: タイトル類似で勝手紐付けせず人間レビューへ
        props["kokyakushiitotenkijoukyou"] = "対象外"
        props["bikou_hiaringu"] = (
            f"求人未特定: 媒体={row.media} 媒体求人ID={row.media_job_id} "
            f"(applicant_import 取込時にLISTING検索ヒットゼロ。"
            f"v0.2 §24-1 §24-2 によりタイトル類似度等での自動紐付けは禁止。人間確認要。)"
        )
    # HRのCSV由来の追加項目 (hr_applicant_fields の対応表)。既存の項目は上書きしない
    for k, v in (row.extra or {}).items():
        props.setdefault(k, v)
    # 空文字プロパティは除外 (HubSpot側で「空書込で既存値消去」を避ける)
    return {k: v for k, v in props.items() if v != ""}


# ============================================================================
# 主要処理
# ============================================================================
def process_applicant(
    row: ApplicantRow, client: HubSpotClient, default_login_id: str = "",
    hold_job_ids: Optional[set] = None,
) -> ProcessResult:
    """1応募行を処理 (本体は _process_applicant)。HR固有の結びつけ情報を結果に付ける。

    hold_job_ids: 求人を取りに行っている最中の求人ID。HubSpot に求人が無ければ、
      応募を作らず status='held' で返す (求人ができた後の回で、紐付けて作る)。"""
    dropped: list = []
    if row.extra:
        # 0-421 に無いプロパティを書くとレコードごと拒否されるので、実在するものだけにする
        known = (client.known_appointment_props()
                 if hasattr(client, "known_appointment_props") else None)
        kept, dropped = hrf.filter_known_props(row.extra, known)
        row = replace(row, extra=kept)
    res = _process_applicant(row, client, default_login_id, hold_job_ids)
    res.hr_applicant_id = row.hr_applicant_id
    res.dropped_props = dropped
    return res


def _process_applicant(
    row: ApplicantRow, client: HubSpotClient, default_login_id: str = "",
    hold_job_ids: Optional[set] = None,
) -> ProcessResult:
    """1応募行を処理。LISTING検索 → 重複検出 → APPOINTMENT 作成 → Association。

    §24 ガード: 求人未特定時は Association を張らずに unlinked 扱い。
    default_login_id: CLI --login-id (AW時の client_code)。CSV行側の
    airwork_account_login_id が空のときのフォールバック。HR経路では使わない。
    """
    applicant_key = f"L{row.raw_lineno}:{row.name}/{row.phone}/{row.email}"

    # 1. LISTING検索 (媒体別)
    listing_id: Optional[str] = None
    unlinked_message = "LISTING検索ヒットゼロ → §24ガードに従いAssociation張らず"
    if row.media == "HRハッカー":
        if row.media_job_id:
            listing_id = client.search_listing_hr(row.media_job_id)
    elif row.media == RECLOGI_MEDIA:
        # リクロジ専用の求人 (id_reclogi)。媒体求人ID = リクロジ求人ID (2026-10-20)
        if row.media_job_id:
            listing_id = client.search_listing_reclogi(row.media_job_id)
    elif row.media == "AirWork":
        if row.media_job_id:
            login_id = row.airwork_login_id or default_login_id
            if login_id:
                # まず複合キー (id_airwork AND airwork_account_login_id) 検索
                listing_id = client.search_listing_aw(row.media_job_id, login_id)
            if not listing_id:
                # id_airwork 単独検索 + 一意性ガードでフォールバック。
                # login_id 無し時に加え、複合キーがミスした時もここに来る。
                # 理由(2026-07-23 実データ確定): AW応募CSVは airwork_account_login_id 列を
                # 持たず、応募側loginは bid(ログインID/メール)にフォールバックする一方、
                # LISTING側は client_code(数値, 例1584214)を保持 → 複合キーが構造的に不一致
                # (AW応募の99.7%が対象外化した主因)。id_airwork は AirWork 全体で一意なので
                # len==1 で §24 顧客横断誤紐付け防止を担保しつつ安全に紐付けできる。
                candidates = client.search_listing_aw_by_id(row.media_job_id)
                if len(candidates) == 1:
                    listing_id = candidates[0]
                elif len(candidates) >= 2:
                    # 顧客横断の誤紐付け絶対禁止 (v0.2 §24) → unlinked
                    unlinked_message = (
                        f"ambiguous: {len(candidates)} listings matched, login_id必須"
                    )
    # その他媒体は LISTING 検索仕様未確立 → 求人未特定扱いで unlinked

    # 2. 重複応募検出
    existing = client.find_existing_appointment(
        row.media, row.media_job_id, row.phone, row.email, apply_date=row.apply_date
    )
    if existing:
        # dup時バックフィル (2026-07-27, 2026-08-05 既存値保護に是正):
        # スキップでなく既存レコードの空欄属性を補完する。
        # ★空欄のみ★: 旧実装は無条件上書きだったが、HR通知メール経路とAW xlsx
        # 経路で住所の分割精度が異なり、後着の雑な分割が良い値を潰す実害が発生
        # (2026-08-05 ダイリク2件で実測)。既存値あり保護ルールに従い、
        # 値が入っている項目には触れない (手修正も保護される)。
        cand = {k: v for k, v in {
            "seibetsu": row.gender, "seinengappi": row.birthdate,
            "nenrei": row.age, "yuubinbangou": row.postal,
            "todoufuken": row.pref, "shikuchouson": row.city,
            "shikuchousonikajuusho": row.addr_rest,
            "ouboshashimei_kana": row.kana,
            "yingmujinglu": _yingmujinglu(row.media),
        }.items() if v}
        if listing_id:
            own = applicant_owner_id(client, listing_id, row.media,
                                     row.airwork_login_id or default_login_id)
            if own:
                cand["hubspot_owner_id"] = own
        fill = {}
        if row.extra:
            # HRの追加項目つき: 現在値を厳密に読む (読めなければ何も書かない)。
            # fill_empty は空のときだけ / hr_copy は違うときだけ更新 (空値は書かない)
            try:
                cur = client.get_appointment_props_strict(
                    existing, list(cand) + list(row.extra))
                fill = hrf.plan_property_updates({**cand, **row.extra}, cur)
            except Exception:  # noqa: BLE001
                fill = {}
        elif cand:
            cur = client.get_appointment_props(existing, list(cand))
            # 現在値が読めなければ何も書かない (空と見て上書きしない)
            fill = ({} if cur is None else
                    {k: v for k, v in cand.items()
                     if not str(cur.get(k) or "").strip()})
        if fill:
            try:
                client.update_appointment(existing, fill)
            except Exception:  # noqa: BLE001
                pass  # 補完はbest-effort (本流のdup判定は維持)
        return ProcessResult(
            status="skip_duplicate",
            applicant_key=applicant_key,
            media=row.media,
            media_job_id=row.media_job_id,
            listing_id=listing_id,
            appointment_id=existing,
            message=f"既存APPOINTMENT {existing} と (media, media_job_id, 電話, メール) 一致",
        )

    # ★2026-10-26 ユーザー指示「求人なしで入るのがだめ (基本的には)」:
    #   求人を取りに行っている最中なら、ここでは作らない。求人ができた後の回で紐付けて作る。
    #   取りに行っても求人が無い・待ちすぎた場合は、呼び出し側が hold から外すので従来どおり作る。
    if not listing_id and hold_job_ids and row.media_job_id in hold_job_ids:
        return ProcessResult(
            status="held", applicant_key=applicant_key,
            media=row.media, media_job_id=row.media_job_id,
            message="求人が HubSpot にまだ無いため、求人の取得を待って作る",
        )

    # 3. APPOINTMENT 作成 (紐付く求人の一次対応フラグ + 所有者 + 応募先求人情報を引き継ぐ)
    ichijitaiou = client.get_listing_ichijitaiou(listing_id) if listing_id else None
    owner_id = applicant_owner_id(client, listing_id, row.media,
                                  row.airwork_login_id or default_login_id)
    props = build_appointment_properties(
        row, linked=listing_id is not None, ichijitaiou=ichijitaiou,
        owner_id=owner_id)
    if listing_id:
        login_id = row.airwork_login_id or default_login_id
        props.update(client.get_oubosaki_props(
            listing_id, row.media, login_id, row.media_job_id))
    # ★古い応募には一次対応の要否を付けない (build/get_oubosaki の両経路の後で1回)
    strip_ichijitaiou_if_stale(props, row.apply_date)
    appt_id = client.create_appointment(props)

    # 4. Association (求人特定時のみ)
    if listing_id:
        client.associate_appointment_to_listing(appt_id, listing_id)
        # ②求人のピン留め暗黙知Noteを応募へ複製 (一次対応コーラー用, best-effort)
        note_copied = client.copy_listing_note(listing_id, appt_id)
        return ProcessResult(
            status="linked", applicant_key=applicant_key,
            media=row.media, media_job_id=row.media_job_id,
            listing_id=listing_id, appointment_id=appt_id,
            appointment_properties=props, note_copied=note_copied,
        )
    else:
        return ProcessResult(
            status="unlinked", applicant_key=applicant_key,
            media=row.media, media_job_id=row.media_job_id,
            listing_id=None, appointment_id=appt_id,
            appointment_properties=props,
            message=unlinked_message,
        )


def _dedup_keys_in_run(row: "ApplicantRow") -> list:
    """同一run内の重複検出キー。(媒体, 求人ID, 応募日, メール|電話) の2本。

    ★HubSpot の search はインデックス反映に数秒かかるため、**同じCSVに同じ人が
      2行入っていると、2件目の dedup 検索が1件目を見つけられない**。
      実測 (2026-07-26 瀬下達夫): 同一メール・同一求人IDのレコードが
      08:03:20 と 08:03:24 の **4秒差** で2件作られていた。
      APIに聞くのではなく、このrunで既に作ったキーを自分で覚えて弾く。
    """
    em = normalize_email(row.email)
    ph = format_jp_phone(row.phone) if row.phone else ""
    base = (row.media, str(row.media_job_id or ""), row.apply_date)
    out = []
    if em:
        out.append(base + ("email", em))
    if ph:
        out.append(base + ("phone", ph))
    return out


def run_import(
    rows: Iterable[ApplicantRow], client: HubSpotClient, default_login_id: str = "",
    hold_job_ids: Optional[set] = None,
) -> list[ProcessResult]:
    results = []
    seen_in_run: set = set()
    for row in rows:
        try:
            keys = _dedup_keys_in_run(row)
            if keys and any(k in seen_in_run for k in keys):
                results.append(ProcessResult(
                    status="skip_duplicate",
                    applicant_key=f"L{row.raw_lineno}:{row.name}",
                    media=row.media, media_job_id=row.media_job_id,
                    message="同一run内の重複 (HubSpot検索の反映待ちを回避)",
                ))
                continue
            results.append(process_applicant(row, client, default_login_id, hold_job_ids))
            seen_in_run.update(keys)
        except Exception as e:
            results.append(ProcessResult(
                status="error",
                applicant_key=f"L{row.raw_lineno}:{row.name}",
                media=row.media, media_job_id=row.media_job_id,
                message=f"{type(e).__name__}: {e}",
            ))
    return results


def summarize(results: list[ProcessResult]) -> dict:
    summary = {"total": len(results), "linked": 0, "unlinked": 0,
               "skip_duplicate": 0, "error": 0}
    for r in results:
        summary[r.status] = summary.get(r.status, 0) + 1
    # ②求人由来暗黙知Noteの複製実績を可視化 (linked のうち何件コピーできたか)
    linked = [r for r in results if r.status == "linked"]
    summary["note_copied"] = sum(1 for r in linked if r.note_copied)
    summary["note_copy_skipped_or_failed"] = sum(
        1 for r in linked if not r.note_copied)
    return summary


# ============================================================================
# CLI
# ============================================================================
def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="応募CSV → APPOINTMENT 取込 (WBS 1.11.9 B-1)")
    p.add_argument("--csv", required=True, type=Path, help="応募CSV path")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True,
                      help="既定。HubSpot書込なしでプラン出力。")
    mode.add_argument("--actual", dest="dry_run", action="store_false",
                      help="HubSpotへ実書込。")
    p.add_argument("--limit", type=int, default=None, help="先頭N行のみ処理")
    p.add_argument("--login-id", dest="login_id", default="",
                   help="AW時の client_code (例: 1658755)。LISTING の airwork_account_login_id 値。"
                        "CSV行側が空のときのフォールバック。無指定時は id_airwork 単独検索+一意性ガード。")
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    rows = load_applicants_csv(args.csv)
    if args.limit:
        rows = rows[:args.limit]

    if args.dry_run:
        client: HubSpotClient = DryRunClient()
        mode_label = "DRY-RUN"
    else:
        try:
            from dotenv import load_dotenv  # type: ignore
            load_dotenv(Path(__file__).resolve().parents[2] / ".env")
        except ImportError:
            pass
        token = os.environ.get("HUBSPOT_ACCESS_TOKEN")
        if not token:
            print("ERROR: HUBSPOT_ACCESS_TOKEN env var not set", file=sys.stderr)
            return 2
        client = RealHubSpotClient(token)
        mode_label = "ACTUAL"

    results = run_import(rows, client, default_login_id=args.login_id)
    summary = summarize(results)

    ts = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    log_path = log_dir / f"applicant_import_{ts}.json"
    log_path.write_text(
        json.dumps({
            "mode": mode_label,
            "csv": str(args.csv),
            "summary": summary,
            "results": [asdict(r) for r in results],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    unlinked = [asdict(r) for r in results if r.status == "unlinked"]
    if unlinked:
        unlinked_path = log_dir / f"unlinked_applicants_{ts}.json"
        unlinked_path.write_text(
            json.dumps(unlinked, ensure_ascii=False, indent=2), encoding="utf-8",
        )

    print(f"[{mode_label}] 応募 {summary['total']} 件処理 / "
          f"紐付け成功 {summary['linked']} / 求人未特定 {summary['unlinked']} / "
          f"重複skip {summary['skip_duplicate']} / error {summary['error']}")
    print(f"log: {log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
