"""무신사 오프라인 대시보드 — FastAPI 백엔드.

Parquet 저장소(store)를 DuckDB로 즉시 조회해 필터→JSON 반환. React 프론트가 호출.
- 로그인: 기존 auth_config.yaml 계정(bcrypt) 재사용 → 서명 토큰(HMAC) 발급.
- 보호 엔드포인트는 Authorization: Bearer <token> 필요. (API_NO_AUTH=1이면 우회: 개발/테스트용)
- Parquet 읽기라 Streamlit/refresh와 동시 실행 안전.

실행:  uv run uvicorn api:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import os
import time
import hmac
import math
import base64
import hashlib
import logging
import threading

import yaml
import bcrypt
from fastapi import FastAPI, Depends, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

import store
import daily
import floor
import invtab
import cmptab
import prodmeta
import drill

import mimetypes
mimetypes.add_type("application/manifest+json", ".webmanifest")  # PWA manifest 정상 서빙

APP_DIR = os.path.dirname(os.path.abspath(__file__))
app = FastAPI(title="무신사 오프라인 대시보드 API")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)


# ----------------------------------------------------------------- 인증
def _auth_cfg() -> dict:
    # 배포 시 시크릿은 /app 밖(예: /secrets/auth_config.yaml)에 마운트 — /app 디렉터리 shadowing 방지.
    path = os.environ.get("AUTH_CONFIG") or os.path.join(APP_DIR, "auth_config.yaml")
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


def _cookie_key() -> str:
    # 배포: COOKIE_KEY 환경변수 우선(시크릿 주입). 로컬: auth_config.yaml.
    key = os.environ.get("COOKIE_KEY") or (_auth_cfg().get("cookie") or {}).get("key")
    if not key or key == "change-me":
        raise RuntimeError("COOKIE_KEY(또는 auth_config.yaml cookie.key)가 설정되어야 합니다 (토큰 서명 시크릿). 기본값 폴백 금지.")
    return key


def _users() -> dict:
    return (_auth_cfg().get("credentials") or {}).get("usernames") or {}


def make_token(username: str, days: int = 30) -> str:
    exp = int(time.time()) + days * 86400
    msg = f"{username}|{exp}"
    sig = hmac.new(_cookie_key().encode(), msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{msg}|{sig}".encode()).decode()


def verify_token(token: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        username, exp, sig = raw.rsplit("|", 2)
        if int(exp) < time.time():
            return None
        good = hmac.new(_cookie_key().encode(), f"{username}|{exp}".encode(), hashlib.sha256).hexdigest()
        return username if hmac.compare_digest(good, sig) else None
    except Exception:
        return None


# ── 서비스 토큰(기계용, MCP 등) — 사람 세션과 별도 키로 서명. 읽기 전용·장수명(기본 1년).
#    SERVICE_TOKEN_KEY가 cookie-key와 달라 사람 세션을 전부 끊어도(쿠키키 회전) 독립 유지.
SERVICE_TOKEN_KEY = os.environ.get("SERVICE_TOKEN_KEY", "").strip()
SVC_ROLE = "svc:ro"   # read-only 서비스 ID


def make_service_token(days: int = 365) -> str:
    exp = int(time.time()) + days * 86400
    msg = f"{SVC_ROLE}|{exp}"
    sig = hmac.new(SERVICE_TOKEN_KEY.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{msg}|{sig}".encode()).decode()


def verify_service_token(token: str) -> str | None:
    if not SERVICE_TOKEN_KEY:
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        role, exp, sig = raw.split("|")
        if role != SVC_ROLE or int(exp) < time.time():
            return None
        good = hmac.new(SERVICE_TOKEN_KEY.encode(), f"{role}|{exp}".encode(), hashlib.sha256).hexdigest()
        return SVC_ROLE if hmac.compare_digest(good, sig) else None
    except Exception:
        return None


def require_user(authorization: str = Header(default="")) -> str:
    # 인증 우회는 명시적 비프로덕션(APP_ENV)에서만 허용 — 프로덕션에선 플래그를 무시하고 항상 토큰 요구.
    if os.environ.get("API_NO_AUTH") == "1" and os.environ.get("APP_ENV", "").lower() in {"dev", "test", "local"}:
        logging.warning("AUTH BYPASS active (API_NO_AUTH=1, APP_ENV non-prod)")
        return "dev"
    tok = authorization.replace("Bearer ", "").strip()
    user = verify_token(tok)
    if user:
        return user
    svc = verify_service_token(tok)   # 기계용 읽기전용 서비스 토큰(변경 엔드포인트에서 별도 차단)
    if svc:
        return svc
    raise HTTPException(status_code=401, detail="unauthorized")


def require_writer(user: str = Depends(require_user)) -> str:
    """변경(쓰기) 엔드포인트용 — 읽기 전용 서비스 토큰(svc:ro)은 거부."""
    if user == SVC_ROLE:
        raise HTTPException(status_code=403, detail="읽기 전용 서비스 토큰은 변경 작업을 할 수 없습니다.")
    return user


def require_ready() -> None:
    if not store.is_ready():
        raise HTTPException(status_code=503, detail={"error": "데이터가 아직 준비되지 않았습니다", "missing": store.missing()})


class LoginBody(BaseModel):
    username: str
    password: str


class GoogleAuthBody(BaseModel):
    credential: str


# 사내 구글 로그인(OAuth/OIDC) — 클라이언트ID는 공개값(비밀 아님), 환경변수 주입.
#   GOOGLE_HD: 허용 도메인(@musinsa.com만 접근). DISABLE_PASSWORD_LOGIN=1 이면 비밀번호 로그인 차단(구글 전용).
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_HD = os.environ.get("GOOGLE_HD", "musinsa.com").strip().lower()


def _password_login_enabled() -> bool:
    return os.environ.get("DISABLE_PASSWORD_LOGIN") != "1"


# ----------------------------------------------------------------- 필터 → WHERE
_IN_COLS = {
    "biz": "business_type", "type": "shop_type", "store": "store_name", "brand": "brand_nm",
    "cat_top": "cat_top", "cat_large": "cat_large", "cat_medium": "cat_medium", "md": "off_md_id",
    "concept": "concept",
}


def get_filters(
    date_from: str | None = None, date_to: str | None = None,
    biz: list[str] = Query(default=[]), type: list[str] = Query(default=[]),
    store: list[str] = Query(default=[]), brand: list[str] = Query(default=[]),
    cat_top: list[str] = Query(default=[]), cat_large: list[str] = Query(default=[]),
    cat_medium: list[str] = Query(default=[]), md: list[str] = Query(default=[]),
    goods: list[int] = Query(default=[]), name_like: str | None = None,
    brand_ex: list[str] = Query(default=[]), running: int | None = None,
    concept: list[str] = Query(default=[]),
) -> dict:
    return {"date_from": date_from, "date_to": date_to, "biz": biz, "type": type,
            "store": store, "brand": brand, "cat_top": cat_top, "cat_large": cat_large,
            "cat_medium": cat_medium, "md": md, "goods": goods, "name_like": name_like,
            "brand_ex": brand_ex, "running": running, "concept": concept}


def build_where(f: dict):
    clauses, params = [], []
    # 날짜 필터는 정렬·존맵 기준 컬럼(sales_date)에 직접 비교 → parquet row-group 프루닝 최대화.
    # (CAST(sales_date AS DATE)로 감싸면 프루닝이 약해져 느림. sales_date는 자정 고정이라 결과 동일.)
    if f.get("date_from"):
        clauses.append("sales_date >= CAST(? AS DATE)"); params.append(f["date_from"])
    if f.get("date_to"):
        clauses.append("sales_date < CAST(? AS DATE) + INTERVAL 1 DAY"); params.append(f["date_to"])
    for key, col in _IN_COLS.items():
        vals = f.get(key)
        if vals:
            clauses.append(f"{col} IN ({','.join(['?'] * len(vals))})")
            params += list(vals)
    if f.get("goods"):
        g = [int(x) for x in f["goods"]]
        clauses.append(f"goods_no IN ({','.join(['?'] * len(g))})")
        params += g
    if f.get("name_like"):
        # 상품명 부분일치(대소문자 무시). 예: ACG. sales에 goods_nm 존재.
        clauses.append("lower(goods_nm) LIKE ?")
        params.append("%" + str(f["name_like"]).lower() + "%")
    if f.get("brand_ex"):   # 브랜드 제외
        clauses.append(f"brand_nm NOT IN ({','.join(['?'] * len(f['brand_ex']))})")
        params += list(f["brand_ex"])
    if f.get("running"):    # 러닝화만 (RUN 매장 취급 신발) — sales에 is_running 존재
        clauses.append("is_running = 1")
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


# 객단가(영수증) 그레인이 지원하는 IN 필터: 사업구분·매장타입·매장·브랜드·카테(3단). (md·goods는 영수증에 없음)
_RCPT_IN_COLS = {k: _IN_COLS[k] for k in ("biz", "type", "store", "brand", "cat_top", "cat_large", "cat_medium")}


def build_where_receipts(f: dict):
    """객단가(영수증) 전용 WHERE — 기간·매장·매장타입·사업구분·브랜드·카테(최상위/대/중) 적용.
       (md·goods는 영수증 그레인에 없어 미적용.) 영수증은 order_id 단위라 _aov에서 COUNT(DISTINCT)로 집계."""
    clauses, params = [], []
    if f.get("date_from"):
        clauses.append("sales_date >= CAST(? AS DATE)"); params.append(f["date_from"])
    if f.get("date_to"):
        clauses.append("sales_date < CAST(? AS DATE) + INTERVAL 1 DAY"); params.append(f["date_to"])
    for key, col in _RCPT_IN_COLS.items():
        vals = f.get(key)
        if vals:
            clauses.append(f"{col} IN ({','.join(['?'] * len(vals))})")
            params += list(vals)
    if f.get("brand_ex"):
        clauses.append(f"brand_nm NOT IN ({','.join(['?'] * len(f['brand_ex']))})")
        params += list(f["brand_ex"])
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _receipts_has_sgn() -> bool:
    """receipts에 sgn(주문+1/환불-1) 컬럼이 있으면 True. 구 캐시(환불 미반영) 호환용.
       gross 소비처(객단가/시간대/요일)는 sgn=1 필터, net 소비처(일자 스냅샷)는 SUM(sgn*gmv)."""
    try:
        return "sgn" in store.query("SELECT * FROM receipts LIMIT 0").columns
    except Exception:
        return False


# settlement(순이익/CP) 뷰가 지원하는 IN 필터: 매장타입·매장만(브랜드·카테·사업구분·md는 뷰에 없음 → goods_no 조인으로 간접 반영).
_STL_IN_COLS = {"type": "shop_type", "store": "store_name"}


def build_where_settlement(f: dict):
    """settlement(순이익·CP) 전용 WHERE — 기간·매장타입·매장만. (브랜드/카테/사업구분/md는 뷰에 없어
       goods_no 조인으로 반영.) settlement 그레인 = 일자×매장×상품."""
    clauses, params = [], []
    if f.get("date_from"):
        clauses.append("sales_date >= CAST(? AS DATE)"); params.append(f["date_from"])
    if f.get("date_to"):
        clauses.append("sales_date < CAST(? AS DATE) + INTERVAL 1 DAY"); params.append(f["date_to"])
    for key, col in _STL_IN_COLS.items():
        vals = f.get(key)
        if vals:
            clauses.append(f"{col} IN ({','.join(['?'] * len(vals))})")
            params += list(vals)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


# 오늘자(원천 ~1일 지연으로 settlement 미반영일) 순이익 추정: settlement 없는 (일자×goods)는
# 상품 take rate(net_take/gmv) × 그날 GMV로 보정(잠정). ⭐ rate는 '필터 구간'이 아니라 '최근 45일'에서
# 산출 → '오늘 하루'만 조회해도 과거 rate로 추정 가능(구간 내 실적 0이어도 OK). CP는 추정 안 함(실적만).
# 최근 45일에도 정산 커버가 없는 goods(gr.cov=0/없음)는 net_take=NULL(공란) 유지 — 오추정 방지.
_STL_CTE = """
    g AS (SELECT DISTINCT goods_no FROM sales{ws}),
    rs AS (SELECT sales_date, goods_no, SUM(gmv) gmv FROM sales
           WHERE sales_date >= current_date - INTERVAL 45 DAY AND goods_no IN (SELECT goods_no FROM g) GROUP BY 1, 2),
    rst AS (SELECT sales_date, goods_no, SUM(net_take) net_take FROM settlement
            WHERE sales_date >= current_date - INTERVAL 45 DAY GROUP BY 1, 2),
    rj AS (SELECT rs.goods_no, rs.gmv, rst.net_take FROM rs LEFT JOIN rst ON rst.sales_date = rs.sales_date AND rst.goods_no = rs.goods_no),
    gr AS (SELECT goods_no, SUM(net_take) / NULLIF(SUM(CASE WHEN net_take IS NOT NULL THEN gmv END), 0) rate_g,
                  SUM(CASE WHEN net_take IS NOT NULL THEN 1 ELSE 0 END) cov FROM rj GROUP BY goods_no),
    ov AS (SELECT SUM(net_take) / NULLIF(SUM(CASE WHEN net_take IS NOT NULL THEN gmv END), 0) r FROM rj),
    s AS (SELECT sales_date, goods_no, SUM(gmv) gmv FROM sales{ws} GROUP BY 1, 2),
    st AS (SELECT sales_date, goods_no, SUM(net_take) net_take, SUM(cp) cp FROM settlement{wstl} GROUP BY 1, 2),
    j AS (SELECT s.goods_no, s.gmv, st.net_take, st.cp
          FROM s LEFT JOIN st ON st.sales_date = s.sales_date AND st.goods_no = s.goods_no)"""
_STL_NT = "COALESCE(j.net_take, COALESCE(gr.rate_g, ov.r) * j.gmv)"   # 커버분=실적, 미커버(오늘자)=최근 rate 추정


def _stl_none(x):
    return None if (x is None or x != x) else _num(x)   # NaN/NULL → None(공란), 아니면 숫자


def _settlement_by_goods(f: dict) -> dict:
    """goods별 순이익(net_take, 오늘자 추정 포함)·CP(실적). {goods_no: (net_take, cp)}.
       settlement 커버 없는 goods → (None, None), 캐시 없으면 {}."""
    try:
        wsales, psales = build_where(f)
        wstl, pstl = build_where_settlement(f)
        df = store.query(f"""
            WITH {_STL_CTE.format(ws=wsales, wstl=wstl)}
            SELECT j.goods_no,
                   CASE WHEN MAX(gr.cov) > 0 THEN CAST(SUM({_STL_NT}) AS DOUBLE) END net_take,
                   CASE WHEN MAX(gr.cov) > 0 THEN CAST(SUM(j.cp) AS DOUBLE) END cp
            FROM j LEFT JOIN gr ON gr.goods_no = j.goods_no CROSS JOIN ov
            GROUP BY j.goods_no""", psales + psales + pstl)
    except Exception:
        return {}
    return {int(r.goods_no): (_stl_none(r.net_take), _stl_none(r.cp)) for r in df.itertuples()}


def _settlement_totals(f: dict):
    """필터 정합 순이익(오늘자 추정 포함)·CP(실적) 합. settlement 캐시 없거나 오류면 None."""
    try:
        wsales, psales = build_where(f)
        wstl, pstl = build_where_settlement(f)
        r = store.query(f"""
            WITH {_STL_CTE.format(ws=wsales, wstl=wstl)}
            SELECT CAST(SUM(CASE WHEN gr.cov > 0 THEN {_STL_NT} END) AS DOUBLE) nt,
                   CAST(SUM(CASE WHEN gr.cov > 0 THEN j.cp END) AS DOUBLE) cp
            FROM j LEFT JOIN gr ON gr.goods_no = j.goods_no CROSS JOIN ov""", psales + psales + pstl).iloc[0]
    except Exception:
        return None
    return _num(r.nt), _num(r.cp)


def _settlement_by_brand(f: dict) -> dict:
    """(사업구분, 브랜드)별 순이익(오늘자 추정 포함)·CP(실적). sales의 goods→브랜드 매핑으로 집계."""
    try:
        wsales, psales = build_where(f)
        wstl, pstl = build_where_settlement(f)
        df = store.query(f"""
            WITH {_STL_CTE.format(ws=wsales, wstl=wstl)},
                 gb AS (SELECT DISTINCT goods_no, business_type, brand_nm FROM sales{wsales})
            SELECT gb.business_type, gb.brand_nm,
                   CAST(SUM(CASE WHEN gr.cov > 0 THEN {_STL_NT} END) AS DOUBLE) net_take,
                   CAST(SUM(CASE WHEN gr.cov > 0 THEN j.cp END) AS DOUBLE) cp
            FROM j LEFT JOIN gr ON gr.goods_no = j.goods_no CROSS JOIN ov
                 JOIN gb ON gb.goods_no = j.goods_no
            GROUP BY 1, 2""", psales + psales + pstl + psales)
    except Exception:
        return {}
    return {(r.business_type, r.brand_nm): (_stl_none(r.net_take), _stl_none(r.cp)) for r in df.itertuples()}


def _aov(f: dict):
    """receipts 뷰에서 객단가 계산(전체/내국인/외국인). receipts 캐시가 아직 없으면 None."""
    try:
        where, params = build_where_receipts(f)
        if _receipts_has_sgn():   # 객단가=gross(영수증 시점) 유지 → 환불행 제외
            where = where + (" AND " if where else " WHERE ") + "sgn = 1"
        r = store.query(f"""
            SELECT CAST(COUNT(DISTINCT order_id) AS DOUBLE) r, CAST(sum(gmv) AS DOUBLE) g,
                   CAST(COUNT(DISTINCT CASE WHEN is_foreign=1 THEN order_id END) AS DOUBLE) fr,
                   CAST(sum(CASE WHEN is_foreign=1 THEN gmv ELSE 0 END) AS DOUBLE) fg
            FROM receipts{where}""", params).iloc[0]
    except Exception:
        return None
    tr, tg = _num(r.r), _num(r.g)
    fr, fg = _num(r.fr), _num(r.fg)
    dr, dg = tr - fr, tg - fg
    mk = lambda rc, g: {"receipts": int(rc), "gmv": g, "aov": (g / rc) if rc else 0}
    return {**mk(tr, tg), "domestic": mk(dr, dg), "foreign": mk(fr, fg)}


# ----------------------------------------------------------------- 엔드포인트
@app.get("/api/health")
def health():
    return {"status": "ok", "ready": store.is_ready()}


# ----------------------------------------------------------------- 데이터 갱신 (판매 증분)
_refresh = {"running": False, "error": None, "finished_at": None, "result": None}


@app.get("/api/status")
def status_detail(_: str = Depends(require_user)):
    s = store.status()
    s["refreshing"] = _refresh["running"]
    s["refresh_error"] = _refresh["error"]
    s["refresh_finished_at"] = _refresh["finished_at"]
    return s


def _run_sales_refresh():
    _refresh.update(running=True, error=None)
    try:
        _refresh["result"] = store.refresh_sales()        # MOSS 증분 재pull(최근 N일) + 누적 교체
    except Exception as e:
        _refresh["error"] = str(e)
        logging.exception("sales refresh failed")
    finally:
        _refresh["running"] = False
        _refresh["finished_at"] = store.now_kst_min()


def _refresh_moved_to_databricks() -> None:
    """Cloud Run 에서는 수동 갱신을 받지 않는다.
       2026-12-21 부터 Databricks 는 허용 IP 에서만 접속돼 Cloud Run·GitHub 러너의 조회가 막힌다 →
       갱신은 Databricks Job(dbx_job.py)이 버킷에 밀어 넣는다. 버튼이 조용히 실패하는 대신 이유를 알려 준다.
       (K_SERVICE = Cloud Run 이 넣는 값. 사내 서버·로컬은 해당 없음. 허용 IP 를 받게 되면 ALLOW_DIRECT_REFRESH=1)"""
    if os.environ.get("K_SERVICE") and os.environ.get("ALLOW_DIRECT_REFRESH") != "1":
        raise HTTPException(status_code=409, detail=(
            "데이터 갱신은 Databricks 예약 작업이 합니다(판매 매시 40분 · 전체 매일 07시). "
            "지금 바로 갱신하려면 Databricks 의 dashboard-refresh 작업을 실행하세요."))


@app.post("/api/refresh/sales")
def refresh_sales_ep(_: str = Depends(require_writer), __: None = Depends(require_ready)):
    """판매 데이터 증분 갱신을 백엔드에서 실행(백그라운드 스레드, 동시 1회). 진행상황은 /api/status."""
    _refresh_moved_to_databricks()
    if _refresh["running"]:
        return {"started": False, "running": True}
    threading.Thread(target=_run_sales_refresh, daemon=True).start()
    return {"started": True, "running": True}


# GitHub Actions 워크플로 dispatch — 토큰은 GH_DISPATCH_TOKEN(Secret Manager, actions:write) 한 곳에서만 관리.
#   재고 REFRESH 버튼(/api/refresh/snapshot)과 Cloud Scheduler(/api/cron/dispatch)가 공용.
#   화이트리스트로만 트리거(임의 워크플로 dispatch 방지).
_GH_WORKFLOWS = {
    "sales": "refresh-sales.yml",   # 판매·영수증 증분(시간별)
    "stock": "refresh-stock.yml",   # 위탁 실시간 재고 + STO 이동(재고 버튼)
    "full": "refresh.yml",          # 야간 전체(판매 증분 + 스냅샷 전체)
    "ips": "refresh-ips.yml",       # 통합 IPS
}


def _gh_dispatch(workflow_file: str) -> int:
    """지정 워크플로를 main 브랜치에서 dispatch. 성공 시 GitHub 응답코드(보통 204), 실패 시 HTTPException.
       토큰은 GH_DISPATCH_TOKEN(Secret Manager). .strip()으로 시크릿 끝 개행/공백 제거(→ 401 방지)."""
    import urllib.request
    import urllib.error
    import json as _json
    token = os.environ.get("GH_DISPATCH_TOKEN", "").strip()
    repo = os.environ.get("GH_REPO", "musinsa-minsukim/MOC-DASHBOARD-KICKS")
    if not token:
        raise HTTPException(status_code=503, detail="GH_DISPATCH_TOKEN 미설정 — Cloud Run 시크릿 추가 필요")
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/dispatches"
    req = urllib.request.Request(url, data=_json.dumps({"ref": "main"}).encode(), method="POST", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "mok-dashboard"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        logging.error("gh dispatch(%s) HTTPError %s: %s", workflow_file, e.code, body)
        # 401 Bad credentials=토큰 무효/만료, 403=권한부족, 404=토큰이 레포 접근불가
        raise HTTPException(status_code=502, detail=f"dispatch 실패: HTTP {e.code} — {body or e.reason}")
    except Exception as e:
        logging.exception("gh dispatch(%s) failed", workflow_file)
        raise HTTPException(status_code=502, detail=f"dispatch 실패: {str(e)[:200]}")


def _local_refresh(args: list[str]) -> int:
    """inhouse(고정 IP·서버): refresh.py 를 로컬 백그라운드 프로세스로 실행 — GitHub Actions dispatch 대체.
       env(WAREHOUSE_CACHE·DATABRICKS_*)는 부모(서비스) 프로세스에서 상속. 산출은 같은 로컬 캐시에 원자적 교체."""
    import subprocess
    import sys as _sys
    log = open(os.path.join(APP_DIR, "refresh.log"), "a", encoding="utf-8")
    p = subprocess.Popen(
        [_sys.executable, os.path.join(APP_DIR, "refresh.py"), *args],
        cwd=APP_DIR, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )
    return p.pid


# ----------------------------------------------------------------- 사용자별 화면 설정(뷰)
class PrefsBody(BaseModel):
    grids: dict | None = None          # {표키: AG Grid columnState[]} — 열 너비·순서·숨김·정렬·고정


@app.get("/api/prefs")
def get_prefs(user: str = Depends(require_user)):
    """내 화면 설정. 계정별로 저장되며 기기·브라우저가 바뀌어도 따라온다."""
    return store.read_prefs(user)


@app.put("/api/prefs")
def put_prefs(body: PrefsBody, user: str = Depends(require_writer)):
    """내 화면 설정 저장(통째로 교체). 남의 설정은 건드릴 수 없다 — 파일명이 토큰의 계정에서만 나온다."""
    try:
        store.write_prefs(user, {"grids": body.grids or {}})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.delete("/api/prefs")
def delete_prefs(user: str = Depends(require_writer)):
    """내 화면 설정 초기화 — 모든 표가 기본(내용 길이 자동 조정)으로 돌아간다."""
    store.write_prefs(user, {"grids": {}})
    return {"ok": True}


@app.post("/api/refresh/snapshot")
def refresh_snapshot_ep(_: str = Depends(require_writer)):
    """재고 REFRESH — 위탁 실시간 재고+STO 이동 재빌드 → 캐시 교체 → 다음 조회 반영.
       GH_DISPATCH_TOKEN 이 있으면(Cloud Run) GitHub Actions(16GB)로 dispatch,
       없으면(inhouse 서버) 로컬에서 refresh.py --stock 백그라운드 실행."""
    _refresh_moved_to_databricks()
    if os.environ.get("GH_DISPATCH_TOKEN", "").strip():
        code = _gh_dispatch(_GH_WORKFLOWS["stock"])
        store.mark_stock_refresh_requested(_)
        return {"ok": True, "status": code, "message": "재고 갱신 시작 — 완료되면 이 줄에 표시됩니다"}
    pid = _local_refresh(["--stock"])
    store.mark_stock_refresh_requested(_)     # 진행 상태 판정 기준점(파켓 mtime 이 이 시각을 넘으면 완료)
    return {"ok": True, "pid": pid, "message": "재고 갱신 시작 — 완료되면 이 줄에 표시됩니다"}


# ----------------------------------------------------------------- Cron 갱신 (Cloud Scheduler)
def require_cron(x_cron_token: str = Header(default="")) -> None:
    """Cloud Scheduler 전용 보호. 서비스가 공개(allUsers)라 Cloud Run IAM으로 cron만 게이트할 수
       없으므로, 공유 시크릿 토큰을 앱 레벨에서 검증. CRON_TOKEN 미설정이면 비활성(fail-closed)."""
    expected = os.environ.get("CRON_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=503, detail="cron disabled (CRON_TOKEN unset)")
    if not hmac.compare_digest(x_cron_token, expected):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.post("/api/cron/refresh")
def cron_refresh(mode: str = Query("sales"), names: str = Query(""), _: None = Depends(require_cron)):
    """Cloud Scheduler가 호출하는 '동기' 갱신 — scale-to-zero 환경에서 요청이 끝날 때까지
       인스턴스가 살아있어 갱신이 끝까지 실행된다(백그라운드 스레드면 응답 후 CPU 회수로 중단될 수 있음).
         mode=full    → 전체(판매 증분 + 스냅샷 전체 교체). 매일 07:00.  캐시 비었으면 전체 빌드도 겸함.
         mode=sales   → 판매 증분(+영수증). 매시 10분(11:10~23:10).
         mode=rebuild → sales·receipts까지 전체 재빌드(full). 스키마/집계 로직 변경 후 1회 수동 호출용.
         mode=snap&names=a,b → 지정 스냅샷만 교체(무거운 신규 캐시를 야간 full과 분리해 독립 갱신).
       store._write는 원자적(tmp→os.replace)이라 갱신 중에도 읽기(사용자 조회)는 안전."""
    if _refresh["running"]:
        return {"ok": False, "running": True, "skipped": "already running"}
    _refresh.update(running=True, error=None)
    t0 = time.time()
    try:
        if mode == "snap":
            # 지정 스냅샷만 교체(전체 full 없이). 예: ?mode=snap&names=ips,ips_goods
            wanted = [s.strip() for s in names.split(",") if s.strip()]
            result = store.refresh_named(wanted)
        elif mode == "rebuild":
            result = store.refresh_all(full=True)     # sales·receipts 전체 재빌드(스키마/로직 변경 후 1회)
        elif mode == "full":
            result = store.refresh_all()
        else:
            result = store.refresh_sales()
        _refresh["result"] = result
        return {"ok": True, "mode": mode, "elapsed_sec": round(time.time() - t0, 1), "result": result}
    except Exception as e:
        _refresh["error"] = str(e)
        logging.exception("cron refresh failed (mode=%s)", mode)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        _refresh["running"] = False
        _refresh["finished_at"] = store.now_kst_min()


@app.post("/api/cron/dispatch")
def cron_dispatch(wf: str = Query("sales"), _: None = Depends(require_cron)):
    """Cloud Scheduler 전용 — 지정 GitHub 워크플로를 dispatch(토큰은 Cloud Run의 Secret Manager GH_DISPATCH_TOKEN).
       스케줄러가 PAT를 직접 들지 않게 해 토큰을 Secret Manager 한 곳에서만 관리(만료/노출/개행 깨짐 방지).
       인증은 X-Cron-Token(require_cron). wf ∈ sales|stock|full|ips."""
    workflow = _GH_WORKFLOWS.get(wf)
    if not workflow:
        raise HTTPException(status_code=400, detail=f"unknown wf: {wf} (allowed: {','.join(_GH_WORKFLOWS)})")
    code = _gh_dispatch(workflow)
    return {"ok": True, "wf": wf, "workflow": workflow, "status": code}


# 자동 갱신 스케줄러 — 배포 환경에서 PC 없이 상시 최신 유지 (env AUTO_REFRESH_MINUTES).
# 매 주기 판매 증분, 하루 한 번 스냅샷(재고/상품/고객)까지 갱신.
def _auto_refresh_loop(minutes: int):
    while True:
        time.sleep(minutes * 60)
        if _refresh["running"]:
            continue
        try:
            today = store.today_kst()
            need_snap = (store.status().get("inventory_pivot_refreshed_at") or "")[:10] != today
            _refresh.update(running=True, error=None)
            try:
                if need_snap:
                    store.refresh_all()          # 판매 + 스냅샷 전체(하루 1회)
                else:
                    store.refresh_sales()         # 판매 증분
            finally:
                _refresh.update(running=False, finished_at=store.now_kst_min())
        except Exception as e:
            _refresh["error"] = str(e)
            logging.exception("auto-refresh loop error")


def _run_full_build():
    """캐시가 비어있을 때(최초 배포) 전체 빌드(판매+스냅샷)."""
    if _refresh["running"]:
        return
    _refresh.update(running=True, error=None)
    try:
        store.refresh_all()
    except Exception as e:
        _refresh["error"] = str(e)
        logging.exception("initial full build failed")
    finally:
        _refresh.update(running=False, finished_at=store.now_kst_min())


@app.on_event("startup")
def _start_auto_refresh():
    if store.missing():   # 최초 배포: 캐시 비어있으면 백그라운드 전체 빌드
        threading.Thread(target=_run_full_build, daemon=True).start()
        logging.warning("cache empty → initial full build started")
    m = os.environ.get("AUTO_REFRESH_MINUTES", "")
    if m.isdigit() and int(m) > 0:
        threading.Thread(target=_auto_refresh_loop, args=(int(m),), daemon=True).start()
        logging.warning("auto-refresh enabled: every %s min (snapshots daily)", m)


@app.get("/api/config")
def client_config():
    """로그인 UI용 공개 설정(비밀 아님) — 구글 클라이언트ID·허용 도메인·비밀번호 로그인 가능 여부."""
    return {"google_client_id": GOOGLE_CLIENT_ID, "google_hd": GOOGLE_HD,
            "password_login": _password_login_enabled()}


@app.post("/api/token/service")
def issue_service_token(user: str = Depends(require_writer), days: int = 365):
    """기계용(MCP 등) 읽기 전용 서비스 토큰 발급 — 로그인한 사람만 호출 가능(읽기전용 토큰으론 불가).
       SERVICE_TOKEN_KEY로 서명(사람 세션 cookie-key와 독립). 기본 365일 만료. 값은 안전히 보관·필요시 키 교체로 무효화."""
    if not SERVICE_TOKEN_KEY:
        raise HTTPException(status_code=503, detail="SERVICE_TOKEN_KEY 미설정 — Cloud Run 환경변수 추가 필요")
    d = max(1, min(int(days), 3650))   # 1일~10년 범위
    return {"token": make_service_token(d), "scope": "read-only", "expires_days": d,
            "issued_by": user, "note": "Authorization: Bearer <token> 로 읽기 전용 API 호출. 변경(refresh) 불가."}


@app.post("/api/login")
def login(body: LoginBody):
    if not _password_login_enabled():
        raise HTTPException(status_code=403, detail="비밀번호 로그인 비활성화 — 구글 로그인을 사용하세요.")
    u = _users().get(body.username)
    if not u or not bcrypt.checkpw(body.password.encode(), str(u["password"]).encode()):
        raise HTTPException(status_code=401, detail="아이디 또는 비밀번호가 올바르지 않습니다.")
    return {"token": make_token(body.username), "name": u.get("name", body.username)}


@app.post("/api/auth/google")
def auth_google(body: GoogleAuthBody):
    """Google Identity Services ID 토큰 검증 → @{GOOGLE_HD} 계정만 기존 세션 토큰(HMAC) 발급.
       클라이언트ID(aud)·서명·만료·발급자는 google-auth가 검증, 도메인은 email로 2차 확인."""
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="구글 로그인 미설정(GOOGLE_CLIENT_ID 환경변수)")
    try:
        from google.oauth2 import id_token as _gidt
        from google.auth.transport import requests as _greq
        info = _gidt.verify_oauth2_token(body.credential, _greq.Request(), GOOGLE_CLIENT_ID)
    except Exception as e:
        logging.warning("google id_token 검증 실패: %s", e)
        raise HTTPException(status_code=401, detail="구글 인증 실패")
    email = str(info.get("email", "")).lower()
    if not info.get("email_verified") or not email.endswith("@" + GOOGLE_HD):
        raise HTTPException(status_code=403, detail=f"{GOOGLE_HD} 계정만 접근할 수 있습니다.")
    return {"token": make_token(email), "name": info.get("name") or email}


@app.get("/api/meta")
def meta(_: str = Depends(require_user), __: None = Depends(require_ready)):
    rng = store.query("SELECT CAST(min(sales_date) AS DATE) lo, CAST(max(sales_date) AS DATE) hi FROM sales")
    stores = store.query("SELECT DISTINCT store_name, shop_type FROM sales ORDER BY shop_type, store_name")
    brands = store.query("SELECT brand_nm, CAST(sum(gmv) AS DOUBLE) gmv FROM sales GROUP BY 1 ORDER BY gmv DESC")
    biz = store.query("SELECT DISTINCT business_type FROM sales WHERE business_type IS NOT NULL ORDER BY 1")
    cats = store.query("""SELECT 'cat_top' k, cat_top v FROM sales WHERE cat_top IS NOT NULL GROUP BY 1,2
                          UNION ALL SELECT 'cat_large', cat_large FROM sales WHERE cat_large IS NOT NULL GROUP BY 1,2
                          UNION ALL SELECT 'cat_medium', cat_medium FROM sales WHERE cat_medium IS NOT NULL GROUP BY 1,2""")
    md = store.query("SELECT DISTINCT off_md_id FROM sales WHERE off_md_id <> '' ORDER BY 1")
    try:
        concepts = store.query("SELECT DISTINCT concept FROM sales WHERE concept IS NOT NULL AND concept <> '' ORDER BY 1")["concept"].tolist()
    except Exception:
        concepts = []   # 캐시에 concept 열이 아직 없으면(재적재 전) 빈 목록 → 필터 UI 미표시
    return {
        "date_min": str(rng["lo"].iloc[0]), "date_max": str(rng["hi"].iloc[0]),
        "stores": stores.to_dict(orient="records"),
        "brands": brands["brand_nm"].tolist(),
        "shop_types": sorted(stores["shop_type"].unique().tolist()),
        "business_types": biz["business_type"].tolist(),
        "cat_top": sorted(cats[cats.k == "cat_top"]["v"].tolist()),
        "cat_large": sorted(cats[cats.k == "cat_large"]["v"].tolist()),
        "cat_medium": sorted(cats[cats.k == "cat_medium"]["v"].tolist()),
        "md": md["off_md_id"].tolist(),
        "concepts": concepts,
    }


def _num(v) -> float:
    """None/NaN/Inf → 0.0 (NaN은 invalid JSON이라 직렬화 전에 제거)."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if math.isnan(x) or math.isinf(x) else x


@app.get("/api/summary")
def summary(f: dict = Depends(get_filters), _: str = Depends(require_user), __: None = Depends(require_ready)):
    where, params = build_where(f)
    df = store.query(f"""
        SELECT CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty,
               CAST(sum(normal_amt) AS DOUBLE) normal_amt, CAST(sum(pay) AS DOUBLE) pay,
               CAST(sum(foreign_gmv) AS DOUBLE) foreign_gmv,
               count(DISTINCT goods_no) goods_count, count(DISTINCT store_name) store_count
        FROM sales{where}""", params)
    r = df.iloc[0]
    gmv = _num(r.gmv); normal = _num(r.normal_amt); fgn = _num(r.foreign_gmv)
    tot = _settlement_totals(f)   # (net_take, cp) or None(캐시 미존재)
    out = {
        "gmv": gmv, "qty": _num(r.qty), "normal_amt": normal, "pay": _num(r.pay),
        "foreign_gmv": fgn, "goods_count": int(_num(r.goods_count)), "store_count": int(_num(r.store_count)),
        "discount_rate": (1 - gmv / normal) * 100 if normal else 0,
        "foreign_ratio": (fgn / gmv * 100) if gmv else 0,
    }
    if tot is not None:
        nt, cp = tot
        out["net_take"] = nt
        out["cp"] = cp
        # 공헌이익률 = CP / (GMV/1.1) (부가세 제외 거래액 대비). GMV는 대시보드(MOSS) 기준.
        out["cp_rate"] = (cp / (gmv / 1.1) * 100) if gmv else 0
    return out


@app.get("/api/today")
def today_pulse(f: dict = Depends(get_filters), _: str = Depends(require_user), __: None = Depends(require_ready)):
    """GMV 카드용: 오늘과 '전주 동요일 동시간대' GMV(순매출) + 신장율.
       ★ 기간(날짜) 필터 무시 · 매장/브랜드/카테(3단)/사업구분 필터만 반영(receipts 그레인).
       ★ 영업일 롤오버: 판매 첫 갱신(11:30) 전엔 '데이터 있는 어제'를 오늘로(전 시간대), 이후엔 당일(진행중).
       ★ 동시간대 컷오프 = min(전사 적재 MAX(hour), hour_cap) → 전주 동요일도 같은 시각까지만 비교.
         hour_cap: 당일=now_h-1(진행중 현재 시간대 제외), 전일앵커=24(완료일, 전 시간대).
       순매출(SUM(sgn*gmv))이라 헤드라인 GMV와 동일 기준(환불 반영)."""
    import datetime as _dt
    now_kst = _dt.datetime.utcnow() + _dt.timedelta(hours=9)
    # 영업일 롤오버: 판매 데이터 첫 갱신(11:30) 전에는 당일 데이터가 없으므로 '데이터 있는 어제'를 오늘로.
    #   - 11:30 전: today=전일(완료일) → 전 시간대 비교(hour_cap=24, 진행중 시간대 없음).
    #   - 11:30 이후: today=당일(진행중) → 완료 시각까지만(hour_cap = now_h - 1).
    if (now_kst.hour, now_kst.minute) < (11, 30):
        today = (now_kst - _dt.timedelta(days=1)).date()
        hour_cap = 24
    else:
        today = now_kst.date()
        hour_cap = now_kst.hour - 1
    lw = today - _dt.timedelta(days=7)                    # 전주 동요일
    f2 = {**f, "date_from": None, "date_to": None}        # 기간 필터 무시
    where, params = build_where_receipts(f2)
    w = (where + " AND ") if where else " WHERE "
    has_sgn = _receipts_has_sgn()
    sgn1 = " AND sgn = 1" if has_sgn else ""              # 컷오프는 주문행(적재 시각) 기준(환불시각 제외)
    val = "sgn*gmv" if has_sgn else "gmv"                 # 순매출(환불 반영) — 헤드라인 GMV와 동일 기준
    # 컷오프 = min(적재 MAX(hour), hour_cap). ★ 전사(全社) MAX(hour) — 필터 무관으로 뽑는다
    #   (적재 신선도는 배치가 전 매장을 함께 올리는 전사 공통 속성. 필터 걸면 한산한 매장은 최신
    #    시간대 판매가 없어 MAX가 낮게 나와 '매장마다 컷오프 상이' 버그).
    #   두 조건의 교집합:
    #     - 적재 MAX(hour): 그 시각까지만 데이터가 들어와 있음.
    #     - hour_cap: 당일앵커=now_h-1(진행 중 현재 시간대 제외, 전주의 완전한 시간대와 불공정 방지),
    #                 전일앵커=24(완료일이라 전 시간대 포함).
    #   → 끝난 시간대는 포함, 진행 중 시간대만 제외. (16:27·데이터 16시대 → cutoff=15=16시까지.
    #     19:0x·데이터 18시대 → cutoff=min(18,18)=18=19시까지 → 끝난 18시대 포함.)
    cut = store.query(
        f"SELECT max(hour) h FROM receipts WHERE CAST(sales_date AS DATE) = CAST(? AS DATE){sgn1}",
        [today.isoformat()]).iloc[0].h
    try:                                  # 당일 데이터 없으면 MAX(hour)=NULL → pandas NAType(None 아님) → int() 폭발 방지
        max_h = int(cut)
    except (TypeError, ValueError):
        max_h = None
    cur_hour = min(max_h, hour_cap) if max_h is not None else -1
    # ⚠️ 바인딩 순서 = SQL 내 ? 등장 순서: SELECT의 CASE(4개)가 WHERE(필터)보다 먼저 → [SELECT용] + 필터 + [IN용].
    df = store.query(
        f"""SELECT
              CAST(sum(CASE WHEN CAST(sales_date AS DATE) = CAST(? AS DATE) AND hour <= ? THEN {val} ELSE 0 END) AS DOUBLE) t,
              CAST(sum(CASE WHEN CAST(sales_date AS DATE) = CAST(? AS DATE) AND hour <= ? THEN {val} ELSE 0 END) AS DOUBLE) y
            FROM receipts{w}CAST(sales_date AS DATE) IN (CAST(? AS DATE), CAST(? AS DATE))""",
        [today.isoformat(), cur_hour, lw.isoformat(), cur_hour] + params + [today.isoformat(), lw.isoformat()])
    r = df.iloc[0]
    t = _num(r.t); y = _num(r.y)
    delta = ((t - y) / abs(y) * 100) if y else None
    # thru = '~시까지' = cutoff + 1(= 포함된 마지막 완료시각 다음 경계). 끝난 시간대 포함 시 헤드라인과 일치.
    return {"today": t, "last_week": y, "delta": delta,
            "today_date": today.isoformat(), "lw_date": lw.isoformat(),
            "thru": (cur_hour + 1 if cur_hour >= 0 else None)}


@app.get("/api/aov")
def aov(f: dict = Depends(get_filters), _: str = Depends(require_user), __: None = Depends(require_ready)):
    """객단가 = 판매가(order_amount) 합 ÷ 영수증수(distinct order_id). 기간·매장·매장타입·내외국인만 반영."""
    res = _aov(f)
    if res is None:
        z = {"receipts": 0, "gmv": 0, "aov": 0}
        res = {**z, "domestic": dict(z), "foreign": dict(z)}
    return res


@app.get("/api/hourly")
def hourly(f: dict = Depends(get_filters), _: str = Depends(require_user), __: None = Depends(require_ready)):
    """시간대별 매출(완료주문 거래시각 기준, 10~23시). receipts 뷰 사용 →
       기간·매장·매장타입·사업구분·브랜드·카테(3단) 필터 반영(build_where_receipts). 10~23시 전 구간 반환(빈 시각은 0)."""
    where, params = build_where_receipts(f)
    w = where + (" AND " if where else " WHERE ") + "hour BETWEEN 10 AND 23"
    if _receipts_has_sgn():   # 시간대별=gross(영수증 시점) 유지 → 환불행 제외
        w += " AND sgn = 1"
    def _q(qsel):   # receipts 캐시에 qty 없던 구버전 대비 폴백(qty=0)
        return (f"SELECT hour, CAST(sum(gmv) AS DOUBLE) gmv, "
                f"CAST(sum(CASE WHEN is_foreign=1 THEN gmv ELSE 0 END) AS DOUBLE) foreign_gmv, {qsel} "
                f"CAST(COUNT(DISTINCT order_id) AS DOUBLE) receipts FROM receipts{w} GROUP BY hour ORDER BY hour")
    try:
        r = store.query(_q("CAST(sum(qty) AS DOUBLE) qty,"), params)
    except Exception:
        try:
            r = store.query(_q("CAST(0 AS DOUBLE) qty,"), params)
        except Exception:
            r = None
    by = {int(row.hour): row for row in r.itertuples()} if r is not None else {}
    return [{"hour": h,
             "gmv": _num(by[h].gmv) if h in by else 0.0,
             "foreign_gmv": _num(by[h].foreign_gmv) if h in by else 0.0,
             "qty": _num(by[h].qty) if h in by else 0.0,
             "receipts": int(_num(by[h].receipts)) if h in by else 0} for h in range(10, 24)]


_DOW_LABEL = {1: "월", 2: "화", 3: "수", 4: "목", 5: "금", 6: "토", 7: "일"}


@app.get("/api/dow")
def dow(f: dict = Depends(get_filters), _: str = Depends(require_user), __: None = Depends(require_ready)):
    """요일별 매출(완료주문 거래일 기준, 월~일). receipts 뷰 사용 →
       기간·매장·매장타입·사업구분·브랜드·카테(3단) 필터 반영(build_where_receipts). 7요일 전 구간 반환(빈 요일은 0).
       (시간대별=/api/hourly 과 동일 소스·집계, 그룹만 isodow.)"""
    where, params = build_where_receipts(f)
    if _receipts_has_sgn():   # 요일별=gross(영수증 시점) 유지 → 환불행 제외
        where = where + (" AND " if where else " WHERE ") + "sgn = 1"
    def _q(qsel):   # receipts 캐시에 qty 없던 구버전 대비 폴백(qty=0)
        return (f"SELECT isodow(sales_date) AS dow, CAST(sum(gmv) AS DOUBLE) gmv, "
                f"CAST(sum(CASE WHEN is_foreign=1 THEN gmv ELSE 0 END) AS DOUBLE) foreign_gmv, {qsel} "
                f"CAST(COUNT(DISTINCT order_id) AS DOUBLE) receipts FROM receipts{where} GROUP BY isodow(sales_date) ORDER BY dow")
    try:
        r = store.query(_q("CAST(sum(qty) AS DOUBLE) qty,"), params)
    except Exception:
        try:
            r = store.query(_q("CAST(0 AS DOUBLE) qty,"), params)
        except Exception:
            r = None
    by = {int(row.dow): row for row in r.itertuples()} if r is not None else {}
    return [{"dow": d, "label": _DOW_LABEL[d],
             "gmv": _num(by[d].gmv) if d in by else 0.0,
             "foreign_gmv": _num(by[d].foreign_gmv) if d in by else 0.0,
             "qty": _num(by[d].qty) if d in by else 0.0,
             "receipts": int(_num(by[d].receipts)) if d in by else 0} for d in range(1, 8)]


@app.get("/api/trend")
def trend(f: dict = Depends(get_filters), gran: str = "day", split: str | None = None,
          _: str = Depends(require_user), __: None = Depends(require_ready)):
    bucket = {"day": "CAST(sales_date AS DATE)",
              "week": "CAST(date_trunc('week', sales_date) AS DATE)",
              "month": "CAST(date_trunc('month', sales_date) AS DATE)"}.get(gran, "CAST(sales_date AS DATE)")
    where, params = build_where(f)
    if split == "business":   # 위탁/매입 적층용 (bucket × business_type)
        df = store.query(f"""
            SELECT {bucket} AS bucket, business_type, CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty
            FROM sales{where} GROUP BY 1, 2 ORDER BY 1""", params)
        df["bucket"] = df["bucket"].astype(str)
        return df.fillna(0).to_dict(orient="records")
    df = store.query(f"""
        SELECT {bucket} AS bucket, CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty,
               CAST(sum(foreign_gmv) AS DOUBLE) foreign_gmv
        FROM sales{where} GROUP BY 1 ORDER BY 1""", params)
    df["bucket"] = df["bucket"].astype(str)
    return df.fillna(0).to_dict(orient="records")


@app.get("/api/by/{dim}")
def by_dim(dim: str, f: dict = Depends(get_filters), limit: int = 100,
           _: str = Depends(require_user), __: None = Depends(require_ready)):
    col = {"store": "store_name", "brand": "brand_nm", "cat_top": "cat_top",
           "cat_large": "cat_large", "cat_medium": "cat_medium", "business": "business_type",
           "concept": "concept"}.get(dim)
    if not col:
        raise HTTPException(status_code=400, detail=f"unknown dim: {dim}")
    where, params = build_where(f)
    df = store.query(f"""
        SELECT {col} AS name, CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty,
               CAST(sum(foreign_gmv) AS DOUBLE) foreign_gmv, count(DISTINCT goods_no) goods_count,
               CAST(sum(sum(gmv)) OVER () AS DOUBLE) grand_total
        FROM sales{where} GROUP BY 1 ORDER BY gmv DESC LIMIT ?""", params + [int(limit)])
    return df.fillna(0).to_dict(orient="records")


@app.get("/api/drill")
def drill_ep(level: str = "shop", f: dict = Depends(get_filters), limit: int = 500,
             _: str = Depends(require_user), __: None = Depends(require_ready)):
    """드릴다운 — 매장→브랜드→대카테→중카테→상품. level별 판매지표+점재고, 상위 필터는 f로 캐스케이드.
       레벨: shop|brand|cat_large|cat_medium|goods."""
    if level not in drill.LEVEL_COL:
        raise HTTPException(status_code=400, detail=f"unknown level: {level}")
    return drill.rows(level, f, int(limit))


def _csv_response(data: bytes, filename: str) -> StreamingResponse:
    """CSV를 **청크 전송(StreamingResponse)**으로 반환 — Content-Length 없이 chunked.
       Cloud Run은 비스트리밍(Content-Length) HTTP/1 응답을 32MiB로 제한하므로, 큰 CSV는
       단일 Response(content=bytes)로 보내면 거부/절단됨 → 청크 전송으로 그 한도를 우회한다.
       (메모리엔 전체 bytes가 있지만 전송만 분할 — 동작/내용은 기존과 동일.)"""
    step = 4 * 1024 * 1024   # 4MB씩 — 생성기라 Starlette가 chunked transfer-encoding 사용(Content-Length 미설정)

    def gen():
        for i in range(0, len(data), step):
            yield data[i:i + step]
        if not data:            # 빈 CSV도 최소 1청크(헤더 없는 경우 방지)
            yield b""

    return StreamingResponse(gen(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/drill.csv")
def drill_csv_ep(level: str = "shop", f: dict = Depends(get_filters),
                 _: str = Depends(require_user), __: None = Depends(require_ready)):
    """드릴 결과를 tidy/long CSV로 — 엔티티당 1행(열=차원+지표), 상위 단일필터는 컨텍스트 열로. UTF-8 BOM."""
    if level not in drill.LEVEL_COL:
        raise HTTPException(status_code=400, detail=f"unknown level: {level}")
    data = drill.csv_bytes(level, f)
    return _csv_response(data, f"drill_{level}.csv")


@app.get("/api/target")
def target(month: str | None = None, date_from: str | None = None, date_to: str | None = None,
           stores_f: list[str] = Query(default=[], alias="store"),
           types_f: list[str] = Query(default=[], alias="type"),
           _: str = Depends(require_user), __: None = Depends(require_ready)):
    """목표 대비 실적 — 매장별 월 목표(gspread target_daily) vs 실판매(sales.gmv).
       전일(최근 실적일)·MTD 누계·예상마감(일 런레이트)·전월/전년동월 실적. store(매장)/type(채널) 필터만 반영.
       미매핑 shop은 fetch_targets INNER JOIN에서 이미 제외. target_daily 캐시 없으면 available=False."""
    import calendar as _cal
    import datetime as _dt
    smeta = store._meta_load()
    today = store.today_kst()
    smax = (smeta.get("sales_max_date") or today)[:10]
    # 오늘(장중 매시간 갱신되는 진행 중인 날)은 실적에서 제외 → '완료된 최근일'까지만 집계.
    # 전일·당월누계·예상마감 모두 이 기준으로 통일해 달성율/런레이트 왜곡 방지.
    eff_max = min(smax, (_dt.date.fromisoformat(today) - _dt.timedelta(days=1)).isoformat())
    try:
        months = store.query("SELECT DISTINCT strftime(CAST(sales_date AS DATE),'%Y-%m') m FROM target_daily ORDER BY m DESC")["m"].tolist()
    except Exception:
        months = []
    if not months:
        return {"available": False, "months": [], "month": None, "stores": [], "daily": [], "totals": {}}
    def _yr_ago(d):
        try:
            return d.replace(year=d.year - 1)
        except ValueError:
            return d - _dt.timedelta(days=365)
    if date_from and date_to:
        # 기간(일자 범위) 모드 — 월 대신 임의 [from,to]. 하위 집계는 m_start/m_end/last_actual/elapsed/
        # total_days/pm/py 만 참조하므로 이 변수들만 기간 기준으로 세팅하면 동일 계산 재사용.
        mode = "range"
        df_ = _dt.date.fromisoformat(date_from); dt_ = _dt.date.fromisoformat(date_to)
        if df_ > dt_:
            df_, dt_ = dt_, df_
        m_start, m_end = df_.isoformat(), dt_.isoformat()
        total_days = (dt_ - df_).days + 1
        has_actual = eff_max >= m_start
        last_actual = min(m_end, eff_max) if has_actual else m_start
        elapsed = ((_dt.date.fromisoformat(last_actual) - df_).days + 1) if has_actual else 0
        pm_e = df_ - _dt.timedelta(days=1); pm_s = pm_e - _dt.timedelta(days=total_days - 1)   # 직전 동일길이
        pm_start, pm_end = pm_s.isoformat(), pm_e.isoformat()
        py_start, py_end = _yr_ago(df_).isoformat(), _yr_ago(dt_).isoformat()                  # 전년 동기간
        month = f"{m_start} ~ {m_end}"
    else:
        mode = "month"
        if not month or month not in months:
            month = eff_max[:7] if eff_max[:7] in months else months[0]
        y, mo = int(month[:4]), int(month[5:7])
        total_days = _cal.monthrange(y, mo)[1]
        m_start, m_end = f"{month}-01", f"{month}-{total_days:02d}"
        pm_y, pm_mo = (y, mo - 1) if mo > 1 else (y - 1, 12)
        pm_start, pm_end = f"{pm_y:04d}-{pm_mo:02d}-01", f"{pm_y:04d}-{pm_mo:02d}-{_cal.monthrange(pm_y, pm_mo)[1]:02d}"
        py_start, py_end = f"{y-1:04d}-{mo:02d}-01", f"{y-1:04d}-{mo:02d}-{_cal.monthrange(y-1, mo)[1]:02d}"
        has_actual = eff_max >= m_start
        last_actual = min(m_end, eff_max) if has_actual else m_start   # 전일=오늘(진행 중) 제외 최근 완료 실적일
        elapsed = int(last_actual[8:10]) if has_actual else 0          # 당월 경과 완료일수(예상마감 런레이트)

    cl, sp = [], []                                             # 매장/채널 필터 (target_daily·sales 공통 컬럼)
    if stores_f:
        cl.append("store_name IN (%s)" % ",".join(["?"] * len(stores_f))); sp += list(stores_f)
    if types_f:
        cl.append("shop_type IN (%s)" % ",".join(["?"] * len(types_f))); sp += list(types_f)
    sw = (" AND " + " AND ".join(cl)) if cl else ""

    tg = store.query(f"""
        SELECT store_name, ANY_VALUE(shop_type) shop_type, SUM(gmv_goal) goal_full,
               SUM(CASE WHEN d <= ? THEN gmv_goal ELSE 0 END) goal_mtd,
               SUM(CASE WHEN d  = ? THEN gmv_goal ELSE 0 END) goal_day
        FROM (SELECT store_name, shop_type, CAST(sales_date AS DATE) d, gmv_goal
              FROM target_daily WHERE CAST(sales_date AS DATE) BETWEEN ? AND ?{sw}) GROUP BY store_name
    """, [last_actual, last_actual, m_start, m_end, *sp])
    ac = store.query(f"""
        SELECT store_name, ANY_VALUE(shop_type) shop_type,
               SUM(CASE WHEN d <= ? THEN gmv ELSE 0 END) actual_mtd,
               SUM(CASE WHEN d  = ? THEN gmv ELSE 0 END) actual_day
        FROM (SELECT store_name, shop_type, CAST(sales_date AS DATE) d, gmv
              FROM sales WHERE CAST(sales_date AS DATE) BETWEEN ? AND ?{sw}) GROUP BY store_name
    """, [last_actual, last_actual, m_start, m_end, *sp])
    pm = store.query(f"SELECT store_name, SUM(gmv) v FROM sales WHERE CAST(sales_date AS DATE) BETWEEN ? AND ?{sw} GROUP BY store_name", [pm_start, pm_end, *sp])
    py = store.query(f"SELECT store_name, SUM(gmv) v FROM sales WHERE CAST(sales_date AS DATE) BETWEEN ? AND ?{sw} GROUP BY store_name", [py_start, py_end, *sp])

    g_full = {r.store_name: _num(r.goal_full) for r in tg.itertuples()}
    g_mtd = {r.store_name: _num(r.goal_mtd) for r in tg.itertuples()}
    g_day = {r.store_name: _num(r.goal_day) for r in tg.itertuples()}
    st_type = {r.store_name: r.shop_type for r in tg.itertuples()}
    a_mtd = {r.store_name: _num(r.actual_mtd) for r in ac.itertuples()}
    a_day = {r.store_name: _num(r.actual_day) for r in ac.itertuples()}
    for r in ac.itertuples():
        st_type.setdefault(r.store_name, r.shop_type)
    pm_a = {r.store_name: _num(r.v) for r in pm.itertuples()}
    py_a = {r.store_name: _num(r.v) for r in py.itertuples()}

    rows = []
    for nm in (set(g_full) | set(a_mtd)):
        gf, gm, gd = g_full.get(nm, 0), g_mtd.get(nm, 0), g_day.get(nm, 0)
        am, ad = a_mtd.get(nm, 0), a_day.get(nm, 0)
        proj = (am / elapsed * total_days) if elapsed else 0
        rows.append({"shop_type": st_type.get(nm, ""), "store_name": nm,
                     "goal_full": gf, "goal_day": gd, "actual_day": ad,
                     "rate_day": (ad / gd * 100) if gd else 0,
                     "goal_mtd": gm, "actual_mtd": am, "rate_mtd": (am / gm * 100) if gm else 0,
                     "proj": proj, "proj_rate": (proj / gf * 100) if gf else 0,
                     "pm_actual": pm_a.get(nm, 0), "py_actual": py_a.get(nm, 0)})
    rows.sort(key=lambda r: (-r["goal_full"], -r["actual_mtd"]))

    daily = store.query(f"""
        WITH g AS (SELECT CAST(sales_date AS DATE) d, SUM(gmv_goal) goal FROM target_daily
                   WHERE CAST(sales_date AS DATE) BETWEEN ? AND ?{sw} GROUP BY 1),
             a AS (SELECT CAST(sales_date AS DATE) d, CAST(SUM(gmv) AS DOUBLE) actual FROM sales
                   WHERE CAST(sales_date AS DATE) BETWEEN ? AND ?{sw} GROUP BY 1)
        SELECT CAST(COALESCE(g.d,a.d) AS STRING) d, COALESCE(g.goal,0) goal, a.actual
        FROM g FULL JOIN a ON g.d=a.d ORDER BY d
    """, [m_start, m_end, *sp, m_start, last_actual, *sp])
    _na = lambda v: None if (v is None or v != v) else round(float(v))
    daily_rows = [{"d": str(r.d)[:10], "goal": _num(r.goal), "actual": _na(r.actual)} for r in daily.itertuples()]

    def _t(k): return sum(r[k] for r in rows)
    tgf, tgm, tam, tgd, tad = _t("goal_full"), _t("goal_mtd"), _t("actual_mtd"), _t("goal_day"), _t("actual_day")
    tproj = (tam / elapsed * total_days) if elapsed else 0
    totals = {"goal_full": tgf, "goal_day": tgd, "actual_day": tad, "rate_day": (tad / tgd * 100) if tgd else 0,
              "goal_mtd": tgm, "actual_mtd": tam, "rate_mtd": (tam / tgm * 100) if tgm else 0,
              "proj": tproj, "proj_rate": (tproj / tgf * 100) if tgf else 0,
              "pm_actual": _t("pm_actual"), "py_actual": _t("py_actual")}
    return {"available": True, "mode": mode, "months": months, "month": month, "m_start": m_start, "m_end": m_end,
            "min_date": (months[-1] + "-01") if months else None, "max_date": eff_max,
            "last_actual": (last_actual if has_actual else None), "elapsed": elapsed, "total_days": total_days,
            "stores": rows, "daily": daily_rows, "totals": totals}


@app.get("/api/compare")
def compare(ref: str | None = None, clv: str = "대카테", f: dict = Depends(get_filters),
            _: str = Depends(require_user), __: None = Depends(require_ready)):
    """비교·신장율 탭 — 기준일(ref) 동기비(전일/전주/전월/전년). 날짜 필터는 기준일 윈도우로 대체.
       입객수(footfall) 신장율은 매장별·총계에만(footfall은 매장 단위) — store/type 필터만 반영."""
    f = {**f, "date_from": None, "date_to": None}   # 기간 필터 무시(ref 윈도우 사용)
    where, params = build_where(f)
    fwhere, fparams = _traffic_where(None, None, f.get("store") or [], f.get("type") or [])
    return cmptab.compute(ref, clv, where, params, fwhere, fparams)


# --------------------------------------------------- 상품 메타 enrichment (스타일넘버·현재가·점별재고)
def _add_catalog(rows: list[dict]):
    """행에 style_no(스타일넘버)·normal_price(정상가)·sale_price(판매가) 부여 (goods_master 현재가)."""
    cat = prodmeta.goods_catalog([r["goods_no"] for r in rows])
    for r in rows:
        c = cat.get(r["goods_no"], {})
        r["style_no"] = c.get("style_no", "")
        r["normal_price"] = c.get("normal_price", 0)
        r["sale_price"] = c.get("sale_price", 0)
        r["img_url"] = c.get("img_url", "")   # 대표이미지 썸네일(판매 상품 표 썸네일용)
    return rows


def _add_store_stock_goods(rows: list[dict], store_cols: list[str]):
    """상품 행에 점별 재고 컬럼 부여(매장명 키) + 운영중인 매장수(점재고≥1 매장 수)."""
    stk = prodmeta.stock_by_goods([r["goods_no"] for r in rows])
    for r in rows:
        s = stk.get(r["goods_no"], {})
        op = 0
        for col in store_cols:
            v = s.get(col, 0)
            r[col] = v
            if (v or 0) >= 1:      # 점재고 1개 이상 = 운영중으로 판단
                op += 1
        r["op_stores"] = op
    return rows


def _add_brand_gmv(r: dict, f: dict) -> None:
    """brand_stock 행에 최근 28일 GMV·SOB(매출비중)·재고/매출 배수 병합 — GMV 대비 재고 과다 판단.
       재고비중(share, 전체 점재고 대비)과 SOB(gmv_share, 전체 GMV 대비)를 같은 브랜드 집합에서 비교.
       재고/매출 배수 = 재고비중 ÷ SOB (>1 재고과다·느린회전, <1 재고부족·빠른회전, 매출0 → None=∞)."""
    brand_rows = r.get("brand_stock") or []
    if not brand_rows:
        return
    import datetime as _dt
    d_to = _dt.date.today(); d_from = d_to - _dt.timedelta(days=28)
    f28 = {**f, "date_from": d_from.isoformat(), "date_to": d_to.isoformat()}
    where, params = build_where(f28)
    gmap = {}
    try:
        g = store.query(f"SELECT brand_nm, CAST(sum(gmv) AS DOUBLE) gmv FROM sales{where} GROUP BY brand_nm", params)
        gmap = {row.brand_nm: _num(row.gmv) for row in g.itertuples()}
    except Exception:
        gmap = {}
    tot_gmv = sum(gmap.values()) or 0.0
    for b in brand_rows:
        gv = gmap.get(b["name"], 0.0)
        b["gmv"] = gv
        b["gmv_share"] = round(gv / tot_gmv * 100, 1) if tot_gmv else 0.0
        b["over_index"] = round(b["share"] / b["gmv_share"], 2) if b["gmv_share"] else None
    r["brand_gmv_window"] = f"{d_from.isoformat()} ~ {d_to.isoformat()}"


@app.get("/api/inventory")
def inventory(f: dict = Depends(get_filters), limit: int = 1000, timing: int = 0,
              _: str = Depends(require_user), __: None = Depends(require_ready)):
    """재고 탭 — 최신 스냅샷. 공통 필터(사업구분·매장·브랜드·카테·MD·UID) 적용, 매장타입/매장으로 보이는 점재고 결정(기간 미적용).
       브랜드 표엔 최근 28일 GMV·SOB를 병합해 재고 과다 판단 지원.
       timing=1 → 단계별 소요(ms)를 응답 _timing에 포함 + 서버 로그([inv-timing])에 기록(성능 실측용)."""
    t0 = time.perf_counter()
    r = invtab.compute(f, int(limit))
    t1 = time.perf_counter()
    if not r.get("empty") and r.get("rows"):
        _add_catalog(r["rows"])   # 스타일넘버·정상가·판매가 (#1, #4)
    t2 = time.perf_counter()
    if not r.get("empty"):
        _add_brand_gmv(r, f)      # 브랜드별 GMV·SOB·재고/매출 배수
    t3 = time.perf_counter()
    tm = {"compute_ms": round((t1 - t0) * 1000), "catalog_ms": round((t2 - t1) * 1000),
          "brand_gmv_ms": round((t3 - t2) * 1000), "total_ms": round((t3 - t0) * 1000),
          "n_rows": len(r.get("rows") or []), "stores": len(r.get("store_cols") or [])}
    logging.warning("[inv-timing] %s filters=%s", tm, {k: v for k, v in (f or {}).items() if v})
    if timing:
        r["_timing"] = tm
    return r


@app.get("/api/inventory.csv")
def inventory_csv(f: dict = Depends(get_filters),
                  _: str = Depends(require_user), __: None = Depends(require_ready)):
    import io, csv
    header, rows = invtab.csv_rows(f)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    data = ("﻿" + buf.getvalue()).encode("utf-8")
    return _csv_response(data, "offline_inventory_long.csv")


@app.get("/api/inventory/brands.csv")
def inventory_brands_csv(f: dict = Depends(get_filters),
                         _: str = Depends(require_user), __: None = Depends(require_ready)):
    """브랜드별 점재고 CSV — 매장 분리(long): (브랜드 × 매장)당 점재고수량·UID·컬러SKU·바코드SKU."""
    import io, csv
    header, rows = invtab.brand_csv_rows(f)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    data = ("﻿" + buf.getvalue()).encode("utf-8")
    return _csv_response(data, "inventory_by_brand_store.csv")


@app.get("/api/customer")
def customer(date_from: str | None = None, date_to: str | None = None,
             stores: list[str] = Query(default=[], alias="store"), type: list[str] = Query(default=[]),
             _: str = Depends(require_user), __: None = Depends(require_ready)):
    """고객·외국인 탭 — 인구통계(성별/연령/회원). 고객요약 테이블 기준(기간·매장·매장타입만 반영).
    주의: 파라미터명 stores (store는 import한 모듈명이라 섀도잉 금지)."""
    cl, params = [], []
    if date_from:
        cl.append("CAST(sales_date AS DATE) >= ?"); params.append(date_from)
    if date_to:
        cl.append("CAST(sales_date AS DATE) <= ?"); params.append(date_to)
    if stores:
        cl.append(f"store_name IN ({','.join(['?'] * len(stores))})"); params += list(stores)
    if type:
        cl.append(f"shop_type IN ({','.join(['?'] * len(type))})"); params += list(type)
    where = (" WHERE " + " AND ".join(cl)) if cl else ""

    def agg(col: str):
        df = store.query(f'SELECT {col} AS "name", CAST(sum(gmv) AS DOUBLE) gmv '
                         f"FROM customer{where} GROUP BY 1 ORDER BY gmv DESC", params)
        return [{"name": r.name, "gmv": _num(r.gmv)} for r in df.itertuples()]

    return {"sex": agg("sex"), "age": agg("age_band"), "member": agg("member")}


def _traffic_where(date_from, date_to, stores, types):
    cl, p = [], []
    if date_from:
        cl.append("sales_date >= CAST(? AS DATE)"); p.append(date_from)
    if date_to:
        cl.append("sales_date < CAST(? AS DATE) + INTERVAL 1 DAY"); p.append(date_to)
    if stores:
        cl.append("store_name IN (%s)" % ",".join(["?"] * len(stores))); p += list(stores)
    if types:
        cl.append("shop_type IN (%s)" % ",".join(["?"] * len(types))); p += list(types)
    return (" WHERE " + " AND ".join(cl)) if cl else "", p


@app.get("/api/footfall")
def footfall(date_from: str | None = None, date_to: str | None = None,
             stores: list[str] = Query(default=[], alias="store"), type: list[str] = Query(default=[]),
             _: str = Depends(require_user), __: None = Depends(require_ready)):
    """매장 입객수 + 구매전환율(=구매건수/입객). 기간·매장·매장타입 필터. footfall 캐시 없으면 available=False."""
    w, p = _traffic_where(date_from, date_to, stores, type)
    try:
        vis = store.query(f"SELECT store_name, ANY_VALUE(shop_type) shop_type, "
                          f"CAST(sum(visitors) AS DOUBLE) visitors FROM footfall{w} GROUP BY store_name", p)
    except Exception:
        return {"available": False, "rows": [], "totals": {}}
    rec = store.query(f"SELECT store_name, CAST(COUNT(DISTINCT order_id) AS DOUBLE) receipts, "
                      f"CAST(sum(gmv) AS DOUBLE) gmv FROM receipts{w} GROUP BY store_name", p)
    rmap = {r.store_name: (_num(r.receipts), _num(r.gmv)) for r in rec.itertuples()}
    rows = []
    for r in vis.itertuples():
        v = _num(r.visitors); rc, g = rmap.get(r.store_name, (0.0, 0.0))
        rows.append({"store_name": r.store_name, "shop_type": r.shop_type, "visitors": v,
                     "receipts": rc, "gmv": g,
                     "conversion": (rc / v * 100) if v else 0, "aov": (g / rc) if rc else 0})
    rows.sort(key=lambda x: -x["visitors"])
    tv = sum(x["visitors"] for x in rows); tr = sum(x["receipts"] for x in rows); tg = sum(x["gmv"] for x in rows)
    return {"available": True, "rows": rows,
            "totals": {"visitors": tv, "receipts": tr, "gmv": tg,
                       "conversion": (tr / tv * 100) if tv else 0, "aov": (tg / tr) if tr else 0}}


@app.get("/api/footfall/trend")
def footfall_trend(date_from: str | None = None, date_to: str | None = None,
                   stores: list[str] = Query(default=[], alias="store"), type: list[str] = Query(default=[]),
                   gran: str = "day", _: str = Depends(require_user), __: None = Depends(require_ready)):
    """입객수 추이 — 일/주/월 버킷. 기간·매장·매장타입 필터(트래픽 기준). footfall 캐시 없으면 available=False."""
    w, p = _traffic_where(date_from, date_to, stores, type)
    bucket = {"week": "CAST(date_trunc('week', sales_date) AS DATE)",
              "month": "CAST(date_trunc('month', sales_date) AS DATE)"}.get(gran, "CAST(sales_date AS DATE)")
    try:
        df = store.query(f"SELECT {bucket} AS bucket, CAST(sum(visitors) AS DOUBLE) visitors "
                         f"FROM footfall{w} GROUP BY 1 ORDER BY 1", p)
    except Exception:
        return {"available": False, "rows": []}
    return {"available": True,
            "rows": [{"bucket": str(r.bucket)[:10], "visitors": _num(r.visitors)} for r in df.itertuples()]}


@app.get("/api/customer/country")
def customer_country(date_from: str | None = None, date_to: str | None = None,
                     stores: list[str] = Query(default=[], alias="store"), type: list[str] = Query(default=[]),
                     brand: list[str] = Query(default=[]), brand_ex: list[str] = Query(default=[]),
                     concept: list[str] = Query(default=[]),
                     limit: int = 20, _: str = Depends(require_user), __: None = Depends(require_ready)):
    """글로벌 고객 국가별 GMV(면세환급 국적 기준, gross). 기간·매장·매장타입·브랜드·컨셉 필터.
       브랜드·컨셉은 global_customer 캐시에 brand_nm/concept 열이 있을 때만 적용(재적재 전 구버전 캐시는 자동 skip).
       캐시 없으면 available=False."""
    w, p = _traffic_where(date_from, date_to, stores, type)
    # 재적재로 brand_nm/concept 열이 생긴 경우에만 브랜드·컨셉 필터 적용(구버전 캐시 호환)
    try:
        cols = set(store.query("SELECT * FROM global_customer LIMIT 0").columns)
    except Exception:
        return {"available": False, "rows": [], "total_gmv": 0, "countries": 0}
    extra, ep = [], []
    if "brand_nm" in cols:
        if brand:
            extra.append(f"brand_nm IN ({','.join(['?'] * len(brand))})"); ep += list(brand)
        if brand_ex:
            extra.append(f"brand_nm NOT IN ({','.join(['?'] * len(brand_ex))})"); ep += list(brand_ex)
    if "concept" in cols and concept:
        extra.append(f"concept IN ({','.join(['?'] * len(concept))})"); ep += list(concept)
    if extra:
        w = (w + " AND " if w else " WHERE ") + " AND ".join(extra)
        p = p + ep
    try:
        df = store.query(f"SELECT nationality, CAST(sum(gmv) AS DOUBLE) gmv, "
                         f"CAST(sum(buyers) AS DOUBLE) buyers FROM global_customer{w} "
                         f"GROUP BY 1 ORDER BY gmv DESC", p)
    except Exception:
        return {"available": False, "rows": [], "total_gmv": 0, "countries": 0}
    tot = float(df["gmv"].sum()) if len(df) else 0.0
    rows = [{"nationality": r.nationality, "gmv": _num(r.gmv), "buyers": int(_num(r.buyers)),
             "share": (_num(r.gmv) / tot * 100) if tot else 0} for r in df.head(int(limit)).itertuples()]
    return {"available": True, "rows": rows, "total_gmv": tot, "countries": int(len(df))}


@app.get("/api/sales/brands")
def sales_brands(f: dict = Depends(get_filters),
                 _: str = Depends(require_user), __: None = Depends(require_ready)):
    """판매 탭 — 브랜드별 상세(사업구분×브랜드). 할인율·외국인비중 포함."""
    where, params = build_where(f)
    df = store.query(f"""
        SELECT business_type, brand_nm, CAST(sum(qty) AS DOUBLE) qty, CAST(sum(gmv) AS DOUBLE) gmv,
               CAST(sum(normal_amt) AS DOUBLE) normal_amt, CAST(sum(pay) AS DOUBLE) pay,
               CAST(sum(foreign_gmv) AS DOUBLE) foreign_gmv, count(DISTINCT goods_no) goods
        FROM sales{where} GROUP BY business_type, brand_nm HAVING sum(qty) > 0 ORDER BY gmv DESC""", params)
    out = []
    for r in df.itertuples():
        gmv, normal, fgn = _num(r.gmv), _num(r.normal_amt), _num(r.foreign_gmv)
        out.append({"business_type": r.business_type, "brand_nm": r.brand_nm, "qty": _num(r.qty),
                    "gmv": gmv, "normal_amt": normal, "pay": _num(r.pay), "foreign_gmv": fgn,
                    "goods": int(_num(r.goods)),
                    "discount_rate": (1 - gmv / normal) * 100 if normal else 0,
                    "foreign_ratio": (fgn / gmv * 100) if gmv else 0})
    # 순이익(Net Take)·공헌이익(CP) 브랜드 합 (settlement, editorial_summary_v)
    stl = _settlement_by_brand(f)
    for r in out:
        nc = stl.get((r["business_type"], r["brand_nm"]))
        r["net_take"] = nc[0] if nc else None
        r["cp"] = nc[1] if nc else None
    # 점별 재고(브랜드 합) 부여 (#2)
    store_cols = prodmeta.store_columns()
    stk = prodmeta.stock_by_brand([r["brand_nm"] for r in out])
    for r in out:
        s = stk.get(r["brand_nm"], {})
        for col in store_cols:
            r[col] = s.get(col, 0)
    return {"rows": out, "store_cols": store_cols}


def _goods_detail(f: dict, limit: int | None = None):
    """판매 탭 — 상품별 상세(판매 집계 + 상품 재고 점재고합계/허브합계)."""
    where, params = build_where(f)
    df = store.query(f"""
        SELECT business_type, cat_top, cat_large, cat_medium, brand_nm, goods_no,
               any_value(goods_nm) goods_nm, CAST(sum(qty) AS DOUBLE) qty, CAST(sum(gmv) AS DOUBLE) gmv,
               CAST(sum(normal_amt) AS DOUBLE) normal_amt, CAST(sum(pay) AS DOUBLE) pay,
               CAST(sum(foreign_gmv) AS DOUBLE) foreign_gmv
        FROM sales{where} GROUP BY business_type, cat_top, cat_large, cat_medium, brand_nm, goods_no
        HAVING sum(qty) > 0 ORDER BY gmv DESC{f" LIMIT {int(limit)}" if limit else ""}""", params)
    inv = store.get_inventory_goods()
    ic = daily._inv_cols(list(inv.columns))
    invs = inv[["goods_no", ic["store_stock"], ic["hub_total"]]].rename(
        columns={ic["store_stock"]: "jaego", ic["hub_total"]: "hub"})
    df = df.merge(invs, on="goods_no", how="left")
    df["jaego"] = df["jaego"].fillna(0)
    df["hub"] = df["hub"].fillna(0)
    stl = _settlement_by_goods(f)   # goods_no별 순이익(Net Take)·CP (settlement 캐시 없으면 {})
    out = []
    for r in df.itertuples():
        gmv, normal, fgn = _num(r.gmv), _num(r.normal_amt), _num(r.foreign_gmv)
        qv, pv = _num(r.qty), _num(r.pay)
        nt_cp = stl.get(int(r.goods_no))   # (net_take, cp) or None(미커버 → 화면 '—')
        out.append({"business_type": r.business_type, "cat_top": r.cat_top, "cat_large": r.cat_large,
                    "cat_medium": r.cat_medium, "brand_nm": r.brand_nm, "goods_no": int(r.goods_no),
                    "goods_nm": r.goods_nm, "qty": qv, "gmv": gmv, "normal_amt": normal,
                    "pay": pv, "foreign_gmv": fgn,
                    # 실판매단가 = 실제 팔린 평균 단가(세일 반영). bizest.goods.price(=정가)보다 정확.
                    "sale_unit": (gmv / qv) if qv else 0,
                    # 실결제단가 = 쿠폰·적립 반영 최종 결제 단가.
                    "pay_unit": (pv / qv) if qv else 0,
                    "discount_rate": (1 - gmv / normal) * 100 if normal else 0,
                    "foreign_ratio": (fgn / gmv * 100) if gmv else 0,
                    # 순이익(Net Take)·공헌이익(CP) — editorial_summary_v. 미커버 상품은 None(화면 '—').
                    "net_take": nt_cp[0] if nt_cp else None,
                    "cp": nt_cp[1] if nt_cp else None,
                    "jaego": _num(r.jaego), "hub": _num(r.hub)})
    return out


@app.get("/api/sales/goods")
def sales_goods(f: dict = Depends(get_filters), limit: int = 1500,
                _: str = Depends(require_user), __: None = Depends(require_ready)):
    rows = _goods_detail(f, limit)
    store_cols = prodmeta.store_columns()
    _add_catalog(rows)                          # 스타일넘버·정상가·판매가 (#1·#4)
    _add_store_stock_goods(rows, store_cols)    # 점별 재고 (#2)
    return {"rows": rows, "store_cols": store_cols}


def _goods_store_long(f: dict):
    """판매 CSV(long)용 — (매장 × 상품)별 판매지표 + 그 매장의 점재고. 화면 피벗(매장=열)을 행으로 푼 형태."""
    where, params = build_where(f)
    df = store.query(f"""
        SELECT store_name, business_type, cat_top, cat_large, cat_medium, brand_nm, goods_no,
               any_value(goods_nm) goods_nm, CAST(sum(qty) AS DOUBLE) qty, CAST(sum(gmv) AS DOUBLE) gmv,
               CAST(sum(normal_amt) AS DOUBLE) normal_amt, CAST(sum(pay) AS DOUBLE) pay,
               CAST(sum(foreign_gmv) AS DOUBLE) foreign_gmv
        FROM sales{where}
        GROUP BY store_name, business_type, cat_top, cat_large, cat_medium, brand_nm, goods_no
        HAVING sum(qty) <> 0 OR sum(gmv) <> 0 ORDER BY gmv DESC""", params)
    try:   # (goods_no × 매장) 점재고 조인
        stk = store.query('SELECT goods_no, store_name, CAST(sum("점재고") AS DOUBLE) stock '
                          "FROM inventory_store_long GROUP BY 1, 2")
        df = df.merge(stk, on=["goods_no", "store_name"], how="left")
    except Exception:
        df["stock"] = 0
    df["stock"] = df["stock"].fillna(0)
    try:   # (매장 × 상품) 순이익(Net Take)·공헌이익(CP) 조인 — editorial_summary_v
        ws, ps = build_where_settlement(f)
        stl = store.query(f"""SELECT store_name, goods_no, CAST(sum(net_take) AS DOUBLE) net_take,
            CAST(sum(cp) AS DOUBLE) cp FROM settlement{ws} GROUP BY store_name, goods_no""", ps)
        df = df.merge(stl, on=["store_name", "goods_no"], how="left")
    except Exception:
        df["net_take"] = 0.0; df["cp"] = 0.0
    df["net_take"] = df["net_take"].fillna(0.0)
    df["cp"] = df["cp"].fillna(0.0)
    return df


def _sales_option_where(f: dict):
    """sales_option(옵션단위 신선 판매) 공통필터 WHERE — 모든 컬럼 보유(so.* 직접 적용)."""
    cl, pr = [], []
    if f.get("date_from"):
        cl.append("so.sales_date >= CAST(? AS DATE)"); pr.append(f["date_from"])
    if f.get("date_to"):
        cl.append("so.sales_date < CAST(? AS DATE) + INTERVAL 1 DAY"); pr.append(f["date_to"])
    for key, col in (("biz", "business_type"), ("type", "shop_type"), ("store", "store_name"),
                     ("brand", "brand_nm"), ("cat_top", "cat_top"), ("cat_large", "cat_large"),
                     ("cat_medium", "cat_medium"), ("md", "off_md_id"), ("concept", "concept")):
        vals = f.get(key)
        if vals:
            cl.append(f"so.{col} IN ({','.join(['?'] * len(vals))})"); pr += list(vals)
    if f.get("goods"):
        g = [int(x) for x in f["goods"]]
        cl.append(f"so.goods_no IN ({','.join(['?'] * len(g))})"); pr += g
    if f.get("name_like"):
        cl.append("lower(so.goods_nm) LIKE ?"); pr.append("%" + str(f["name_like"]).lower() + "%")
    if f.get("brand_ex"):
        cl.append(f"so.brand_nm NOT IN ({','.join(['?'] * len(f['brand_ex']))})"); pr += list(f["brand_ex"])
    if f.get("running"):
        cl.append("so.is_running = 1")
    return (" WHERE " + " AND ".join(cl)) if cl else "", pr


def _settlement_option_df(f: dict):
    """CSV용 (매출일자 × 매장 × 상품 × 옵션) — 베이스=sales_option(신선, 오늘 포함),
       순이익(NetTake)·CP는 settlement_option(익일 반영) LEFT JOIN(최근분은 공란 가능) + 점재고.
       sales_option 캐시 없으면 None → 상위에서 goods 단위 폴백."""
    where, params = _sales_option_where(f)
    # 순이익/CP: 옵션명이 MOSS↔정산 간 표기 차이로 정확 매칭률이 낮아, goods(일자×매장×상품) 단위
    # 정산값을 옵션 GMV 비중으로 배분(전 옵션 커버 + goods 합계는 정산과 일치). 정산 미반영분(오늘 등)은 공란.
    # foreign_gmv(외국인GMV)·sku_id 열은 신규 → 구 캐시(컬럼 없음)엔 0/'' 로 폴백(fg/sk 플래그).
    try:
        _sk = "sku_id" in set(store.query("SELECT * FROM sales_option LIMIT 0").columns)
    except Exception:
        _sk = False
    _cols_base = """so.sales_date, so.store_name, so.business_type, so.brand_nm,
                   so.cat_top, so.cat_large, so.cat_medium, so.goods_no, so.goods_nm, so.option_nm, so.sku_id,
                   so.qty, so.gmv, so.normal_amt, so.pay, so.foreign_gmv"""

    def _so_cte(fg: bool) -> str:
        fexpr = "CAST(sum(so.foreign_gmv) AS DOUBLE)" if fg else "CAST(0 AS DOUBLE)"
        skexpr = "max(CAST(so.sku_id AS STRING))" if _sk else "CAST('' AS STRING)"   # 옵션당 SKU ID
        return f"""
            WITH so AS (
                SELECT so.sales_date, so.store_name, so.business_type, so.brand_nm,
                       so.cat_top, so.cat_large, so.cat_medium, so.goods_no,
                       any_value(so.goods_nm) goods_nm, so.option_nm, {skexpr} sku_id,
                       CAST(sum(so.qty) AS DOUBLE) qty, CAST(sum(so.gmv) AS DOUBLE) gmv,
                       CAST(sum(so.normal_amt) AS DOUBLE) normal_amt, CAST(sum(so.pay) AS DOUBLE) pay,
                       {fexpr} foreign_gmv
                FROM sales_option so
                {where}
                GROUP BY so.sales_date, so.store_name, so.business_type, so.brand_nm,
                         so.cat_top, so.cat_large, so.cat_medium, so.goods_no, so.option_nm
                HAVING sum(so.qty) <> 0 OR sum(so.gmv) <> 0
            ),
            sog AS (SELECT sales_date, store_name, goods_no, sum(gmv) goods_gmv FROM so GROUP BY 1, 2, 3)"""

    def _q(fg: bool, settlement: bool) -> str:
        if settlement:
            return f"""{_so_cte(fg)},
                stg AS (SELECT sales_date, store_name, goods_no, sum(net_take) nt, sum(cp) cp FROM settlement_option GROUP BY 1, 2, 3)
                SELECT {_cols_base},
                       CAST(stg.nt * (so.gmv / NULLIF(sog.goods_gmv, 0)) AS DOUBLE) net_take,
                       CAST(stg.cp * (so.gmv / NULLIF(sog.goods_gmv, 0)) AS DOUBLE) cp
                FROM so
                JOIN sog ON sog.sales_date = so.sales_date AND sog.store_name = so.store_name AND sog.goods_no = so.goods_no
                LEFT JOIN stg ON stg.sales_date = so.sales_date AND stg.store_name = so.store_name AND stg.goods_no = so.goods_no
                ORDER BY so.sales_date, so.store_name, so.gmv DESC"""
        return f"""{_so_cte(fg)}
                SELECT {_cols_base}, CAST(NULL AS DOUBLE) net_take, CAST(NULL AS DOUBLE) cp
                FROM so JOIN sog ON sog.sales_date = so.sales_date AND sog.store_name = so.store_name AND sog.goods_no = so.goods_no
                ORDER BY so.sales_date, so.store_name, so.gmv DESC"""

    df = None
    for fg, stl in ((True, True), (True, False), (False, True), (False, False)):
        try:
            df = store.query(_q(fg, stl), params)
            break
        except Exception:
            df = None
    if df is None:
        return None   # sales_option 캐시 자체가 없을 때만 → goods 단위 폴백
    try:   # (goods_no × 매장) 점재고(goods 단위) 조인 — 옵션별로 반복 표기
        stk = store.query('SELECT goods_no, store_name, CAST(sum("점재고") AS DOUBLE) stock '
                          "FROM inventory_store_long GROUP BY 1, 2")
        df = df.merge(stk, on=["goods_no", "store_name"], how="left")
    except Exception:
        df["stock"] = 0
    df["stock"] = df["stock"].fillna(0)
    return df


@app.get("/api/sales/goods.csv")
def sales_goods_csv(f: dict = Depends(get_filters),
                    _: str = Depends(require_user), __: None = Depends(require_ready)):
    """판매 CSV — tidy/long. sales_option(신선, 오늘 포함) 있으면 (매출일자 × 매장 × 상품 × 옵션)당 1행
       (순이익·CP는 settlement goods단위를 GMV비중 배분), 캐시 없으면 (매장 × 상품) goods 단위로 폴백."""
    import io, csv, traceback
    try:
        return _sales_goods_csv_impl(f, io, csv)
    except Exception as e:
        logging.error("sales_goods_csv failed: %s\n%s", e, traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"CSV 생성 오류: {type(e).__name__}: {e}")


def _sales_goods_csv_impl(f: dict, io, csv):
    df = _settlement_option_df(f)
    buf = io.StringIO()
    w = csv.writer(buf)
    if df is not None and not df.empty:
        cat = prodmeta.goods_catalog([int(x) for x in df["goods_no"].unique().tolist()])
        w.writerow(["SKU ID", "매출일자", "매장", "대카테", "중카테", "브랜드", "UID", "스타일넘버", "상품명", "대표이미지", "옵션",
                    "정상가", "판매가(온라인)", "실판매가", "순판매수량", "GMV", "외국인GMV", "내국인GMV",
                    "정상가매출", "실결제", "순이익(NetTake)", "공헌이익(CP)", "점재고"])
        for r in df.itertuples():
            c = cat.get(int(r.goods_no), {})
            q = int(_num(r.qty))
            gmv, fgn = int(_num(r.gmv)), int(_num(getattr(r, "foreign_gmv", 0)))
            w.writerow([str(getattr(r, "sku_id", "") or ""),
                        str(r.sales_date)[:10], r.store_name, r.cat_large, r.cat_medium, r.brand_nm,
                        int(r.goods_no), c.get("style_no", ""), r.goods_nm, c.get("img_url", ""), r.option_nm,
                        int(c.get("normal_price", 0)), int(c.get("sale_price", 0)),
                        int(_num(r.gmv) / q) if q else 0,
                        q, gmv, fgn, gmv - fgn,   # 외국인(면세 tax_refund) / 내국인 = GMV − 외국인
                        int(_num(r.normal_amt)), int(_num(r.pay)),
                        int(_num(r.net_take)), int(_num(r.cp)), int(_num(r.stock))])
        fname = "offline_sales_by_date_option.csv"
    else:
        df = _goods_store_long(f)
        cat = prodmeta.goods_catalog([int(x) for x in df["goods_no"].tolist()]) if not df.empty else {}
        w.writerow(["매장", "사업구분", "최상위", "대카테", "중카테", "브랜드", "UID", "스타일넘버", "상품명",
                    "정상가", "판매가(온라인)", "실판매가", "순판매수량", "GMV", "정상가매출", "실결제", "외국인GMV",
                    "순이익(NetTake)", "공헌이익(CP)", "점재고"])
        for r in df.itertuples():
            c = cat.get(int(r.goods_no), {})
            q = int(_num(r.qty))
            w.writerow([r.store_name, r.business_type, r.cat_top, r.cat_large, r.cat_medium, r.brand_nm,
                        int(r.goods_no), c.get("style_no", ""), r.goods_nm,
                        int(c.get("normal_price", 0)), int(c.get("sale_price", 0)),
                        int(_num(r.gmv) / q) if q else 0,
                        q, int(_num(r.gmv)), int(_num(r.normal_amt)),
                        int(_num(r.pay)), int(_num(r.foreign_gmv)),
                        int(_num(r.net_take)), int(_num(r.cp)), int(_num(r.stock))])
        fname = "offline_sales_by_store_goods.csv"
    data = ("﻿" + buf.getvalue()).encode("utf-8")
    return _csv_response(data, fname)


@app.get("/api/sales/brands.csv")
def sales_brands_csv(f: dict = Depends(get_filters),
                     _: str = Depends(require_user), __: None = Depends(require_ready)):
    """브랜드별 상세 CSV — **일자(YYYY-MM-DD) × 브랜드 × 매장** long. (일자·업체코드·브랜드코드·브랜드·매장)당 1행.
       GMV/판매는 기간필터 반영을 일자로 분해. 업체코드=company_id, 브랜드코드=brand_id.
       ★GMV=0 행은 제외(WHERE s.gmv<>0) → 판매 없이 재고만 있는 행도 자동 제거.
       재고(점재고)는 '현재 스냅샷'(일자 무관) — 각 일자 행에 같은 현재고가 반복되니 일자 합산 금지."""
    import io, csv, traceback

    def _code(v):   # company_id/brand_id/일자(문자열) → 공란 안전
        if v is None:
            return ""
        if isinstance(v, float) and math.isnan(v):
            return ""
        return str(v)

    try:
        where, psales = build_where(f)
        f_nodate = {**f, "date_from": None, "date_to": None}   # 재고 goods 스코프는 날짜 제외(현재고)
        wnd, pnd = build_where(f_nodate)
        df = store.query(f"""
            WITH s AS (
                SELECT strftime(sales_date, '%Y-%m-%d') AS d,
                       business_type, company_id, brand_id, brand_nm, store_name,
                       CAST(sum(qty) AS DOUBLE) qty, CAST(sum(gmv) AS DOUBLE) gmv,
                       CAST(sum(normal_amt) AS DOUBLE) normal_amt, CAST(sum(pay) AS DOUBLE) pay,
                       CAST(sum(foreign_gmv) AS DOUBLE) foreign_gmv
                FROM sales{where} GROUP BY 1, 2, 3, 4, 5, 6 HAVING sum(qty) <> 0 OR sum(gmv) <> 0
            ),
            bbiz AS (SELECT brand_nm, any_value(business_type) bt FROM s GROUP BY brand_nm),
            bcode AS (SELECT brand_nm, any_value(company_id) cid, any_value(brand_id) bid FROM s GROUP BY brand_nm),
            gset AS (SELECT DISTINCT goods_no FROM sales{wnd}),
            dmap AS (SELECT DISTINCT goods_no, brand_nm FROM sales),
            k AS (
                SELECT dmap.brand_nm, i.store_name, CAST(sum(i."점재고") AS DOUBLE) stock
                FROM inventory_store_long i
                JOIN dmap ON dmap.goods_no = i.goods_no
                WHERE i.goods_no IN (SELECT goods_no FROM gset)
                  AND dmap.brand_nm IN (SELECT brand_nm FROM s)
                GROUP BY 1, 2
            )
            SELECT s.d AS d,
                   COALESCE(bbiz.bt, '') business_type,
                   COALESCE(s.company_id, bcode.cid) company_id,
                   COALESCE(s.brand_id, bcode.bid) brand_id,
                   COALESCE(s.brand_nm, k.brand_nm) brand_nm,
                   COALESCE(s.store_name, k.store_name) store_name,
                   COALESCE(s.qty, 0) qty, COALESCE(s.gmv, 0) gmv, COALESCE(s.normal_amt, 0) normal_amt,
                   COALESCE(s.pay, 0) pay, COALESCE(s.foreign_gmv, 0) foreign_gmv,
                   COALESCE(k.stock, 0) stock
            FROM s FULL OUTER JOIN k ON k.brand_nm = s.brand_nm AND k.store_name = s.store_name
            LEFT JOIN bbiz ON bbiz.brand_nm = COALESCE(s.brand_nm, k.brand_nm)
            LEFT JOIN bcode ON bcode.brand_nm = COALESCE(s.brand_nm, k.brand_nm)
            WHERE COALESCE(s.gmv, 0) <> 0
            ORDER BY brand_nm, d, gmv DESC, store_name""", psales + pnd)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["일자", "사업구분", "업체코드", "브랜드코드", "브랜드", "매장", "순판매수량", "GMV",
                    "정상가매출", "실결제", "외국인GMV", "할인율%", "점재고"])
        for r in df.itertuples():
            gmv, normal = _num(r.gmv), _num(r.normal_amt)
            w.writerow([_code(r.d), r.business_type, _code(r.company_id), _code(r.brand_id),
                        r.brand_nm, r.store_name, int(_num(r.qty)), int(gmv), int(normal),
                        int(_num(r.pay)), int(_num(r.foreign_gmv)),
                        round((1 - gmv / normal) * 100, 1) if normal else 0, int(_num(r.stock))])
        data = ("﻿" + buf.getvalue()).encode("utf-8")
        return _csv_response(data, "offline_sales_by_brand_store_daily.csv")
    except Exception as e:
        logging.error("sales_brands_csv failed: %s\n%s", e, traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"브랜드 CSV 오류: {type(e).__name__}: {e}")


@app.get("/api/sales/stores.csv")
def sales_stores_csv(f: dict = Depends(get_filters),
                     _: str = Depends(require_user), __: None = Depends(require_ready)):
    """매장별 GMV CSV — **일자(YYYY-MM-DD) × 매장** 단위. 사이드바 필터(기간·매장·브랜드·카테·사업구분·MD·UID) 반영.
       열 = 일자·매장·매장타입·순판매수량·GMV·외국인GMV·내국인GMV·정상가매출·실결제·할인율%."""
    import io, csv
    where, params = build_where(f)
    df = store.query(f"""
        SELECT strftime(sales_date, '%Y-%m-%d') AS d, store_name, any_value(shop_type) shop_type,
               CAST(sum(qty) AS DOUBLE) qty, CAST(sum(gmv) AS DOUBLE) gmv,
               CAST(sum(foreign_gmv) AS DOUBLE) foreign_gmv,
               CAST(sum(normal_amt) AS DOUBLE) normal_amt, CAST(sum(pay) AS DOUBLE) pay
        FROM sales{where} GROUP BY 1, 2 HAVING sum(qty) <> 0 OR sum(gmv) <> 0
        ORDER BY store_name, d""", params)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["일자", "매장", "매장타입", "순판매수량", "GMV", "외국인GMV", "내국인GMV",
                "정상가매출", "실결제", "할인율%"])
    for r in df.itertuples():
        gmv, normal, fgn = _num(r.gmv), _num(r.normal_amt), _num(r.foreign_gmv)
        w.writerow([r.d, r.store_name, r.shop_type, int(_num(r.qty)), int(gmv), int(fgn), int(gmv - fgn),
                    int(normal), int(_num(r.pay)), round((1 - gmv / normal) * 100, 1) if normal else 0])
    data = ("﻿" + buf.getvalue()).encode("utf-8")
    return _csv_response(data, "offline_sales_by_date_store.csv")


@app.get("/api/pnl")
def pnl(mode: str = "month", period: str | None = None, level: str = "store",
        date_from: str | None = None, date_to: str | None = None,
        store_f: list[str] = Query(default=[], alias="store"),
        types_f: list[str] = Query(default=[], alias="type"),
        brand_f: list[str] = Query(default=[], alias="brand"),
        biz_f: list[str] = Query(default=[], alias="biz"),
        ctop_f: list[str] = Query(default=[], alias="cat_top"),
        clarge_f: list[str] = Query(default=[], alias="cat_large"),
        cmed_f: list[str] = Query(default=[], alias="cat_medium"),
        _: str = Depends(require_user), __: None = Depends(require_ready)):
    """손익(P&L) — 매장별(level=store) 또는 브랜드별(level=brand, 매장 필터) × 월마감/일마감/기간.
       공식 정산값(editorial): Net Take=profit, CP=contribution_profit_pre, GMV=정산(ord_amt),
       매장고정비=offline_cost. 당기 + 직전기간·전년동기간 CP 대비. settlement_daily 캐시 필요.
       mode=range + date_from/date_to → 임의 기간(직전 동일길이·전년동기간과 비교)."""
    import datetime as _dt, calendar as _cal
    try:
        mrow = store.query("SELECT CAST(max(sales_date) AS DATE) mx, CAST(min(sales_date) AS DATE) mn FROM settlement_daily").iloc[0]
        max_d, min_d = mrow["mx"], mrow["mn"]
    except Exception:
        return {"available": False, "rows": [], "months": [], "mode": mode}
    if max_d is None:
        return {"available": False, "rows": [], "months": [], "mode": mode}
    max_d = _dt.date.fromisoformat(str(max_d)[:10]); min_d = _dt.date.fromisoformat(str(min_d)[:10])

    def mrange(y, m):
        return _dt.date(y, m, 1), _dt.date(y, m, _cal.monthrange(y, m)[1])

    def yr_ago(d):
        try:
            return d.replace(year=d.year - 1)
        except ValueError:              # 2/29 → 전년 없음
            return d - _dt.timedelta(days=365)
    if mode == "range":
        # 임의 기간. 미지정 시 최신월 1일~max_d. from>to면 스왑.
        cf = _dt.date.fromisoformat(date_from) if date_from else max_d.replace(day=1)
        ct = _dt.date.fromisoformat(date_to) if date_to else max_d
        if cf > ct:
            cf, ct = ct, cf
        cur = (cf, ct)
        length = (ct - cf).days                     # 직전 동일길이 구간(바로 앞)
        pm = (cf - _dt.timedelta(days=length + 1), cf - _dt.timedelta(days=1))
        py = (yr_ago(cf), yr_ago(ct))               # 전년 동기간
        label = f"{cf.isoformat()} ~ {ct.isoformat()}"
    elif mode == "day":
        cd = _dt.date.fromisoformat(period) if period else max_d
        cur, pm, py = (cd, cd), (cd - _dt.timedelta(days=1),) * 2, (cd.replace(year=cd.year - 1),) * 2
        label = cd.isoformat()
    else:
        y, m = (int(period[:4]), int(period[5:7])) if period else (max_d.year, max_d.month)
        cur = mrange(y, m)
        pm = mrange(y - 1, 12) if m == 1 else mrange(y, m - 1)
        py = mrange(y - 1, m)
        label = f"{y:04d}-{m:02d}"

    gcol = "brand_nm" if level == "brand" else "store_name"
    is_goods = level == "goods"
    # 드릴 레벨별 소스: 매장/브랜드=settlement_daily(브랜드 그레인), 상품=settlement_option(goods 그레인, 고정비 없음).
    src = "settlement_option" if is_goods else "settlement_daily"
    try:
        src_cols = set(store.query(f"SELECT * FROM {src} LIMIT 0").columns)
    except Exception:
        src_cols = set()
    # 백단 필터: 그 소스에 실제 있는 컬럼만 적용(구 캐시/소스별 컬럼 차이 안전).
    wc, wp = [], []
    for vals, col in ((types_f, "shop_type"), (store_f, "store_name"), (brand_f, "brand_nm"),
                      (biz_f, "business_type"), (ctop_f, "cat_top"), (clarge_f, "cat_large"), (cmed_f, "cat_medium")):
        if vals and col in src_cols:
            wc.append(f"{col} IN ({','.join(['?'] * len(vals))})"); wp += list(vals)
    wextra = (" AND " + " AND ".join(wc)) if wc else ""

    key_sel = "goods_no k, any_value(goods_nm) gname" if is_goods else f"{gcol} k"
    group_by = "goods_no" if is_goods else gcol
    def agg(rng, cols):
        return store.query(f"""
            SELECT {key_sel}, {cols} FROM {src}
            WHERE sales_date >= CAST(? AS DATE) AND sales_date < CAST(? AS DATE) + INTERVAL 1 DAY{wextra}
            GROUP BY {group_by}""", [rng[0].isoformat(), rng[1].isoformat()] + wp)
    has_pay = "pay" in src_cols                          # 실결제(pay): settlement_daily는 재그레인 refresh 후, settlement_option은 상시
    pay_sel = "CAST(sum(pay) AS DOUBLE) pay" if has_pay else "CAST(NULL AS DOUBLE) pay"
    oc_sel = "CAST(sum(offline_cost) AS DOUBLE) offline_cost" if "offline_cost" in src_cols else "CAST(0 AS DOUBLE) offline_cost"
    try:                                                 # 소스 뷰 없거나(상품=settlement_option 미캐시) 쿼리 실패 → 빈 결과(안전)
        cur_df = agg(cur, "CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(net_take) AS DOUBLE) net_take, "
                          "CAST(sum(cp) AS DOUBLE) cp, " + oc_sel + ", "
                          "CAST(sum(normal_amt) AS DOUBLE) normal_amt, " + pay_sel + ", CAST(sum(qty) AS DOUBLE) qty, "
                          "any_value(shop_type) shop_type") if src_cols else None
        pmm = {r.k: _num(r.cp) for r in agg(pm, "CAST(sum(cp) AS DOUBLE) cp").itertuples()} if src_cols else {}
        pym = {r.k: _num(r.cp) for r in agg(py, "CAST(sum(cp) AS DOUBLE) cp").itertuples()} if src_cols else {}
    except Exception:
        cur_df, pmm, pym = None, {}, {}
    _d = lambda a, b: ((a - b) / abs(b) * 100) if b else None
    _rate = lambda a, b: round((a - b) / a * 100, 1) if (a and b is not None) else None  # a→b 할인율 =(a−b)/a

    rows = []
    for r in (cur_df.itertuples() if cur_df is not None else []):
        gmv, cp, nt = _num(r.gmv), _num(r.cp), _num(r.net_take)
        nm = _num(r.normal_amt)
        pay = _num(getattr(r, "pay", 0.0)) if has_pay else None
        pmc, pyc = pmm.get(r.k, 0.0), pym.get(r.k, 0.0)
        nm_disp = (getattr(r, "gname", None) or str(r.k)) if is_goods else r.k   # 상품은 상품명 표시
        rows.append({"name": nm_disp, "goods_no": (int(r.k) if is_goods else None),
                     "shop_type": getattr(r, "shop_type", ""),
                     "gmv": gmv, "net_take": nt, "cp": cp, "offline_cost": _num(r.offline_cost),
                     "qty": _num(r.qty), "normal_amt": nm, "pay": pay,
                     "dc1": _rate(nm, gmv),                 # 1차 할인율(정상가→GMV)
                     "dc2": _rate(gmv, pay),                # 2차 할인율(GMV→실결제)
                     "dc_ttl": _rate(nm, pay),              # TTL 할인율(정상가→실결제)
                     "cp_rate": (cp / (gmv / 1.1) * 100) if gmv else 0,
                     "nt_rate": (nt / gmv * 100) if gmv else 0,
                     "pm_cp": pmc, "pm_delta": _d(cp, pmc), "py_cp": pyc, "py_delta": _d(cp, pyc)})
    rows.sort(key=lambda x: -x["cp"])

    def T(k): return sum(x[k] for x in rows)
    tg, tcp, tnt, tpm, tpy = T("gmv"), T("cp"), T("net_take"), T("pm_cp"), T("py_cp")
    tnm = T("normal_amt"); tpay = sum(_num(x["pay"]) for x in rows) if has_pay else None
    for x in rows:                                        # GMV SOB(%) = 그 행 GMV ÷ 전체(합계) GMV
        x["sob"] = round(x["gmv"] / tg * 100, 1) if tg else None
    totals = {"name": "합계", "shop_type": "", "gmv": tg, "net_take": tnt, "cp": tcp,
              "offline_cost": T("offline_cost"), "qty": T("qty"), "normal_amt": tnm, "pay": tpay,
              "sob": 100.0 if tg else None,
              "dc1": _rate(tnm, tg), "dc2": _rate(tg, tpay), "dc_ttl": _rate(tnm, tpay),
              "cp_rate": (tcp / (tg / 1.1) * 100) if tg else 0, "nt_rate": (tnt / tg * 100) if tg else 0,
              "pm_cp": tpm, "pm_delta": _d(tcp, tpm), "py_cp": tpy, "py_delta": _d(tcp, tpy)}

    # 월 목록(월마감 셀렉트용)
    months = []
    yy, mm = min_d.year, min_d.month
    while (yy, mm) <= (max_d.year, max_d.month):
        months.append(f"{yy:04d}-{mm:02d}")
        mm = 1 if mm == 12 else mm + 1
        yy = yy + 1 if mm == 1 else yy
    # 잠정: 당기 종료일이 최근 ~2개월 이내면 CP·고정비 예측(미확정)
    provisional = cur[1] >= (max_d.replace(day=1) - _dt.timedelta(days=62))
    return {"available": True, "mode": mode, "level": level, "period": label,
            "rows": rows, "totals": totals, "provisional": provisional,
            "months": months[::-1], "max_date": max_d.isoformat(), "min_date": min_d.isoformat(),
            "range": {"from": cur[0].isoformat(), "to": cur[1].isoformat()}}


class FloorSave(BaseModel):
    month: str
    store: str
    assignments: dict


@app.get("/api/floor")
def floor_get(month: str | None = None,
              _: str = Depends(require_user), __: None = Depends(require_ready)):
    """층 지정 탭 — 대상 매장(킥스 홍대/성수)·재고보유 브랜드·현재 (월×매장×브랜드)→층 매핑."""
    return floor.tab_payload(month)


@app.post("/api/floor")
def floor_post(body: FloorSave, _: str = Depends(require_user)):
    """층 지정 저장 — 월×매장의 브랜드→층 매핑을 GCS(floor_map.json)에 기록."""
    if body.store not in floor.FLOOR_STORES:
        raise HTTPException(status_code=400, detail=f"unknown store: {body.store}")
    floor.save_assignments(body.month, body.store, body.assignments or {})
    return {"ok": True}


@app.get("/api/floor/sales")
def floor_sales_ep(f: dict = Depends(get_filters),
                   _: str = Depends(require_user), __: None = Depends(require_ready)):
    """킥스 홍대·성수 층별 매출 — 선택 기간/필터(매장 제외)를 각 매출의 월별 층맵으로 집계."""
    f2 = {**f, "store": None}            # 매장 필터 무시(대상=킥스 홍대/성수 고정)
    where, params = build_where(f2)
    return floor.floor_sales(where, params)


@app.get("/api/daily")
def daily_report(basis: str | None = None, seg: str | None = None, grp: str | None = None,
                 _: str = Depends(require_user), __: None = Depends(require_ready)):
    """통합 데일리 리포트 탭 — 최신 데이터일 기준 일별 리포트. basis=최상위카테, seg=매입/위탁,
       grp=매장그룹(킥스/킥스외) 세그먼트로 재계산. (전일 종합·액션포인트·주목상품 4일·TOP100·재고보충)."""
    return daily.report(basis, seg, grp)


@app.get("/api/daily/restock.csv")
def daily_restock_csv(basis: str | None = None, seg: str | None = None, grp: str | None = None,
                      _: str = Depends(require_user), __: None = Depends(require_ready)):
    """재고보충 필요 상품 전체 CSV (캡 없음) — 허브 발주용. UTF-8 BOM."""
    import io, csv
    d0, rows = daily.restock_full(basis, seg, grp)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["매장", "브랜드", "UID", "상품명", "전일판매", "점재고", "물류 가용"])
    for r in rows:
        w.writerow([r["store"], r["brand"], r["goods_no"], r["name"],
                    int(r["sold"]), int(r["store_stock"]), int(r["hub_total"])])
    data = ("﻿" + buf.getvalue()).encode("utf-8")     # BOM → Excel 한글 정상
    fname = f"restock_{d0 or 'empty'}.csv"
    return _csv_response(data, fname)


# 통합 IPS — 브랜드×구분(매입/위탁) 단일 뷰. 공통 필터 미적용(독립 탭). CP는 Phase1에서 숨김.
_IPS_ID_COLS = ("sil", "gubun", "brand_code", "com_id", "brand_nm")
# 합계에서 단순 합산하면 안 되는 파생지표(비율/일수) — 합계행에서 재계산.
_IPS_DERIVED = {"sell_through", "days_all", "days_off", "normal_price"}


def _ips_week_labels():
    """주차 라벨(W0=직전 완료주 월~일). Spark DATE_TRUNC('WEEK')=월요일 시작과 동일하게 계산."""
    import datetime as _dt
    today = _dt.date.fromisoformat(store.today_kst())
    ws = today - _dt.timedelta(days=today.weekday())   # 이번 주 월요일
    out = {}
    for i in range(4):
        s = ws - _dt.timedelta(days=7 * (i + 1))
        e = ws - _dt.timedelta(days=7 * i + 1)
        out[f"w{i}"] = f"{s.strftime('%m/%d')}~{e.strftime('%m/%d')}"
    return out


@app.get("/api/ips")
def ips(_: str = Depends(require_user), __: None = Depends(require_ready)):
    """통합 IPS 브랜드×구분 스냅샷. 재고(전체/매장/물류)+입고 + 4주 판매(수량/GMV/NetTake, 전체/온/오프)
       + 셀스루·예상일수. 원천: orders_merged/editorial_summary/sku_stock_history. ips 캐시 필요."""
    try:
        df = store.query("SELECT * FROM ips")
    except Exception:
        return {"available": False, "rows": []}
    if df is None or df.empty:
        return {"available": False, "rows": []}
    num_cols = [c for c in df.columns if c not in _IPS_ID_COLS]
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        row = {k: (str(d.get(k) or "")) for k in _IPS_ID_COLS}
        for c in num_cols:
            v = d.get(c)
            # 비율/일수는 null 허용(계산 불가 표시), 나머지는 0으로.
            if c in _IPS_DERIVED:
                fv = float(v) if v is not None and not (isinstance(v, float) and math.isnan(v)) else None
                row[c] = fv
            else:
                row[c] = _num(v)
        rows.append(row)
    rows.sort(key=lambda x: -(x.get("gmv_tot_w0", 0) + x.get("gmv_tot_w1", 0)
                              + x.get("gmv_tot_w2", 0) + x.get("gmv_tot_w3", 0)))

    # 합계행 — 합산 가능한 컬럼만 합산, 파생지표는 합계 기준 재계산.
    tot = {k: "" for k in _IPS_ID_COLS}
    tot["brand_nm"] = "합계"
    for c in num_cols:
        if c not in _IPS_DERIVED:
            tot[c] = sum(x.get(c, 0) or 0 for x in rows)
    q4 = tot["qty_tot_w0"] + tot["qty_tot_w1"] + tot["qty_tot_w2"] + tot["qty_tot_w3"]
    off4 = tot["qty_off_w0"] + tot["qty_off_w1"] + tot["qty_off_w2"] + tot["qty_off_w3"]
    tc = tot["total_cur"]
    tot["sell_through"] = round(q4 / (q4 + tc) * 100, 1) if (q4 + tc) else None
    tot["days_all"] = round(tc / (q4 / 28.0), 1) if q4 else None
    tot["days_off"] = round(tot["store_cur"] / (off4 / 28.0), 1) if off4 else None
    tot["normal_price"] = None

    data_date = store._mtime_kst("ips") or ""
    return {"available": True, "rows": rows, "totals": tot,
            "weeks": _ips_week_labels(), "refreshed_at": data_date[:16]}


@app.get("/api/ips/goods")
def ips_goods(brand_code: str = Query(...), gubun: str = Query(...), limit: int = 2000,
              _: str = Depends(require_user), __: None = Depends(require_ready)):
    """IPS 상품 드릴다운 — 특정 브랜드×구분의 상품(goods_no) 단위 재고+4주판매+입고예정.
       ips_goods 캐시에서 필터. GMV 4주합 내림차순."""
    try:
        df = store.query(
            "SELECT * FROM ips_goods WHERE brand_code = ? AND gubun = ? ORDER BY gmv_tot DESC LIMIT ?",
            [brand_code, gubun, int(limit)])
    except Exception:
        return {"available": False, "rows": []}
    id_cols = ("brand_code", "gubun", "product_no", "goods_nm", "brand_nm")
    der = {"sell_through", "days_all"}
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        row = {k: str(d.get(k) or "") for k in id_cols}
        for c in df.columns:
            if c in id_cols:
                continue
            v = d.get(c)
            if c in der:
                row[c] = float(v) if v is not None and not (isinstance(v, float) and math.isnan(v)) else None
            else:
                row[c] = _num(v)
        rows.append(row)
    return {"available": True, "rows": rows}


# ----------------------------------------------------------------- 빌드된 React SPA 서빙 (단일 포트)
# 모든 /api 라우트 뒤에 등록 → /api/* 가 우선 매칭. web/dist 가 있으면 같은 origin으로 앱+API 제공.
DIST = os.path.join(APP_DIR, "web", "dist")
if os.path.isdir(DIST):
    @app.get("/{full_path:path}")
    def spa(full_path: str = ""):
        fp = os.path.join(DIST, full_path)
        if full_path and os.path.isfile(fp):
            return FileResponse(fp)               # 정적 자산(assets, manifest 등)
        return FileResponse(os.path.join(DIST, "index.html"))   # SPA fallback
