"""Databricks Job 안에서 대시보드 데이터 갱신을 돌린다.

2026-12-21 18시부터 Databricks 는 허용 IP 에서만 접속된다 → GitHub Actions 러너·Cloud Run 에서는 조회가 막힌다.
막힌 것은 '밖 → Databricks' 뿐이고 'Databricks → Google Cloud' 는 된다(데이터플랫폼 2026-12-22).
SCM-HUB 포털·오프라인 재고 대시보드(store-share)가 같은 방식으로 돌고 있다.

흐름: 버킷에서 이어 쓸 파일만 내려받음 → store 갱신 → 바뀐 파일만 버킷에 올림.
화면(Cloud Run)은 예전처럼 버킷(GCS FUSE)만 읽는다 — 화면 쪽 코드는 그대로다.
노트북(ops/databricks_notebook.py)이 구글 저장소 클라이언트를 만들어 main() 을 부른다.

kind:
  sales  판매·영수증·옵션 증분(최근 7일)              — 매시  (옛 refresh-sales.yml)
  daily  판매 증분(45일) + 스냅샷 전체 + 매장 이동 + IPS — 매일  (옛 refresh.yml + refresh-stock.yml + refresh-ips.yml)
  stock  재고 피벗 3종 + 매장 이동                     — 필요할 때 손으로
  ips    통합 IPS                                      — 필요할 때 손으로
  full   판매·영수증·옵션 전량 재적재(손상 복구용)      — 필요할 때 손으로
  snap:a,b  지정 스냅샷만 (예: snap:target_daily,footfall)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import types

DBX_PATH = "/sql/1.0/warehouses/c0ee970a9c3ed562"
META = "_meta.json"
SALES_FILES = ("sales", "receipts", "sales_option")   # 증분이라 지난 파일을 이어 써야 한다
HOURLY_WINDOW_DAYS = 7
IO_TIMEOUT = 900                                       # 큰 파일(goods_master 300MB 등) 올리고 내릴 때
SLACK_SECRET = ("scm-hub-portal", "slack_dashboard")   # 실패 알림 웹훅 주소(Databricks 비밀값). 없으면 알림 없이 지나간다


# ------------------------------------------------------------------ streamlit 없이 db.py 쓰기
def _stub_streamlit() -> None:
    """db.py 는 streamlit 의 캐시 장식자만 쓴다. Databricks 에 streamlit 을 깔면 딸린 패키지가 런타임과 부딪힐 수 있어
       같은 모양의 빈 껍데기를 넣는다(갱신은 매번 새로 조회해야 하므로 캐시가 없는 쪽이 맞다)."""
    def cache_data(fn=None, **_kw):
        def deco(f):
            f.clear = lambda *a, **k: None
            return f
        return deco(fn) if callable(fn) else deco

    def cache_resource(fn=None, **_kw):
        def deco(f):
            box: dict = {}

            def wrapper(*a, **k):
                key = (a, tuple(sorted(k.items())))
                if key not in box:
                    box[key] = f(*a, **k)
                return box[key]
            wrapper.clear = box.clear
            return wrapper
        return deco(fn) if callable(fn) else deco

    st = types.ModuleType("streamlit")
    st.cache_data = cache_data
    st.cache_resource = cache_resource
    st.secrets = {}
    sys.modules["streamlit"] = st


# ------------------------------------------------------------------ Databricks 접속
def _dbx_auth(spark, dbutils) -> str:
    """실행 계정의 접속 토큰으로 지금과 같은 SQL 웨어하우스를 쓴다(값은 찍지 않는다)."""
    token = dbutils.notebook.entry_point.getDbutils().notebook().getContext().apiToken().get()
    host = spark.conf.get("spark.databricks.workspaceUrl")
    os.environ["DATABRICKS_HOST"] = host
    os.environ["DATABRICKS_HTTP_PATH"] = os.environ.get("DBX_HTTP_PATH_OVERRIDE") or DBX_PATH
    os.environ["DATABRICKS_TOKEN"] = token
    import db
    db.run_df("SELECT 1 AS ok")
    # 큰 결과를 빨리 받는 길(CloudFetch)이 이 실행 환경에서 되는지 먼저 본다. 안 되면 느린 길로 계속한다.
    if os.environ.get("DBX_CLOUD_FETCH") is None:
        os.environ["DBX_CLOUD_FETCH"] = "1"
        db._reset_connection()
        try:
            n = len(db.run_df("SELECT id, repeat('x', 40) AS pad FROM range(400000)"))
            if n != 400000:
                raise RuntimeError(f"rows {n}")
        except Exception as e:  # noqa: BLE001
            print(f"CloudFetch 안 됨({type(e).__name__}) → 일반 수신으로 계속")
            os.environ["DBX_CLOUD_FETCH"] = "0"
            db._reset_connection()
    return "SQL 웨어하우스" + (" + CloudFetch" if os.environ.get("DBX_CLOUD_FETCH") == "1" else "")


# ------------------------------------------------------------------ 버킷 입출력
def _download(bucket, cache: str, names: list[str]) -> list[str]:
    """있는 것만 받는다. 없는 파일은 건너뛴다(그 표는 전체 재조회가 된다). 다른 오류는 그대로 멈춘다."""
    got = []
    for name in names:
        blob = bucket.get_blob(name)
        if blob is None:
            continue
        blob.download_to_filename(os.path.join(cache, name), timeout=IO_TIMEOUT)
        got.append(name)
    return got


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def _changed_files(cache: str, since: float) -> list[str]:
    out = []
    for name in sorted(os.listdir(cache)):
        p = os.path.join(cache, name)
        if not os.path.isfile(p) or name == META or ".tmp" in name:
            continue
        if os.path.getmtime(p) >= since:
            out.append(name)
    return out


def _publish(bucket, cache: str, since: float, meta_before: dict) -> list[str]:
    """바뀐 자료 파일을 먼저 올리고 _meta.json 은 맨 뒤에 올린다.
       _meta.json 은 통째로 덮지 않는다 — 이번 실행이 바꾼 값만 버킷의 지금 내용에 합친다
       (판매 Job 과 일일 Job 이 겹쳐 돌아도 서로의 갱신 시각을 지우지 않게)."""
    names = _changed_files(cache, since)
    for name in names:
        t0 = time.time()
        p = os.path.join(cache, name)
        bucket.blob(name).upload_from_filename(p, timeout=IO_TIMEOUT)
        print(f"  올림 {name}  {os.path.getsize(p) / 1e6:,.1f}MB  {time.time() - t0:.0f}초", flush=True)
    after = _read_json(os.path.join(cache, META))
    delta = {k: v for k, v in after.items() if meta_before.get(k) != v}
    if delta:
        cur = bucket.get_blob(META)
        remote = json.loads(cur.download_as_bytes(timeout=IO_TIMEOUT)) if cur is not None else {}
        remote.update(delta)
        bucket.blob(META).upload_from_string(
            json.dumps(remote, ensure_ascii=False), content_type="application/json", timeout=IO_TIMEOUT)
        names.append(META)
    return names


# ------------------------------------------------------------------ 갱신 단계
def _plan(store, kind: str):
    """(이어 쓸 지난 파일 이름들, [(단계 이름, 함수)])."""
    incr = list(store._INCR_SNAPSHOTS)
    if kind == "sales":
        return list(SALES_FILES), [("sales", lambda: store.refresh_sales(window_days=HOURLY_WINDOW_DAYS))]
    if kind == "daily":
        return [*SALES_FILES, *incr], [
            ("sales", store.refresh_sales),                                    # 45일 창 — 뒤늦은 환불·상태 변경 흡수
            ("snapshots", store.refresh_snapshots),                            # 재고·상품·고객·정산·목표 등
            ("store_moves", lambda: store.refresh_named(["store_moves"])),     # 매장 이동(SCM-HUB) — 무거워 따로
            ("ips", lambda: store.refresh_named(["ips", "ips_goods"])),        # 통합 IPS — 무거워 맨 뒤
        ]
    if kind == "stock":
        return [], [("stock", lambda: store.refresh_named(list(store.STOCK_REFRESH_NAMES)))]
    if kind == "ips":
        return [], [("ips", lambda: store.refresh_named(["ips", "ips_goods"]))]
    if kind == "full":
        return [], [("sales(full)", lambda: store.refresh_sales(full=True))]
    if kind.startswith("snap:"):
        names = [s.strip() for s in kind[5:].split(",") if s.strip()]
        known = [n for n in names if n in store._SNAPSHOTS or n in store._INCR_SNAPSHOTS]
        if not known or len(known) != len(names):
            raise ValueError(f"모르는 스냅샷 이름: {sorted(set(names) - set(known))}")
        return [n for n in known if n in incr], [("snap", lambda: store.refresh_named(known))]
    raise ValueError(f"모르는 kind: {kind!r} (sales | daily | stock | ips | full | snap:이름,이름)")


# ------------------------------------------------------------------ 실패 알림(Slack)
def _notify_failure(dbutils, kind: str, err: BaseException) -> None:
    """실패를 Slack 웹훅으로 알린다. 알림이 안 가도 갱신 결과에는 영향을 주지 않는다(전부 삼킨다).
       이 코드가 돌기 전의 실패(실행 환경·패키지 설치)는 못 잡는다 → Job 의 메일 알림도 같이 켜 둔다."""
    try:
        url = (dbutils.secrets.get(*SLACK_SECRET) or "").strip()
    except Exception:  # noqa: BLE001 — 비밀값을 아직 안 넣은 경우
        return
    if not url.startswith("https://"):
        return
    try:
        import urllib.request
        when = time.strftime("%m-%d %H:%M", time.gmtime(time.time() + 9 * 3600))
        text = (f":rotating_light: 대시보드 데이터 갱신 실패 (master-dashboard · kind={kind} · {when} KST)\n"
                f"{type(err).__name__}: {str(err)[:900]}\n"
                "끝난 단계의 자료는 올라가 있습니다. Databricks 작업 실행 기록에서 출력을 확인하세요.")
        req = urllib.request.Request(url, data=json.dumps({"text": text}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read()
        print("실패 알림 보냄(Slack)", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"실패 알림 못 보냄: {type(e).__name__}", flush=True)   # 주소가 섞이지 않게 종류만 찍는다


def main(spark, dbutils, bucket, kind: str = "sales") -> dict:
    kind = (kind or "sales").strip()
    try:
        return _run(spark, dbutils, bucket, kind)
    except Exception as e:  # noqa: BLE001
        _notify_failure(dbutils, kind, e)
        raise


def _run(spark, dbutils, bucket, kind: str) -> dict:
    t_all = time.time()
    cache = tempfile.mkdtemp(prefix="mok-dashboard-cache-")
    os.environ["WAREHOUSE_CACHE"] = cache          # store 는 불러올 때 이 값을 굳힌다 → import 전에 정한다
    _stub_streamlit()
    for m in ("db", "store"):
        sys.modules.pop(m, None)
    print("조회 방식:", _dbx_auth(spark, dbutils), flush=True)
    import store

    prior, steps = _plan(store, kind)
    got = _download(bucket, cache, [META, *[f"{n}.parquet" for n in prior]])
    if META not in got and kind == "sales":
        # 버킷 이름이 틀려도 '파일 없음'으로 보인다 → 조용히 전량 재조회로 빠지지 않게 여기서 멈춘다
        raise RuntimeError("버킷에 _meta.json 이 없습니다 — 버킷 이름을 확인하세요. 정말 처음이면 kind=daily 로 먼저 돌립니다.")
    print(f"[{kind}] 내려받음 {len(got)}개: {', '.join(got) or '-'}", flush=True)
    meta_before = _read_json(os.path.join(cache, META))

    since = time.time() - 1
    done, errors = {}, {}
    for name, fn in steps:
        t0 = time.time()
        try:
            done[name] = fn()
            print(f"  [{name}] 완료 {time.time() - t0:.0f}초", flush=True)
        except Exception as e:  # noqa: BLE001 — 한 단계가 실패해도 끝난 단계의 결과는 올린다
            errors[name] = f"{type(e).__name__}: {str(e)[:300]}"
            print(f"  [{name}] 실패 {time.time() - t0:.0f}초 — {errors[name]}", flush=True)

    uploaded = _publish(bucket, cache, since, meta_before)
    summary = {"kind": kind, "elapsed_sec": round(time.time() - t_all), "uploaded": uploaded,
               "sales_max_date": _read_json(os.path.join(cache, META)).get("sales_max_date"), "errors": errors}
    print(f"[{kind}] 올린 파일 {len(uploaded)}개 · {summary['elapsed_sec']}초", flush=True)
    if errors:
        # Job 이 '실패'로 끝나야 알림이 간다. 끝난 단계의 파일은 이미 올라가 있다.
        raise RuntimeError(f"일부 단계 실패: {errors}")
    return summary
