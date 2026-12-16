"""로컬 Parquet 데이터 저장소 (동시 읽기 안전 + 원자적 갱신).

- 판매(sales): 누적 증분(최근 N일만 재적재 — 뒤늦은 환불/주문상태 변경 흡수). 재고/상품/고객: 스냅샷 교체.
- 저장 = cache/*.parquet, 원자적 교체(tmp 후 os.replace) → 읽는 도중 깨지지 않음.
- 읽기 = pd.read_parquet (파일 잠금 없음 → Streamlit·FastAPI·refresh.py 다중 프로세스 동시 OK).
- 필터 집계 = query(): 인메모리 DuckDB가 parquet를 직접 조회(잠금 없음) — FastAPI/즉시조회용.
- Databricks는 읽기 전용 소스. DuckDB 파일/단일 라이터 잠금 문제 없음(쓰기 권한도 불필요).
"""
from __future__ import annotations

import os
import json
import time
import datetime as dt

import pandas as pd

import db

CACHE = os.environ.get(
    "WAREHOUSE_CACHE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache"),
)
SALES_WINDOW_DAYS = 45

# 재고 스냅샷 원천 = 통합 원장 team.scm.stock(_detail) 하나. 매입+위탁 · 매장+센터 · 매시 갱신.
#   2026-11-14: 레거시 5원천(editorial/sap1700/raw_erp/mfs)과 ERP 이동 경로를 **제거**했다(INVENTORY_SOURCE 스위치도 삭제).
#   매입 이동도 SCM-HUB 에 적재되므로 ERP 를 함께 쓰면 이중 집계된다. 되돌려야 하면 git revert 로 한다.

_SNAPSHOTS = {
    "goods_master": db.load_goods_master,
    "inventory_pivot": db.load_inventory_pivot_unified,
    "inventory_goods": db.load_inventory_goods_unified,
    "inventory_store_long": db.load_inventory_store_long_unified,
    "target_daily": db.fetch_targets,   # 매장별 일 목표(gspread) — 목표 대비 실적 탭. 과거/미래 목표가 시트에서 수시 수정 → 전량 교체(증분 부적합).
    "ips": db.fetch_ips,                                # 통합 IPS 브랜드×구분(매입/위탁) — IPS 탭 전용
    "ips_goods": db.fetch_ips_goods,                    # 통합 IPS 상품단위(드릴다운) — IPS 탭 상품 드릴
    # 매장 이동 = SCM-HUB(매입+위탁) 이동 문서 + 브랜드 직납. 입고 지시·이동중·반출 예정·지시일 열을 함께 낸다.
    "store_moves": db.fetch_store_flow,
    # 상품별 재고 공백일(최근 7일 매장재고=0 일수) — 일별 재고이력 기반. 급상승/급락 딥다이브 재고 건강도용.
    "stock_gap": db.fetch_stock_gap,
}
# 증분(윈도우) 스냅샷 — {name: (fetch_fn, window_days)}. sales_date 기준 최근 N일만 재적재하고 과거는 보존.
# editorial_summary_v는 296만행(2023-10~) 전이력이라 매 daily마다 전체 재집계하면 느림 →
# 최근 90일만 재적재(과거는 _incremental이 유지). CP는 ~2개월 내 확정되므로 90일 윈도우면 최신성 충분.
# (전월/전년동월 비교용 과거 데이터는 보존되어 P&L 정확도 불변.)
_INCR_SNAPSHOTS = {
    "settlement": (db.fetch_settlement, 90),          # 순이익(Net Take)·CP 일자×매장×상품 — 판매 탭
    "settlement_option": (db.fetch_settlement_option, 90),  # 정산 상세 일자×매장×상품×옵션 — CSV 전용
    "settlement_daily": (db.fetch_settlement_daily, 90),    # 손익(P&L) 일자×매장×브랜드 — 손익 탭 전용
    # 국가별 GMV(일자×매장×국적×브랜드×컨셉) — 고객 탭. gross라 과거 셀 불변 → 최근 45일만 재적재.
    #   (최초 1회 또는 그레인 변경 시 _incremental이 full로 자동 마이그레이션.)
    "global_customer": (db.fetch_global_customer, 45),
    "customer": (db.load_customer, 90),       # 고객요약(성별·연령·회원) 일자×매장 — editorial 요약이라 ~2개월 변동 → 90일
    "footfall": (db.fetch_footfall, 45),       # 매장 입객수 일자×매장 — 카운터값 거의 불변 → 45일
}
# readiness(=앱 구동 가능)에서 제외하는 선택 스냅샷: 아직 캐시에 없어도 앱은 정상 동작하고,
# 다음 full 갱신(mode=full/rebuild) 때 생성되면 자동으로 뷰가 잡힌다(receipts와 동일 취급).
_OPTIONAL = {"target_daily", "footfall", "global_customer", "settlement", "settlement_option", "settlement_daily", "ips", "ips_goods", "store_moves", "stock_gap"}
_ALL = ["sales", *_SNAPSHOTS, *_INCR_SNAPSHOTS]
# DuckDB 뷰 생성 대상(=_ALL + 객단가용 영수증). receipts는 readiness(missing) 게이트에는 넣지 않아
# 기존 캐시만 있어도 앱이 동작하고, 판매 갱신/빌드 시 생성되면 자동으로 뷰가 잡힌다.
_VIEW_TABLES = [*_ALL, "receipts", "sales_option"]   # sales_option: 판매 CSV(옵션단위) — receipts처럼 readiness 비게이트


def _path(name: str) -> str:
    return os.path.join(CACHE, f"{name}.parquet")


def _write(df: pd.DataFrame, name: str, row_group_size: int | None = None):
    os.makedirs(CACHE, exist_ok=True)
    tmp = _path(name) + f".tmp{os.getpid()}"
    # row_group_size 지정 시 여러 row group으로 분할 → 정렬된 컬럼(sales_date)의 min/max 존맵으로
    # DuckDB가 날짜 범위 밖 row group을 스킵(예측 프루닝)한다. None이면 pyarrow 기본값.
    df.to_parquet(tmp, index=False, row_group_size=row_group_size)
    os.replace(tmp, _path(name))   # 원자적 교체


def read_json(name: str) -> dict:
    """CACHE(GCS FUSE)의 작은 JSON 설정 파일 읽기 (층 지정 등 사용자 입력). 없거나 오류면 {}.
       GCS FUSE는 bare open이 stale일 수 있어 stat로 메타 재검증 후 읽는다."""
    p = os.path.join(CACHE, f"{name}.json")
    try:
        os.stat(p)
    except OSError:
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def write_json(name: str, obj: dict):
    """CACHE(GCS FUSE)에 JSON 원자적 쓰기(tmp 후 os.replace) — 리프레시가 안 건드리는 별도 파일."""
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, f"{name}.json")
    tmp = p + f".tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, p)


def _meta_load() -> dict:
    p = os.path.join(CACHE, "_meta.json")
    try:
        os.stat(p)   # GCS FUSE: 명시적 stat로 메타 재검증 → 다른 인스턴스가 갱신한 최신 내용을 읽음(bare open은 stale 가능)
    except OSError:
        pass
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _meta_set(**kw):
    m = _meta_load()
    m.update(kw)
    os.makedirs(CACHE, exist_ok=True)
    # 원자적 교체(tmp→os.replace) — full 재빌드처럼 _meta_set이 연속 호출될 때, 다른 호출의
    # _meta_load가 '쓰는 도중(truncate)'을 읽어 {}로 오판→기존 키 유실되는 것을 방지.
    p = os.path.join(CACHE, "_meta.json")
    tmp = p + f".tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False)
    os.replace(tmp, p)


KST = dt.timezone(dt.timedelta(hours=9))  # Cloud Run 컨테이너 TZ=UTC라도 표시는 한국시간(KST)으로


def now_kst_min() -> str:
    """현재 KST 시각 'YYYY-MM-DDTHH:MM' (오프셋 미포함 — 프론트가 문자열 슬라이스로 표시)."""
    return dt.datetime.now(KST).strftime("%Y-%m-%dT%H:%M")


def today_kst() -> str:
    """오늘 날짜(KST) 'YYYY-MM-DD' — 일별 스냅샷 1회 판정 기준."""
    return dt.datetime.now(KST).strftime("%Y-%m-%d")


def _stamp() -> str:
    return now_kst_min()


# ------------------------------------------------------- 판매 (증분 누적)
def _incremental(name: str, fetch_fn, window_days: int, full: bool):
    """판매계열 테이블(sales/receipts)의 증분 갱신: 최근 window만 재적재, 과거는 유지.
       sales_date 컬럼 기준. (full=True 또는 파일 없으면 전체 재조회)"""
    p = _path(name)
    if full or not os.path.exists(p):
        df = fetch_fn(None)
        mode = "full"
    else:
        cur = pd.read_parquet(p)
        cur["sales_date"] = pd.to_datetime(cur["sales_date"])
        wm = cur["sales_date"].max().date()
        since = wm - dt.timedelta(days=window_days)
        new = fetch_fn(since.isoformat())                # 최근 window만 재조회
        # 스키마 변경(그레인/열 추가) 감지 — 과거 캐시에 없는 열이 새로 생기면 concat 시 과거행이
        #   NaN이 되어 그 열 필터가 과거구간에서 깨진다. 이땐 1회성 전량 재빌드로 안전하게 마이그레이션.
        if set(new.columns) - set(cur.columns):
            df = fetch_fn(None)
            mode = "full(schema change)"
        else:
            keep = cur[cur["sales_date"].dt.date < since]    # window 밖(과거)은 그대로 유지
            df = pd.concat([keep, new], ignore_index=True)   # window 교체 → 중복 불가
            mode = f"incremental(since {since})"
    # 구 parquet(sgn 컬럼 없던 시절)과 증분 concat 시 과거행 sgn=NaN → 전부 주문행이므로 1로 보정.
    #   (과거 날짜 환불행은 window 밖이라 없음. net 소비처는 최근 window만 보므로 영향 없음.
    #    전 기간 정확 net이 필요하면 full 리프레시로 전체 환불행 재적재.)
    if "sgn" in df.columns:
        df["sgn"] = pd.to_numeric(df["sgn"], errors="coerce").fillna(1).astype("int64")
    # sales_date로 정렬 후 저장 → parquet row group이 날짜순 클러스터링되어(아래 row_group_size와 함께)
    # 날짜 범위 필터가 관련 row group만 스캔(존맵 프루닝). 거의 모든 조회가 기간 필터를 쓰므로 체감 큼.
    if "sales_date" in df.columns:
        df = df.sort_values("sales_date", kind="stable").reset_index(drop=True)
    _write(df, name, row_group_size=128_000)
    return df, mode


def refresh_sales(window_days: int = SALES_WINDOW_DAYS, full: bool = False) -> dict:
    df, mode = _incremental("sales", db.fetch_sales, window_days, full)
    rdf, _ = _incremental("receipts", db.fetch_receipts, window_days, full)  # 객단가용 영수증 집계
    # sales_option(판매 CSV 옵션단위)은 부가 캐시 — 실패해도 core 판매 갱신을 막지 않도록 격리.
    so_n = -1
    try:
        sodf, _ = _incremental("sales_option", db.fetch_sales_option, window_days, full)
        so_n = int(len(sodf))
    except Exception as e:
        import logging as _lg
        _lg.error("sales_option refresh failed (core sales unaffected): %s", e)
    mx = str(pd.to_datetime(df["sales_date"]).max().date())
    ts = db.sales_latest_ts()   # 가장 최근 거래 시각(원천 timestamp)
    _meta_set(sales_refreshed_at=_stamp(), sales_max_date=mx, sales_max_ts=ts,
              sales_rows=int(len(df)), receipts_rows=int(len(rdf)), sales_option_rows=so_n)
    return {"mode": mode, "rows": int(len(df)), "receipts": int(len(rdf)),
            "sales_option": so_n, "max_date": mx, "max_ts": ts}


# ------------------------------------------------------- 스냅샷 (전체 교체)
def refresh_snapshot(name: str) -> int:
    df = _SNAPSHOTS[name]()
    _write(df, name)
    kw = {f"{name}_refreshed_at": _stamp()}
    if "data_date" in getattr(df, "attrs", {}):   # 스냅샷 자체의 기준일(예: 재고 ord_state_date)
        kw[f"{name}_data_date"] = df.attrs["data_date"]
    if name == "inventory_pivot":                 # 점재고 기준(available=가용 / total=총 보유) — 화면 표기용. 레거시 로더는 total.
        kw["inventory_pivot_basis"] = getattr(df, "attrs", {}).get("stock_basis", "total")
    _meta_set(**kw)
    return len(df)


# 야간 full(refresh_all)에서 제외하는 무거운 스냅샷 — 별도 스케줄러 잡이 mode=snap 으로 갱신.
# (IPS는 웜 ~10분이라 동기 full HTTP의 Cloud Run 요청 타임아웃을 압박 → core 리프레시와 분리)
_DECOUPLED = {"ips", "ips_goods", "store_moves"}   # 무거운 원천 → 메인 --snapshots에서 제외, 독립 갱신(refresh --stock)

# 재고 REFRESH(refresh.py --stock / refresh-stock.yml)가 갱신하는 스냅샷.
#   재고 피벗 3종(매시 원장, 수십 초) + 매장 이동(SCM-HUB). 구 위탁 실시간 뷰(scm_store_stock, 5~15분)는 원장이 대체해 제거했다.
STOCK_REFRESH_NAMES = ["inventory_pivot", "inventory_goods", "inventory_store_long", "store_moves"]


def refresh_snapshots(full: bool = False) -> dict:
    # 스냅샷별 소요시간을 stdout에 남겨 어느 것이 느린지 로그로 드러나게(리프레시 병목 진단).
    import time as _t
    out = {}
    for n in _SNAPSHOTS:
        if n in _DECOUPLED:
            continue
        t0 = _t.time()
        rows = refresh_snapshot(n)
        print(f"    [snap] {n}: {rows} rows in {_t.time() - t0:.1f}s", flush=True)
        out[n] = rows
    # 증분 스냅샷 — 최근 window_days만 재적재(과거 보존). full=True면 전이력 재적재.
    for n, (fn, w) in _INCR_SNAPSHOTS.items():
        t0 = _t.time()
        df, mode = _incremental(n, fn, w, full)
        print(f"    [snap] {n}: {len(df)} rows in {_t.time() - t0:.1f}s ({mode})", flush=True)
        out[n] = len(df)
    return out


def refresh_named(names: list[str], full: bool = False) -> dict:
    """지정 스냅샷만 교체(전체 full 없이). 무거운/증분 스냅샷을 야간 full과 분리해 독립 갱신.
       _SNAPSHOTS(전체교체)와 _INCR_SNAPSHOTS(증분) 둘 다 지원. 알 수 없는 이름은 무시."""
    out = {}
    for n in names:
        if n in _SNAPSHOTS:
            out[n] = refresh_snapshot(n)
        elif n in _INCR_SNAPSHOTS:
            fn, w = _INCR_SNAPSHOTS[n]
            df, _ = _incremental(n, fn, w, full)
            out[n] = len(df)
    return out


def refresh_all(full: bool = False) -> dict:
    out = {"sales": refresh_sales(full=full)}
    out.update(refresh_snapshots(full=full))
    return out


# ------------------------------------------------------- 상태
def missing() -> list[str]:
    return [n for n in _ALL if n not in _OPTIONAL and not os.path.exists(_path(n))]


def is_ready() -> bool:
    return not missing()


# ------------------------------------------------------- 사용자별 화면 설정(뷰)
#   표의 열 너비·순서·숨김·정렬·고정을 계정별로 보관한다. 캐시(GCS)에 작은 JSON 으로 두므로
#   인스턴스가 바뀌어도, 폰에서 로그인해도 같은 뷰가 나온다. 데이터가 아니라 개인 설정이라 갱신과 무관.
_PREFS_MAX_BYTES = 256 * 1024          # 계정당 상한 — 표가 늘어도 수십 KB 수준이라 넉넉하다


def _prefs_name(user: str) -> str:
    """계정명 → 파일명. 경로 조작·이상문자 차단(영숫자 . _ - 만 남기고, 빈 값이면 거부)."""
    safe = "".join(c for c in (user or "") if c.isalnum() or c in "._-")[:64]
    if not any(c.isalnum() for c in safe):      # '..' 같은 점만 남은 값 거부(영숫자 1자 이상 필수)
        raise ValueError("invalid user")
    return f"prefs_{safe}"


def read_prefs(user: str) -> dict:
    try:
        return read_json(_prefs_name(user))
    except ValueError:
        return {}


def write_prefs(user: str, obj: dict) -> None:
    if not isinstance(obj, dict):
        raise ValueError("prefs must be an object")
    if len(json.dumps(obj, ensure_ascii=False).encode()) > _PREFS_MAX_BYTES:
        raise ValueError("prefs too large")
    write_json(_prefs_name(user), obj)


# ------------------------------------------------------- 재고 REFRESH 진행 상태
#   재고 REFRESH 는 GitHub Actions(refresh-stock.yml)에서 수 분간 돌아 서버 프로세스에 흔적이 없다.
#   → 버튼이 요청 시각을 캐시(GCS)에 적어두고, 스냅샷 parquet 의 mtime 이 그 시각을 넘으면 '완료'로 본다.
#   (인스턴스가 scale-to-zero 로 죽어도, 다른 인스턴스가 받아도 동일하게 판정된다.)
_STOCK_REFRESH_TIMEOUT_SEC = 30 * 60     # 이 시간을 넘기면 실패/유실로 보고 '시간 초과' 표기


def mark_stock_refresh_requested(by: str = "") -> None:
    """재고 REFRESH 버튼이 워크플로를 띄운 순간을 기록(진행 상태 판정 기준점)."""
    write_json("stock_refresh", {"requested_epoch": time.time(),
                                 "requested_at": now_kst_min(), "by": by})


def stock_refresh_state() -> dict:
    """{state: ''|'running'|'done'|'timeout', requested_at, finished_at, elapsed_min}.
       done/timeout 판정 = STOCK_REFRESH_NAMES 파켓 mtime 이 요청 시각 이후인가."""
    j = read_json("stock_refresh")
    req = j.get("requested_epoch")
    if not req:
        return {"state": ""}
    done = []
    for nm in STOCK_REFRESH_NAMES:
        try:
            done.append(os.path.getmtime(_path(nm)))
        except OSError:
            done.append(0.0)
    finished = min(done)                      # 전부 새로 써졌을 때만 완료
    out = {"requested_at": j.get("requested_at"), "by": j.get("by") or ""}
    if finished >= req:
        out["state"] = "done"
        out["finished_at"] = dt.datetime.fromtimestamp(max(done), KST).strftime("%Y-%m-%dT%H:%M")
    elif time.time() - req > _STOCK_REFRESH_TIMEOUT_SEC:
        out["state"] = "timeout"
    else:
        out["state"] = "running"
    out["elapsed_min"] = int((time.time() - req) // 60)
    return out


def _mtime_kst(name: str) -> str | None:
    """캐시 parquet 파일의 실제 수정시각(KST 'YYYY-MM-DDTHH:MM'). = 실제 갱신 시각."""
    try:
        return dt.datetime.fromtimestamp(os.path.getmtime(_path(name)), KST).strftime("%Y-%m-%dT%H:%M")
    except OSError:
        return None


def status() -> dict:
    m = _meta_load()
    m["missing"] = missing()
    # 신선도 라벨을 실제 캐시 파일에서 직접 도출 → _meta.json이 마운트 캐시로 stale해도 항상 정확.
    # (갱신시각 = parquet 파일 mtime, 판매 데이터일 = 캐시 라이브 MAX)
    for nm, key in (("sales", "sales_refreshed_at"),
                    ("inventory_pivot", "inventory_pivot_refreshed_at"),
                    ("store_moves", "store_moves_refreshed_at"),           # 〃 STO 이동/이력
                    ("customer", "customer_refreshed_at"),
                    ("goods_master", "goods_master_refreshed_at")):
        t = _mtime_kst(nm)
        if t:
            m[key] = t
    st = stock_refresh_state()               # 재고 REFRESH 진행/완료 (GitHub Actions)
    m["stock_refresh"] = st
    m["refreshing_stock"] = st.get("state") == "running"
    try:
        d = query("SELECT CAST(max(sales_date) AS DATE) d FROM sales").iloc[0]["d"]
        if d is not None:
            m["sales_max_date"] = str(d)[:10]   # 'YYYY-MM-DD' (Timestamp의 시각부 제거)
    except Exception:
        pass
    return m


# ------------------------------------------------------- 읽기 (pandas, mtime 캐시)
# parquet를 매 요청 재파싱하지 않도록 프로세스 메모리에 캐시(파일 mtime 바뀌면 자동 갱신).
# 반환 df는 공유본 → 호출부는 변형 전 .copy()/필터로 새 프레임 생성할 것.
import threading

_pcache: dict = {}        # name -> (mtime, df)
_pcache_lock = threading.Lock()


def _read_cached(name: str, post=None) -> pd.DataFrame:
    p = _path(name)
    m = os.path.getmtime(p)
    with _pcache_lock:
        hit = _pcache.get(name)
        if hit and hit[0] == m:
            return hit[1]
    df = pd.read_parquet(p)
    if post:
        df = post(df)
    with _pcache_lock:
        _pcache[name] = (m, df)
    return df


def _post_sales(df):
    df["sales_date"] = pd.to_datetime(df["sales_date"])
    df["goods_no"] = pd.to_numeric(df["goods_no"]).astype("int64")
    if "reg_date" in df.columns:
        df["reg_date"] = pd.to_datetime(df["reg_date"], errors="coerce")
    return df


def _post_goods(df):
    df["goods_no"] = pd.to_numeric(df["goods_no"]).astype("int64")
    if "reg_date" in df.columns:
        df["reg_date"] = pd.to_datetime(df["reg_date"], errors="coerce")
    return df


def get_sales() -> pd.DataFrame:
    return _read_cached("sales", _post_sales)


def get_goods_master() -> pd.DataFrame:
    return _read_cached("goods_master", _post_goods)


def get_customer() -> pd.DataFrame:
    return _read_cached("customer", lambda df: df.assign(sales_date=pd.to_datetime(df["sales_date"])))


def get_inventory_pivot() -> pd.DataFrame:
    return _read_cached("inventory_pivot")


def get_store_moves() -> pd.DataFrame:
    """매장 STO 이동중(입고예정/출고예정). 캐시 없으면 빈 df."""
    try:
        return _read_cached("store_moves")
    except OSError:
        return pd.DataFrame(columns=["store_name", "goods_no", "option", "in_qty", "out_qty", "hist_recv"])


def get_store_sku_status() -> dict:
    """매장×SKU 전개 운영상태 {(store_name, sku_id): '운영중'|'미운영'} (SCM storage_sku, 라이브+1h캐시). 실패 시 {}."""
    try:
        return db.fetch_store_sku_status()
    except Exception:
        return {}


def get_store_code_map() -> dict:
    """매장명 → SCM-HUB 스토어 코드(storage_id) {store_name: '130', ...} (라이브+1일캐시). 실패 시 {}."""
    try:
        return db.fetch_store_code_map()
    except Exception:
        return {}


def get_inventory_goods() -> pd.DataFrame:
    return _read_cached("inventory_goods", lambda df: df.assign(goods_no=pd.to_numeric(df["goods_no"]).astype("int64")))


def get_inventory_store_long() -> pd.DataFrame:
    return _read_cached("inventory_store_long", lambda df: df.assign(goods_no=pd.to_numeric(df["goods_no"]).astype("int64")))


# ------------------------------------------------------- DuckDB 필터 쿼리 (영구 연결 + parquet 뷰/테이블)
# 연결/뷰 생성은 1회만(프로세스 영속) → 매 호출 연결비용 제거. 뷰는 read_parquet라 데이터를
# 메모리에 적재하지 않음(저메모리) + 쿼리 시 필요한 컬럼/행만 GCS에서 읽어(프로젝션·존맵 프루닝)
# '최초 로딩'이 가볍다. mtime 바뀐 것만 CREATE OR REPLACE → 갱신 자동 반영. 커서로 동시 읽기 안전.
#
# 네이티브 인메모리 테이블(옵션): 지정한 테이블을 통째로 메모리에 적재 → 웜 상태 쿼리 약 3~4x 빠름.
#   단 첫 쿼리 전에 전체를 선(先)적재하므로 scale-to-zero 콜드스타트 시 '최초 로딩'이 크게 느려진다
#   (GCS에서 sales+receipts 수백 MB를 통째로 읽음, 상주 +~1.2GiB). → 기본 비활성(뷰).
#   상시가동(min=1)으로 콜드스타트가 없어지면 그때 env로 켜서 웜 이점만 취할 것:
#     DUCKDB_NATIVE="sales,receipts"
_NATIVE = {t.strip() for t in os.environ.get("DUCKDB_NATIVE", "").split(",") if t.strip()}
_DB = None
_loaded: dict = {}        # name -> mtime
_db_lock = threading.Lock()


def _ensure_db():
    import duckdb
    global _DB
    with _db_lock:
        if _DB is None:
            _DB = duckdb.connect()
        for name in _VIEW_TABLES:
            p = _path(name)
            if not os.path.exists(p):
                continue
            m = os.path.getmtime(p)
            if _loaded.get(name) != m:
                src = f"SELECT * FROM read_parquet('{p.replace(chr(92), '/')}')"
                kind = "TABLE" if name in _NATIVE else "VIEW"
                _DB.execute(f"CREATE OR REPLACE {kind} {name} AS {src}")
                _loaded[name] = m
    return _DB


def query(sql: str, params: list | None = None) -> pd.DataFrame:
    """영구 연결의 parquet 뷰(sales/goods_master/inventory_*/customer)에 SQL 실행.
    매 호출 연결/뷰생성 비용 없음. 커서로 동시 읽기 안전. mtime 기반 뷰 자동 재생성."""
    db = _ensure_db()
    cur = db.cursor()
    try:
        return cur.execute(sql, params or []).df()
    finally:
        cur.close()
