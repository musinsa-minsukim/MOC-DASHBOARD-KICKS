"""요약(전일 일별 리포트) 계산 — Streamlit 요약 탭의 React 이식.

- 필터: 최상위 카테(basis) + 사업구분(seg=매입/위탁) → 리포트 전체가 그 기준으로 재계산.
  (사이드바 분석 필터와는 무관 — 요약 자체의 기준 선택자.)
- 기준일 d0 = (필터된) 최신 데이터일. 최근 4일(d0~d3)로 추이/주목상품 계산.
- 매출 집계: store.query(DuckDB, parquet, ASCII 컬럼). ⚠️ name은 DuckDB 예약어 → AS "name".
- 재고 조인: pandas. 한글 컬럼은 이름 패턴으로 탐색(합계/1000/1700/MFS) — 위치 폴백 포함.
- 캐시: (sales/inventory mtime, basis, seg) 키 → 데이터 갱신 또는 기준 변경 때만 재계산.

원본(app.py 요약 탭) 로직 충실 복제:
  · 액션포인트: 매장 전일 vs 직전일 판매수량(직전일≥3) 급등/급락 + 긴급보충 1순위.
  · 주목상품: 🔥판매TOP(d0 상위5) ∪ 📈급등(ratio상위5,직전일≥2) ∪ 📉급락(하위5) + 4일 수량 + 점재고/허브1000/1700/MFS.
  · 재고보충: (매장×상품) 전일판매>0 & 허브합계>0 & 점재고<전일판매×2, 점재고 오름차순 → 긴급=점재고≤0.
  · 브랜드/상품 각 TOP100.
"""
from __future__ import annotations

import os
import math

import store

_cache: dict = {}   # (mtime, basis, seg) -> payload


def _mtime(name: str) -> float:
    p = store._path(name)
    return os.path.getmtime(p) if os.path.exists(p) else 0.0


def _f(v) -> float:
    """None/NaN/Inf → 0.0 (NaN은 invalid JSON)."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if math.isnan(x) or math.isinf(x) else x


def _pct(cur: float, prev: float):
    if not prev:
        return None
    return (cur / prev - 1) * 100


def _filter_sql(basis: str | None, seg: str | None, grp: str | None = None):
    """basis(cat_top)·seg(business_type)·grp(매장그룹: 킥스/킥스외) → 추가 WHERE 조각 + 파라미터.
       grp: '킥스'=shop_type='KICKS' / '킥스외'=그 외(무신사 런 등 포함) / 전체=미적용. (무탠=무신사 스탠다드는 dim_store 밖이라 미지원)"""
    cl, params = [], []
    if basis and basis != "전체":
        cl.append("cat_top = ?"); params.append(basis)
    if seg and seg != "전체":
        cl.append("business_type = ?"); params.append(seg)
    if grp == "킥스":
        cl.append("store_name LIKE '%킥스%'")       # 무신사 킥스 성수·홍대·스타필드 고양(매장명 기준, shop_type 미등록 매장 포함)
    elif grp in ("킥스외", "킥스 외"):
        cl.append("store_name NOT LIKE '%킥스%'")
    return (" AND " + " AND ".join(cl)) if cl else "", params


def _grp_where(grp: str | None):
    """매장그룹(grp) → store_name 기준 WHERE 조각(footfall/receipts/settlement_daily 등 store_name 보유 뷰용).
       (이 뷰들엔 cat_top/business_type가 없어 매장그룹만 반영)."""
    if grp == "킥스":
        return " AND store_name LIKE '%킥스%'", []
    if grp in ("킥스외", "킥스 외"):
        return " AND store_name NOT LIKE '%킥스%'", []
    return "", []


def _cat_goods_filter(basis: str | None, col: str = "goods_no"):
    """basis(=cat_top 카테고리)가 특정 카테일 때, inventory 쿼리를 그 카테 상품으로 한정하는 WHERE 조각 + 파라미터.
       inventory 스냅샷엔 카테고리 컬럼이 없어, 그 카테의 goods_no 집합(sales의 cat_top)으로 서브쿼리 필터한다.
       (basis='전체'면 미적용 → 통합 리포트는 전 카테 재고 그대로)."""
    if basis and basis != "전체":
        return (f" AND CAST({col} AS BIGINT) IN "
                f"(SELECT DISTINCT CAST(goods_no AS BIGINT) FROM sales WHERE cat_top = ?)", [basis])
    return "", []


def _daily_store_kpis(d0: str, gw: str, gwp: list) -> dict:
    """전일(d0) 입객·구매전환율·객단가·NetTake·CP (매장그룹만 반영). 캐시 없으면 해당 지표 None."""
    out = {"visitors": None, "conversion": None, "aov": None, "receipts": None, "net_take": None, "cp": None}
    try:
        v = store.query(f"SELECT CAST(sum(visitors) AS DOUBLE) v FROM footfall WHERE CAST(sales_date AS DATE)=?{gw}", [d0] + gwp).iloc[0]
        out["visitors"] = _f(v.v)
    except Exception:
        pass
    try:
        r = store.query(f"SELECT CAST(COUNT(DISTINCT order_id) AS DOUBLE) rc, CAST(sum(gmv) AS DOUBLE) g FROM receipts WHERE CAST(sales_date AS DATE)=?{gw}", [d0] + gwp).iloc[0]
        rc = _f(r.rc); out["receipts"] = rc; out["aov"] = (_f(r.g) / rc) if rc else 0
        if out["visitors"]:
            out["conversion"] = rc / out["visitors"] * 100
    except Exception:
        pass
    try:
        s = store.query(f"SELECT CAST(sum(net_take) AS DOUBLE) nt, CAST(sum(cp) AS DOUBLE) cp FROM settlement_daily WHERE CAST(sales_date AS DATE)=?{gw}", [d0] + gwp).iloc[0]
        out["net_take"] = _f(s.nt); out["cp"] = _f(s.cp)
    except Exception:
        pass
    return out


def _inv_cols(cols: list[str]) -> dict:
    """재고 컬럼 탐색: 점재고합계 / 허브합계 / 허브1000 / 허브1700 / MFS."""
    cols = [str(c) for c in cols]
    totals = [c for c in cols if c.endswith("합계")]
    d = {
        "store_stock": next((c for c in totals if "점재고" in c), cols[17] if len(cols) > 17 else None),
        "hub_total": next((c for c in totals if "허브" in c), cols[18] if len(cols) > 18 else None),
        "hub1000": next((c for c in cols if "1000" in c), None),
        "hub1700": next((c for c in cols if "1700" in c), None),
        "mfs": next((c for c in cols if c == "MFS"), None),
    }
    return d


def _store_stock_col(cols: list[str]) -> str:
    """inventory_store_long의 점재고 컬럼(= goods_no, store_name 외 나머지)."""
    rest = [str(c) for c in cols if str(c) not in ("goods_no", "store_name")]
    return rest[0] if rest else cols[2]


def compute(basis: str | None, seg: str | None, grp: str | None = None) -> dict:
    fsql, fp = _filter_sql(basis, seg, grp)

    today = store.today_kst()  # 오늘(KST) 제외 → d0는 항상 어제(완성된 날). '전일 리포트' 의도 고정.
    dates = store.query(
        f"SELECT DISTINCT CAST(sales_date AS DATE) d FROM sales WHERE 1=1{fsql} "
        f"AND CAST(sales_date AS DATE) < ? ORDER BY d DESC LIMIT 21", [*fp, today])["d"].tolist()
    if not dates:
        return {"empty": True, "basis": basis or "전체", "seg": seg or "전체", "grp": grp or "전체"}

    ds = [str(x)[:10] for x in dates]
    d0 = ds[0]
    d4 = ds[:4]                       # [d0, d1, d2, d3]
    dnames = ["전일", "-2일", "-3일", "-4일"][:len(d4)]
    d1 = d4[1] if len(d4) > 1 else None

    # ---- d0 종합 ----
    tot = store.query(
        f"""SELECT CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty,
                   CAST(sum(foreign_gmv) AS DOUBLE) fgn, count(DISTINCT goods_no) goods,
                   count(DISTINCT store_name) stores,
                   CAST(sum(normal_amt) AS DOUBLE) normal_amt, CAST(sum(pay) AS DOUBLE) pay
            FROM sales WHERE CAST(sales_date AS DATE)=?{fsql}""", [d0] + fp).iloc[0]
    gmv0, qty0 = _f(tot.gmv), _f(tot.qty)
    norm0, pay0 = _f(tot.normal_amt), _f(tot.pay)
    gmv1 = 0.0
    if d1:
        gmv1 = _f(store.query(
            f"SELECT CAST(sum(gmv) AS DOUBLE) gmv FROM sales WHERE CAST(sales_date AS DATE)=?{fsql}",
            [d1] + fp).iloc[0].gmv)
    wow = _pct(gmv0, gmv1)

    # ---- 4일 / 35일 추이 ----
    import datetime as _dtm
    _d0d = _dtm.date.fromisoformat(d0)
    lo35 = (_d0d - _dtm.timedelta(days=34)).isoformat()
    tr = store.query(
        f"""SELECT CAST(sales_date AS DATE) d, CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty
            FROM sales WHERE CAST(sales_date AS DATE) >= ?{fsql} GROUP BY 1 ORDER BY 1""", [lo35] + fp)
    tr["d"] = tr["d"].astype(str).str[:10]
    trend = [{"date": r.d, "gmv": _f(r.gmv), "qty": _f(r.qty)} for r in tr.itertuples()]
    tmap = {r["date"]: r for r in trend}
    trend4 = [{"label": dnames[i], "date": d4[i],
               "gmv": _f(tmap.get(d4[i], {}).get("gmv", 0)),
               "qty": _f(tmap.get(d4[i], {}).get("qty", 0))} for i in range(len(d4))]

    # ---- 주간 WoW (금주 7일 d0-6~d0 vs 전주 d0-13~d0-7) + 요일별 금주 vs 전주 ----
    wk_cf = (_d0d - _dtm.timedelta(days=6)).isoformat()
    wk_pf = (_d0d - _dtm.timedelta(days=13)).isoformat()
    wk_pt = (_d0d - _dtm.timedelta(days=7)).isoformat()
    ww = store.query(
        f"""SELECT CASE WHEN CAST(sales_date AS DATE) >= ? THEN 'cur' ELSE 'prev' END wk,
                   isodow(sales_date) dow, CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty
            FROM sales WHERE CAST(sales_date AS DATE) >= ? AND CAST(sales_date AS DATE) <= ?{fsql}
            GROUP BY 1, 2""", [wk_cf, wk_pf, d0] + fp)
    _wk = {("cur" if r.wk == "cur" else "prev", int(r.dow)): (_f(r.gmv), _f(r.qty)) for r in ww.itertuples()}
    _DOWL = {1: "월", 2: "화", 3: "수", 4: "목", 5: "금", 6: "토", 7: "일"}
    dow = [{"dow": i, "label": _DOWL[i],
            "cur_gmv": _wk.get(("cur", i), (0, 0))[0], "prev_gmv": _wk.get(("prev", i), (0, 0))[0]} for i in range(1, 8)]
    wcg = sum(x["cur_gmv"] for x in dow); wpg = sum(x["prev_gmv"] for x in dow)
    wcq = sum(_wk.get(("cur", i), (0, 0))[1] for i in range(1, 8)); wpq = sum(_wk.get(("prev", i), (0, 0))[1] for i in range(1, 8))
    week = {"cur_from": wk_cf, "cur_to": d0, "prev_from": wk_pf, "prev_to": wk_pt,
            "cur_gmv": wcg, "prev_gmv": wpg, "gmv_delta": _pct(wcg, wpg),
            "cur_qty": wcq, "prev_qty": wpq, "qty_delta": _pct(wcq, wpq)}

    # ---- 입객·전환율·객단가·NetTake (매장그룹만 반영; footfall/receipts/settlement엔 카테/사업구분 컬럼 없음) ----
    gw, gwp = _grp_where(grp)
    kpi_extra = _daily_store_kpis(d0, gw, gwp)

    # ---- 할인율 구간별 GMV (1차 할인율=정상가→GMV, 상품단 산출 후 구간 집계) ----
    _DBAND = {0: "정가", 1: "~10%", 2: "10~20%", 3: "20~30%", 4: "30~40%", 5: "40~50%", 6: "50%+", 7: "정상가 미상"}
    dbd = store.query(
        f"""SELECT band, CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty, count(*) goods FROM (
                SELECT goods_no, sum(gmv) gmv, sum(qty) qty,
                  CASE WHEN sum(normal_amt) <= 0 THEN 7
                    WHEN (sum(normal_amt)-sum(gmv))/sum(normal_amt) < 0.001 THEN 0
                    WHEN (sum(normal_amt)-sum(gmv))/sum(normal_amt) < 0.1  THEN 1
                    WHEN (sum(normal_amt)-sum(gmv))/sum(normal_amt) < 0.2  THEN 2
                    WHEN (sum(normal_amt)-sum(gmv))/sum(normal_amt) < 0.3  THEN 3
                    WHEN (sum(normal_amt)-sum(gmv))/sum(normal_amt) < 0.4  THEN 4
                    WHEN (sum(normal_amt)-sum(gmv))/sum(normal_amt) < 0.5  THEN 5
                    ELSE 6 END band
                FROM sales WHERE CAST(sales_date AS DATE)=?{fsql} GROUP BY goods_no
            ) t GROUP BY band ORDER BY band""", [d0] + fp)
    disc_bands = [{"band": _DBAND.get(int(r.band), "?"), "gmv": _f(r.gmv), "qty": _f(r.qty), "goods": int(r.goods),
                   "share": (_f(r.gmv) / gmv0 * 100 if gmv0 else 0)} for r in dbd.itertuples()]

    # ---- 점별 재고 요약 (현재 보유 · 매장별 점재고 총합·SKU수; 매장그룹만 반영) ----
    store_stock = []
    try:
        iscols = [str(c) for c in store.query("SELECT * FROM inventory_store_long LIMIT 0").columns]
        sc = _store_stock_col(iscols)
        catf, catp = _cat_goods_filter(basis)   # basis가 특정 카테(예: Shoes)면 해당 카테 상품만
        ss = store.query(
            f"""SELECT store_name, CAST(sum("{sc}") AS DOUBLE) stock,
                       count(DISTINCT CASE WHEN "{sc}" > 0 THEN goods_no END) skus
                FROM inventory_store_long WHERE 1=1{gw}{catf} GROUP BY store_name ORDER BY stock DESC""", gwp + catp)
        store_stock = [{"name": r.store_name, "stock": _f(r.stock), "skus": int(r.skus)} for r in ss.itertuples()]
    except Exception:
        pass

    # ---- 브랜드별 보유재고 (현재 점재고 · goods_master 조인 · 매장그룹별 매장컬럼 합) ----
    brand_stock = []
    try:
        igc = [str(c) for c in store.get_inventory_goods().columns]
        try:
            lo = igc.index("goods_no") + 1
        except ValueError:
            lo = 1
        hi = igc.index("점재고합계") if "점재고합계" in igc else len(igc)
        store_cols_ig = [c for c in igc[lo:hi]]                     # 매장별 재고 컬럼
        if grp == "킥스":
            ec = [c for c in store_cols_ig if "킥스" in c]
            expr = " + ".join(f'"{c}"' for c in ec) if ec else "0"
        elif grp in ("킥스외", "킥스 외"):
            ec = [c for c in store_cols_ig if "킥스" not in c]
            expr = " + ".join(f'"{c}"' for c in ec) if ec else "0"
        else:
            expr = '"점재고합계"' if "점재고합계" in igc else (" + ".join(f'"{c}"' for c in store_cols_ig) or "0")
        catf, catp = _cat_goods_filter(basis, "iv.goods_no")   # basis가 특정 카테(예: Shoes)면 해당 카테 상품만
        bsq = store.query(
            f"""SELECT g.brand_nm brand, CAST(sum({expr}) AS DOUBLE) stock,
                       count(DISTINCT CASE WHEN ({expr}) > 0 THEN iv.goods_no END) skus
                FROM inventory_goods iv JOIN goods_master g ON CAST(g.goods_no AS BIGINT)=CAST(iv.goods_no AS BIGINT)
                WHERE g.brand_nm IS NOT NULL{catf} GROUP BY g.brand_nm HAVING sum({expr}) > 0
                ORDER BY stock DESC LIMIT 30""", catp)
        brand_stock = [{"name": r.brand, "stock": _f(r.stock), "skus": int(r.skus)} for r in bsq.itertuples()]
    except Exception:
        pass

    # ---- 급상승/급락 딥다이브 (전일 vs 전전일 상품 GMV 증감) ----
    risers, fallers = [], []
    if d1:
        mv = store.query(
            f"""SELECT goods_no, any_value(nm) nm, any_value(brand) brand,
                       CAST(sum(CASE WHEN dd=? THEN gmv ELSE 0 END) AS DOUBLE) g0,
                       CAST(sum(CASE WHEN dd=? THEN gmv ELSE 0 END) AS DOUBLE) g1,
                       CAST(sum(CASE WHEN dd=? THEN qty ELSE 0 END) AS DOUBLE) q0
                FROM (SELECT CAST(sales_date AS DATE) dd, goods_no, goods_nm nm, brand_nm brand, gmv, qty
                      FROM sales WHERE CAST(sales_date AS DATE) IN (?, ?){fsql}) t
                GROUP BY goods_no""", [d0, d1, d0, d0, d1] + fp)
        rows = [{"goods_no": int(r.goods_no), "name": r.nm, "brand": r.brand,
                 "gmv": _f(r.g0), "gmv_prev": _f(r.g1), "qty": _f(r.q0),
                 "delta": _f(r.g0) - _f(r.g1), "pct": _pct(_f(r.g0), _f(r.g1))} for r in mv.itertuples()]
        risers = sorted([x for x in rows if x["delta"] > 0], key=lambda x: -x["delta"])[:15]
        fallers = sorted([x for x in rows if x["delta"] < 0], key=lambda x: x["delta"])[:15]
        _enrich_stock_health(risers + fallers, d0, _d0d, fsql, fp)

    # ---- 매장별(d0) ----
    st = store.query(
        f"""SELECT store_name AS "name", any_value(shop_type) shop_type,
                   CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty
            FROM sales WHERE CAST(sales_date AS DATE)=?{fsql} GROUP BY store_name
            ORDER BY gmv DESC""", [d0] + fp)
    stores = [{"name": r.name, "shop_type": r.shop_type, "gmv": _f(r.gmv), "qty": _f(r.qty),
               "share": (_f(r.gmv) / gmv0 * 100 if gmv0 else 0)} for r in st.itertuples()]

    # ---- 브랜드 TOP100(d0) ----
    br = store.query(
        f"""SELECT brand_nm AS "name", CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty
            FROM sales WHERE CAST(sales_date AS DATE)=?{fsql} GROUP BY 1 ORDER BY gmv DESC LIMIT 100""",
        [d0] + fp)
    brands = [{"name": r.name, "gmv": _f(r.gmv), "qty": _f(r.qty),
               "share": (_f(r.gmv) / gmv0 * 100 if gmv0 else 0)} for r in br.itertuples()]

    # ---- 상품 TOP100(d0) ----
    gd = store.query(
        f"""SELECT goods_no, any_value(goods_nm) nm, any_value(brand_nm) brand,
                   CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty
            FROM sales WHERE CAST(sales_date AS DATE)=?{fsql} GROUP BY goods_no
            ORDER BY gmv DESC LIMIT 100""", [d0] + fp)
    goods = [{"goods_no": int(r.goods_no), "name": r.nm, "brand": r.brand,
              "gmv": _f(r.gmv), "qty": _f(r.qty),
              "share": (_f(r.gmv) / gmv0 * 100 if gmv0 else 0)} for r in gd.itertuples()]

    notable, restock, actions = _heavy_sections(d4, dnames, d0, d1, fsql, fp, gmv0)
    cat_brand = _cat_brand_rank(d0, d1, fsql, fp)
    cat_goods = _cat_goods_rank(d0, d1, fsql, fp)
    # SHOES 전용 탭(basis='Shoes')에서만 쓰는 신발 특화 블록 — 전체/타 카테 리포트엔 미포함(additive).
    shoes = _shoes_extra(d0, d1, fsql, fp, gmv0) if (basis == "Shoes") else None

    # 대표이미지 썸네일 — 상품 리스트(급상승/급락/주목/goods/카테별상품/러닝화모델) 일괄 enrich(한 쿼리)
    try:
        import prodmeta as _pm
        _cg = [g for c in (cat_goods or []) if isinstance(c, dict) for g in (c.get("goods") or [])]
        _sg = (shoes or {}).get("run_goods") or []
        _allg = [x for lst in (risers, fallers, goods, notable) if lst for x in lst] + _cg + _sg
        _allg = [x for x in _allg if isinstance(x, dict) and "goods_no" in x]
        _gids = {x["goods_no"] for x in _allg}
        if _gids:
            _ic = _pm.goods_catalog(_gids)
            for x in _allg:
                x["img_url"] = _ic.get(x["goods_no"], {}).get("img_url", "")
    except Exception:
        pass

    return {
        "empty": False,
        "basis": basis or "전체", "seg": seg or "전체", "grp": grp or "전체",
        "latest": d0, "prev": d1,
        "issue": (wow is not None and wow < -5),
        "totals": {
            "gmv": gmv0, "qty": qty0, "foreign_gmv": _f(tot.fgn),
            "goods": int(_f(tot.goods)), "stores": int(_f(tot.stores)),
            "gmv_prev": gmv1, "gmv_delta": wow,
            "foreign_ratio": (_f(tot.fgn) / gmv0 * 100 if gmv0 else 0),
            "normal_amt": norm0, "pay": pay0,
            "dc1": (round((norm0 - gmv0) / norm0 * 100, 1) if norm0 else None),     # 1차 할인율(정상가→GMV)
            "dc2": (round((gmv0 - pay0) / gmv0 * 100, 1) if (gmv0 and pay0) else None),  # 2차(GMV→실결제)
            "dc_ttl": (round((norm0 - pay0) / norm0 * 100, 1) if (norm0 and pay0) else None),  # TTL(정상가→실결제)
            "visitors": kpi_extra["visitors"], "conversion": kpi_extra["conversion"],
            "aov": kpi_extra["aov"], "receipts": kpi_extra["receipts"],
            "net_take": kpi_extra["net_take"], "cp": kpi_extra["cp"],
        },
        "week": week, "dow": dow, "disc_bands": disc_bands, "store_stock": store_stock,
        "risers": risers, "fallers": fallers, "brand_stock": brand_stock,
        "lead_store": stores[0] if stores else None,
        "lead_brand": brands[0] if brands else None,
        "trend": trend, "trend4": trend4, "dnames": dnames,
        "stores": stores, "brands": brands, "goods": goods,
        "notable": notable, "restock": restock, "actions": actions,
        "cat_brand": cat_brand, "cat_goods": cat_goods,
        "shoes": shoes,
    }


def _restock_df(d0, fsql, fp):
    """재고보충 후보 (매장×상품) — 필터·정렬까지 끝낸 전체 DataFrame. JSON(상위 N)·CSV(전체) 공용."""
    import pandas as pd
    sd = store.query(
        f"""SELECT store_name, goods_no, any_value(goods_nm) goods_nm,
                   any_value(brand_nm) brand_nm, CAST(sum(qty) AS DOUBLE) sold
            FROM sales WHERE CAST(sales_date AS DATE)=?{fsql}
            GROUP BY store_name, goods_no HAVING sum(qty) > 0""", [d0] + fp)
    cols = ["store_name", "goods_no", "goods_nm", "brand_nm", "sold", "store_stock", "hub_total"]
    if sd.empty:
        return pd.DataFrame(columns=cols)
    inv = store.get_inventory_goods()
    ic = _inv_cols(list(inv.columns))
    hub = inv[["goods_no", ic["hub_total"]]].rename(columns={ic["hub_total"]: "hub_total"})
    isl = store.get_inventory_store_long()
    sc = _store_stock_col(list(isl.columns))
    isl = isl[["store_name", "goods_no", sc]].rename(columns={sc: "store_stock"})
    m = sd.merge(isl, on=["store_name", "goods_no"], how="left").merge(hub, on="goods_no", how="left")
    m["store_stock"] = m["store_stock"].fillna(0)
    m["hub_total"] = m["hub_total"].fillna(0)
    m = m[(m["sold"] > 0) & (m["hub_total"] > 0) & (m["store_stock"] < m["sold"] * 2)]
    return m.sort_values(["store_stock", "sold"], ascending=[True, False])


def restock_full(basis: str | None = None, seg: str | None = None, grp: str | None = None):
    """재고보충 전체 행(캡 없음) — CSV 다운로드용. (d0, rows[])."""
    fsql, fp = _filter_sql(basis or "전체", seg or "전체", grp or "전체")
    dd = store.query(f"SELECT max(CAST(sales_date AS DATE)) d FROM sales WHERE 1=1{fsql} "
                     f"AND CAST(sales_date AS DATE) < ?", [*fp, store.today_kst()]).iloc[0].d
    if dd is None:
        return None, []
    d0 = str(dd)[:10]
    m = _restock_df(d0, fsql, fp)
    rows = [{"store": r.store_name, "brand": r.brand_nm, "goods_no": int(r.goods_no),
             "name": r.goods_nm, "sold": _f(r.sold), "store_stock": _f(r.store_stock),
             "hub_total": _f(r.hub_total)} for r in m.itertuples()]
    return d0, rows


def _cat_brand_rank(d0, d1, fsql, fp, top_cats=10, top_brands=5):
    """중카테고리별 브랜드 랭킹 (전일 GMV 상위, 중카테 내 비중, 전일 대비 신장율). #6"""
    d1q = d1 or d0
    df = store.query(
        f"""SELECT cat_medium, brand_nm,
                   CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g0,
                   CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g1
            FROM sales WHERE CAST(sales_date AS DATE) IN (?, ?){fsql}
            GROUP BY cat_medium, brand_nm""", [d0, d1q, d0, d1q] + fp)
    if df.empty:
        return []
    df = df[df["g0"] > 0]
    if df.empty:
        return []
    out = []
    cat_tot = df.groupby("cat_medium")["g0"].sum().sort_values(ascending=False)
    for cat in cat_tot.head(top_cats).index:
        total = _f(cat_tot[cat])
        sub = df[df["cat_medium"] == cat].sort_values("g0", ascending=False).head(top_brands)
        brands = []
        for r in sub.itertuples(index=False):
            g0, g1 = _f(r.g0), _f(r.g1)
            brands.append({"name": r.brand_nm, "gmv": g0,
                           "share": (g0 / total * 100 if total else 0),
                           "delta": _pct(g0, g1)})
        out.append({"cat": cat, "total": total, "brands": brands})
    return out


def _cat_goods_rank(d0, d1, fsql, fp, top_cats=10, top_goods=10):
    """중카테고리별 상품 랭킹 (전일 GMV 상위 TOP10, 중카테 내 비중, 전일 대비 신장율). #1"""
    d1q = d1 or d0
    df = store.query(
        f"""SELECT cat_medium, goods_no, any_value(goods_nm) nm, any_value(brand_nm) brand,
                   CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g0,
                   CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g1
            FROM sales WHERE CAST(sales_date AS DATE) IN (?, ?){fsql}
            GROUP BY cat_medium, goods_no""", [d0, d1q, d0, d1q] + fp)
    if df.empty:
        return []
    df = df[df["g0"] > 0]
    if df.empty:
        return []
    out = []
    cat_tot = df.groupby("cat_medium")["g0"].sum().sort_values(ascending=False)
    for cat in cat_tot.head(top_cats).index:
        total = _f(cat_tot[cat])
        sub = df[df["cat_medium"] == cat].sort_values("g0", ascending=False).head(top_goods)
        goods = []
        for r in sub.itertuples(index=False):
            g0, g1 = _f(r.g0), _f(r.g1)
            goods.append({"goods_no": int(r.goods_no), "name": r.nm, "brand": r.brand, "gmv": g0,
                          "share": (g0 / total * 100 if total else 0),
                          "delta": _pct(g0, g1)})
        out.append({"cat": cat, "total": total, "goods": goods})
    return out


def _enrich_stock_health(items, d0, d0d, fsql, fp):
    """상품 리스트(급상승/급락)에 재고 건강도 지표 부여 — 상위 ≤N개만, 로컬 parquet 범위.
       store_stock(점재고합계) · mfs(MFS) · hub_total(허브합계) · week_qty(최근7일 판매) ·
       weeks(재고주수 = 점재고합계 / 주간판매량, 주간판매 0이면 None).
       ⚠️ 재고공백일(품절일수)은 일별 재고 이력(dsh_sku_stock_history_by_storage, Databricks)이 필요 →
          현재 로컬 parquet 전용 리포트엔 미포함."""
    import datetime as _dtm
    if not items:
        return
    gids = sorted({int(x["goods_no"]) for x in items if isinstance(x, dict) and "goods_no" in x})
    if not gids:
        return
    # 최근 7일 판매량(주간 속도) — 재고주수 산출
    lo7 = (d0d - _dtm.timedelta(days=6)).isoformat()
    ph = ",".join(["?"] * len(gids))
    w7 = store.query(
        f"""SELECT goods_no, CAST(sum(qty) AS DOUBLE) w
            FROM sales WHERE CAST(sales_date AS DATE) BETWEEN ? AND ?{fsql}
               AND goods_no IN ({ph})
            GROUP BY goods_no""", [lo7, d0] + fp + gids)
    wk = {int(r.goods_no): _f(r.w) for r in w7.itertuples()}
    # 재고 공백일(최근 7일 매장재고=0 일수) — stock_gap 스냅샷(없으면 생략, 다음 --snapshots에서 생성)
    gap = {}
    try:
        gp = store.query(f"SELECT goods_no, gap_days FROM stock_gap WHERE goods_no IN ({ph})", gids)
        gap = {int(r.goods_no): int(r.gap_days) for r in gp.itertuples()}
    except Exception:
        gap = {}
    # 현재 재고(점재고합계·MFS·허브합계) — inventory_goods 현재 스냅샷
    ss_map, mfs_map, hub_map = {}, {}, {}
    try:
        inv = store.get_inventory_goods()
        ic = _inv_cols(list(inv.columns))
        cols = {"goods_no": "goods_no"}
        if ic.get("store_stock"): cols[ic["store_stock"]] = "ss"
        if ic.get("mfs"): cols[ic["mfs"]] = "mfs"
        if ic.get("hub_total"): cols[ic["hub_total"]] = "hub"
        sub = inv[list(cols.keys())].rename(columns=cols)
        for r in sub.itertuples(index=False):
            try:
                gn = int(r.goods_no)
            except (TypeError, ValueError):
                continue
            ss_map[gn] = _f(getattr(r, "ss", 0.0))
            mfs_map[gn] = _f(getattr(r, "mfs", 0.0))
            hub_map[gn] = _f(getattr(r, "hub", 0.0))
    except Exception:
        pass
    for x in items:
        gn = int(x["goods_no"])
        ss = ss_map.get(gn, 0.0); wkq = wk.get(gn, 0.0)
        x["store_stock"] = ss
        x["mfs"] = mfs_map.get(gn, 0.0)
        x["hub_total"] = hub_map.get(gn, 0.0)
        x["week_qty"] = wkq
        x["weeks"] = (round(ss / wkq, 1) if wkq > 0 else None)   # 재고주수 = 점재고합계 / 주간판매량
        x["gap_days"] = gap.get(gn)   # 재고 공백일(최근 7일 매장재고=0 일수) — 스냅샷 없으면 None → 화면 '—'


def _shoes_extra(d0, d1, fsql, fp, gmv0):
    """basis='Shoes'일 때만 추가되는 신발 특화 블록.
       ① 신발 중카테(cat_medium)별 GMV·전일대비, ② 러닝화(is_running=1) vs 일반 split,
       ③ 러닝화 브랜드 TOP, ④ 러닝화 모델(goods) TOP. (fsql엔 이미 cat_top='Shoes'가 포함됨)"""
    d1q = d1 or d0
    # is_running은 fetch_sales가 부여하지만 구버전 캐시엔 없을 수 있다 — 없으면 러닝화 분해는 생략(중카테는 항상).
    #   (운영 캐시는 _incremental 스키마변경 가드가 다음 갱신 때 자동 full 재빌드로 채운다.)
    try:
        has_run = "is_running" in set(store.query("SELECT * FROM sales LIMIT 0").columns)
    except Exception:
        has_run = False

    # ① 신발 중카테별 GMV (전일 g0 / 직전일 g1 / 전일 수량 q0)
    cm = store.query(
        f"""SELECT cat_medium,
                   CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g0,
                   CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g1,
                   CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN qty ELSE 0 END) AS DOUBLE) q0
            FROM sales WHERE CAST(sales_date AS DATE) IN (?, ?){fsql}
            GROUP BY cat_medium""", [d0, d1q, d0, d0, d1q] + fp)
    cat_medium = []
    if not cm.empty:
        cm = cm[cm["g0"] > 0].sort_values("g0", ascending=False)
        for r in cm.itertuples(index=False):
            g0 = _f(r.g0)
            cat_medium.append({"name": (r.cat_medium or "(미분류)"), "gmv": g0, "qty": _f(r.q0),
                               "share": (g0 / gmv0 * 100 if gmv0 else 0), "delta": _pct(g0, _f(r.g1))})

    # ② 러닝화 vs 일반 split (전일)
    run_split = {"running_gmv": 0.0, "running_qty": 0.0, "normal_gmv": 0.0, "normal_qty": 0.0,
                 "running_share": 0.0, "available": has_run}
    run_brands, run_goods = [], []
    if has_run:
        rn = store.query(
            f"""SELECT CAST(COALESCE(is_running, 0) AS INT) run,
                       CAST(sum(gmv) AS DOUBLE) gmv, CAST(sum(qty) AS DOUBLE) qty
                FROM sales WHERE CAST(sales_date AS DATE)=?{fsql} GROUP BY 1""", [d0] + fp)
        for r in rn.itertuples(index=False):
            if int(r.run) == 1:
                run_split["running_gmv"] = _f(r.gmv); run_split["running_qty"] = _f(r.qty)
            else:
                run_split["normal_gmv"] = _f(r.gmv); run_split["normal_qty"] = _f(r.qty)
        run_total = run_split["running_gmv"]
        run_split["running_share"] = (run_total / gmv0 * 100 if gmv0 else 0)

        # ③ 러닝화 브랜드 TOP (전일 GMV 상위 · 러닝화 내 비중 · 전일대비)
        rb = store.query(
            f"""SELECT brand_nm,
                       CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g0,
                       CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g1,
                       CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN qty ELSE 0 END) AS DOUBLE) q0
                FROM sales WHERE CAST(sales_date AS DATE) IN (?, ?){fsql} AND COALESCE(is_running, 0) = 1
                GROUP BY brand_nm""", [d0, d1q, d0, d0, d1q] + fp)
        if not rb.empty:
            rb = rb[rb["g0"] > 0].sort_values("g0", ascending=False).head(15)
            for r in rb.itertuples(index=False):
                g0 = _f(r.g0)
                run_brands.append({"name": r.brand_nm, "gmv": g0, "qty": _f(r.q0),
                                   "share": (g0 / run_total * 100 if run_total else 0), "delta": _pct(g0, _f(r.g1))})

        # ④ 러닝화 모델(goods) TOP (전일 GMV 상위)
        rg = store.query(
            f"""SELECT goods_no, any_value(goods_nm) nm, any_value(brand_nm) brand,
                       CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g0,
                       CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN gmv ELSE 0 END) AS DOUBLE) g1,
                       CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN qty ELSE 0 END) AS DOUBLE) q0
                FROM sales WHERE CAST(sales_date AS DATE) IN (?, ?){fsql} AND COALESCE(is_running, 0) = 1
                GROUP BY goods_no""", [d0, d1q, d0, d0, d1q] + fp)
        if not rg.empty:
            rg = rg[rg["g0"] > 0].sort_values("g0", ascending=False).head(20)
            for r in rg.itertuples(index=False):
                g0 = _f(r.g0)
                run_goods.append({"goods_no": int(r.goods_no), "name": r.nm, "brand": r.brand, "gmv": g0, "qty": _f(r.q0),
                                  "share": (g0 / run_total * 100 if run_total else 0), "delta": _pct(g0, _f(r.g1))})

    return {"cat_medium": cat_medium, "run_split": run_split, "run_brands": run_brands, "run_goods": run_goods}


def _heavy_sections(d4, dnames, d0, d1, fsql, fp, gmv0):
    """주목상품(4일)·재고보충(매장×상품)·액션포인트 — 재고 parquet 조인 포함."""
    import pandas as pd

    # ===== 주목 상품: goods_no × 4일 수량 =====
    case_cols = ", ".join(
        f"CAST(sum(CASE WHEN CAST(sales_date AS DATE)='{d4[i]}' THEN qty ELSE 0 END) AS DOUBLE) q{i}"
        for i in range(len(d4)))
    g = store.query(
        f"""SELECT goods_no, any_value(goods_nm) nm, any_value(brand_nm) brand, {case_cols}
            FROM sales WHERE CAST(sales_date AS DATE) IN ({','.join(['?'] * len(d4))}){fsql}
            GROUP BY goods_no""", d4 + fp)

    inv = store.get_inventory_goods()
    ic = _inv_cols(list(inv.columns))
    # logi = 물류 가용(창고 합계=허브합계). 통합 원장 스냅샷엔 허브1000/1700/MFS 열이 없어 그 셋은 0, logi 만 채워진다.
    keep = ["goods_no"] + [ic[k] for k in ("store_stock", "hub_total", "hub1000", "hub1700", "mfs") if ic.get(k)]
    inv_small = inv[keep].rename(columns={
        ic["store_stock"]: "store_stock", ic.get("hub_total"): "logi", ic.get("hub1000"): "hub1000",
        ic.get("hub1700"): "hub1700", ic.get("mfs"): "mfs"})

    notable = []
    if not g.empty:
        tag: dict = {}
        top5 = g.sort_values("q0", ascending=False).head(5)["goods_no"].tolist()
        for gn in top5:
            tag[gn] = {"kind": "판매TOP", "pct": None}
        if d1 is not None and "q1" in g.columns:
            rr = g[g["q1"] >= 2].copy()
            if not rr.empty:
                rr["gr"] = (rr["q0"] - rr["q1"]) / rr["q1"] * 100
                for r in rr.sort_values("gr", ascending=False).head(5).itertuples():
                    tag.setdefault(int(r.goods_no), {"kind": "급등", "pct": _f(r.gr)})
                for r in rr.sort_values("gr").head(5).itertuples():
                    tag.setdefault(int(r.goods_no), {"kind": "급락", "pct": _f(r.gr)})
        gi = g.set_index("goods_no")
        gi = gi.join(inv_small.set_index("goods_no"))
        order = {"판매TOP": 0, "급등": 1, "급락": 2}
        for gn in sorted(tag.keys(), key=lambda x: (order[tag[x]["kind"]], -_f(gi.loc[x, "q0"]) if x in gi.index else 0)):
            if gn not in gi.index:
                continue
            row = gi.loc[gn]
            notable.append({
                "goods_no": int(gn), "name": row.get("nm", ""), "brand": row.get("brand", ""),
                "tag": tag[gn]["kind"], "tag_pct": tag[gn]["pct"],
                "days": [_f(row.get(f"q{i}", 0)) for i in range(len(d4))],
                "store_stock": _f(row.get("store_stock", 0)),
                "logi": _f(row.get("logi", 0)),                 # 물류 가용(센터, 할당 제외) — 화면은 이 한 열만 표시
                "hub1000": _f(row.get("hub1000", 0)),
                "hub1700": _f(row.get("hub1700", 0)),
                "mfs": _f(row.get("mfs", 0)),
            })

    # ===== 재고보충: (매장×상품) — 전체 계산은 _restock_df로 일원화(CSV 전체와 동일) =====
    m = _restock_df(d0, fsql, fp)
    restock_count = int(len(m))
    urgent = m[m["store_stock"] <= 0]
    actions_urgent = {"count": int(len(urgent)), "first": None}
    if len(urgent):
        u = urgent.iloc[0]
        actions_urgent["first"] = {
            "store": u["store_name"], "brand": u["brand_nm"],
            "goods_nm": str(u["goods_nm"])[:20], "sold": _f(u["sold"])}
    restock = [{
        "store": r.store_name, "brand": r.brand_nm, "goods_no": int(r.goods_no),
        "name": r.goods_nm, "sold": _f(r.sold), "store_stock": _f(r.store_stock),
        "hub_total": _f(r.hub_total), "urgent": bool(r.store_stock <= 0),
    } for r in m.head(3000).itertuples()]

    # ===== 액션포인트: 매장 전일 vs 직전일 판매수량 =====
    spike = {"up": None, "down": None}
    if d1 is not None:
        sq = store.query(
            f"""SELECT store_name,
                       CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN qty ELSE 0 END) AS DOUBLE) q0,
                       CAST(sum(CASE WHEN CAST(sales_date AS DATE)=? THEN qty ELSE 0 END) AS DOUBLE) q1
                FROM sales WHERE CAST(sales_date AS DATE) IN (?, ?){fsql}
                GROUP BY store_name""", [d0, d1, d0, d1] + fp)
        sq = sq[sq["q1"] >= 3].copy()
        if not sq.empty:
            sq["pct"] = (sq["q0"] - sq["q1"]) / sq["q1"] * 100
            up = sq.sort_values("pct", ascending=False).iloc[0]
            dn = sq.sort_values("pct").iloc[0]
            spike["up"] = {"store": up["store_name"], "pct": _f(up["pct"])}
            spike["down"] = {"store": dn["store_name"], "pct": _f(dn["pct"])}

    actions = {
        "spike_up": spike["up"], "spike_down": spike["down"],
        "urgent_count": actions_urgent["count"], "urgent_first": actions_urgent["first"],
        "restock_count": restock_count,
    }
    return notable, restock, actions


def report(basis: str | None = None, seg: str | None = None, grp: str | None = None) -> dict:
    basis = basis or "전체"
    seg = seg or "전체"
    grp = grp or "전체"
    k = (_mtime("sales"), _mtime("inventory_goods"), _mtime("inventory_store_long"), basis, seg, grp)
    if k not in _cache:
        if len(_cache) > 64:
            _cache.clear()
        _cache[k] = compute(basis, seg, grp)
    return _cache[k]
