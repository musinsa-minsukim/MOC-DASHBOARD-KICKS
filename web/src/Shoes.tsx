import { useEffect, useMemo, useState } from "react";
import { Footprints, Rocket, RotateCw } from "lucide-react";
import { api, won, num, compact } from "./lib";
import { Card, CardBody, SectionTitle, Spinner, Chip } from "./ui";
import { Report, reportColors, DeltaBadge, BarRow, Thumb, pLink } from "./Summary";

type Daily = any;

// 신발 중카테별 실적(전일) — 스니커즈/계절슈즈/제화/기타… GMV·비중·전일대비
function CatMedium({ rows }: { rows: any[] }) {
  if (!Array.isArray(rows) || rows.length === 0) return null;
  const mx = Math.max(...rows.map((r) => r.gmv), 1);
  return (
    <Card>
      <CardBody>
        <SectionTitle title="신발 중카테고리별 실적 (전일)" sub="GMV · 신발 내 비중 · 전일 대비" />
        <div className="mt-1">
          {rows.map((r, i) => (
            <div key={r.name} className="flex items-center gap-3 py-1.5">
              <span className="w-6 shrink-0 text-right text-xs font-semibold text-slate-300 dark:text-slate-500">{i + 1}</span>
              <div className="min-w-0 flex-1">
                <div className="flex items-baseline justify-between gap-2">
                  <span className="truncate text-sm font-medium text-slate-700 dark:text-slate-200" title={r.name}>{r.name}</span>
                  <span className="shrink-0 text-sm font-semibold tabular-nums text-slate-800 dark:text-slate-100">{won(r.gmv)}</span>
                </div>
                <div className="mt-1 flex items-center gap-2">
                  <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
                    <div className="h-full rounded-full" style={{ width: `${Math.max(2, Math.min(100, (r.gmv / mx) * 100))}%`, backgroundColor: "#6366f1" }} />
                  </div>
                  <span className="w-12 shrink-0 text-right text-[11px] text-slate-400 dark:text-slate-400">{r.share.toFixed(1)}%</span>
                  <span className="w-14 shrink-0 text-right"><DeltaBadge v={r.delta} /></span>
                </div>
              </div>
            </div>
          ))}
        </div>
      </CardBody>
    </Card>
  );
}

// 러닝화 vs 일반화 split(전일) + 러닝화 브랜드/모델 TOP
function Running({ shoes }: { shoes: any }) {
  const rs = shoes?.run_split;
  if (!rs) return null;
  if (!rs.available) {
    return (
      <Card>
        <CardBody>
          <SectionTitle title="러닝화 분석" sub="러닝화(무신사 런 취급 신발) vs 일반화" />
          <p className="py-4 text-center text-sm text-slate-400 dark:text-slate-400">
            러닝화 분해는 다음 데이터 전체 갱신 이후 제공됩니다 (판매 캐시에 러닝화 플래그 반영 대기 중).
          </p>
        </CardBody>
      </Card>
    );
  }
  const brands: any[] = shoes.run_brands ?? [];
  const goods: any[] = shoes.run_goods ?? [];
  const maxBrand = Math.max(...brands.map((b) => b.gmv), 1);
  return (
    <>
      <Card>
        <CardBody>
          <SectionTitle title="러닝화 vs 일반화 (전일)" sub="러닝화 = 무신사 런(RUN) 취급 신발 기준" />
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div className="rounded-lg border border-indigo-100 bg-indigo-50/40 p-4 dark:border-indigo-900/60 dark:bg-indigo-950/30">
              <div className="flex items-center gap-2 text-indigo-600 dark:text-indigo-300"><Rocket size={15} /><span className="text-xs font-medium">러닝화 GMV</span></div>
              <div className="mt-1.5 text-xl font-bold tabular-nums text-slate-900 dark:text-slate-50">{won(rs.running_gmv)}</div>
              <div className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">{num(rs.running_qty)}개 · 신발 내 <b className="text-indigo-600 dark:text-indigo-300">{rs.running_share.toFixed(1)}%</b></div>
            </div>
            <div className="rounded-lg border border-slate-100 p-4 dark:border-slate-800">
              <div className="flex items-center gap-2 text-slate-500 dark:text-slate-400"><Footprints size={15} /><span className="text-xs font-medium">일반화 GMV</span></div>
              <div className="mt-1.5 text-xl font-bold tabular-nums text-slate-900 dark:text-slate-50">{won(rs.normal_gmv)}</div>
              <div className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">{num(rs.normal_qty)}개</div>
            </div>
            <div className="rounded-lg border border-slate-100 p-4 dark:border-slate-800">
              <div className="text-xs font-medium text-slate-500 dark:text-slate-400">러닝화 객단가(수량가중 평균가)</div>
              <div className="mt-1.5 text-xl font-bold tabular-nums text-slate-900 dark:text-slate-50">{rs.running_qty ? won(rs.running_gmv / rs.running_qty) : "—"}</div>
              <div className="mt-0.5 text-xs text-slate-400 dark:text-slate-400">일반화 {rs.normal_qty ? won(rs.normal_gmv / rs.normal_qty) : "—"}</div>
            </div>
          </div>
        </CardBody>
      </Card>

      {(brands.length > 0 || goods.length > 0) && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {brands.length > 0 && (
            <Card><CardBody>
              <SectionTitle title="러닝화 브랜드 TOP" sub="전일 GMV · 러닝화 내 비중 · 전일 대비" />
              <div className="mt-1">
                {brands.map((b, i) => (
                  <BarRow key={b.name} rank={i + 1} name={b.name} value={compact(b.gmv)} share={(b.gmv / maxBrand) * 100} meta={`${b.share.toFixed(0)}%`} color="#6366f1" />
                ))}
              </div>
            </CardBody></Card>
          )}
          {goods.length > 0 && (
            <Card><CardBody>
              <SectionTitle title="러닝화 모델 TOP" sub="전일 GMV 상위 모델 · 전일 대비" />
              <div className="max-h-[420px] overflow-x-auto overflow-y-auto">
                <table className="w-full text-sm">
                  <thead className="sticky top-0 bg-white dark:bg-slate-900">
                    <tr className="border-b border-slate-100 text-left text-xs text-slate-400 dark:border-slate-800 dark:text-slate-500">
                      <th className="py-2 pr-2 font-medium">#</th>
                      <th className="py-2 pr-3 font-medium">상품</th>
                      <th className="py-2 pr-3 text-right font-medium">GMV</th>
                      <th className="py-2 pr-2 text-right font-medium">수량</th>
                      <th className="py-2 text-right font-medium">전일比</th>
                    </tr>
                  </thead>
                  <tbody>
                    {goods.map((g, i) => (
                      <tr key={g.goods_no} className="border-b border-slate-50 last:border-0 dark:border-slate-800/60">
                        <td className="py-2 pr-2 text-xs text-slate-300 dark:text-slate-500">{i + 1}</td>
                        <td className="py-2 pr-3 text-slate-700 dark:text-slate-200" title={`${g.brand} · ${g.name}`}>
                          <div className="flex items-center gap-2"><Thumb u={g.img_url} /><span className="min-w-0 max-w-[220px] truncate"><span className="text-slate-400">{g.brand}</span> {pLink(g.goods_no, g.name)}</span></div>
                        </td>
                        <td className="py-2 pr-3 text-right font-semibold tabular-nums text-slate-800 dark:text-slate-100">{compact(g.gmv)}</td>
                        <td className="py-2 pr-2 text-right tabular-nums text-slate-500 dark:text-slate-400">{num(g.qty)}</td>
                        <td className="py-2 text-right"><DeltaBadge v={g.delta} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </CardBody></Card>
          )}
        </div>
      )}
    </>
  );
}

export default function Shoes({ dark }: { meta?: any; dark: boolean }) {
  const [seg, setSeg] = useState<string>("전체");
  const [grp, setGrp] = useState<string>("전체");
  const [d, setD] = useState<Daily | null>(null);
  const [err, setErr] = useState("");
  const [reloadKey, setReloadKey] = useState(0);

  // basis=Shoes 고정 — 신발(cat_top=Shoes) 한정 리포트
  const qs = useMemo(() => {
    const p = new URLSearchParams();
    p.append("basis", "Shoes");
    if (seg && seg !== "전체") p.append("seg", seg);
    if (grp && grp !== "전체") p.append("grp", grp);
    return "?" + p.toString();
  }, [seg, grp]);

  useEffect(() => {
    let alive = true;
    setD(null);
    setErr("");
    api.daily(qs).then((r) => alive && setD(r)).catch((e) => alive && setErr(e.message));
    return () => { alive = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [qs, reloadKey]);

  const C = reportColors(dark);

  if (err)
    return (
      <div className="rounded-xl border border-rose-200 bg-rose-50 p-6 text-center dark:border-rose-900 dark:bg-rose-950/30">
        <p className="text-sm text-rose-600 dark:text-rose-400">데이터를 불러오지 못했습니다: {err}</p>
        <button onClick={() => setReloadKey((k) => k + 1)} className="mt-3 inline-flex items-center gap-1.5 rounded-lg bg-rose-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-rose-700">
          <RotateCw size={14} /> 다시 시도
        </button>
      </div>
    );

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-lg font-bold text-slate-800 dark:text-slate-100"><Footprints size={18} className="text-indigo-500" /> SHOES 리포트</h1>
          <p className="mt-0.5 text-sm text-slate-400 dark:text-slate-400">
            {d ? <>신발(Shoes) 한정 · 최신 데이터일 <span className="font-semibold text-slate-600 dark:text-slate-300">{d.latest}</span>{d.prev && <> · 직전일({d.prev}) 대비 · 사이드바 필터와 무관</>}</> : "불러오는 중…"}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex items-center gap-1.5">
            {[["전체", "통합"], ["킥스", "킥스"], ["킥스외", "킥스 외"]].map(([v, lbl]) => (
              <Chip key={v} active={grp === v} onClick={() => setGrp(v)}>{lbl}</Chip>
            ))}
          </div>
          <span className="text-slate-200 dark:text-slate-700">|</span>
          <div className="flex items-center gap-1.5">
            {["전체", "매입", "위탁"].map((s) => (
              <Chip key={s} active={seg === s} onClick={() => setSeg(s)}>{s}</Chip>
            ))}
          </div>
        </div>
      </div>

      {!d ? (
        <div className="flex h-72 flex-col items-center justify-center gap-3 text-slate-400 dark:text-slate-400">
          <Spinner className="h-7 w-7" />
          <span className="text-sm">SHOES 리포트 불러오는 중…</span>
        </div>
      ) : d.empty ? (
        <div className="p-10 text-center text-sm text-slate-400">선택한 기준에 해당하는 신발 판매 데이터가 없습니다.</div>
      ) : (
        <>
          {/* 공통 리포트 전체 (신발 필터 적용) — 종합/액션/주목상품/추이/매장·브랜드·상품 */}
          <Report d={d} C={C} qs={qs} />
          {/* 신발 특화 섹션 (basis=Shoes 전용) — 하단 배치 */}
          {d.shoes && <CatMedium rows={d.shoes.cat_medium} />}
          {d.shoes && <Running shoes={d.shoes} />}
        </>
      )}
    </div>
  );
}
