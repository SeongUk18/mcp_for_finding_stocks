"""
수급(외국인·기관·개인 순매수)이 다음 날 수익을 예측하는가 — 데이터 기반 탐색 (numpy만 사용).

입력: mcp-market-data/.cache/investor/{code}.json (fetch_investor_history.py), .cache/daily/stock_{code}.json
가격 지표·라벨·비용·분할·필터는 discover_rules.py와 같다.
  학습 < 20250701 (수급 이력이 2024-05부터라 실질 2024-05 중순~) / 검증 < 20260101 / 시험 ≥ 20260101 (마지막에 한 번만)
  비용 0.45% 차감, D+1 시가가 상한가 근처(+29.5%↑)면 체결 불가, r_cc는 D 상한가 마감 제외
  20일 평균 거래대금 ≥ 5억, 가격 ≥ 1,000원

수행
  1) 기간별(반기) baseline
  2) 수급 지표 단변량 5분위 (학습 경계로 자른 뒤 각 구간 성적)
  3) 루틴의 현재 규칙("외인 또는 기관 2일 이상 연속 순매수 → 통과 / 외인·기관 모두 순매도 & 개인만 순매수 → 제외") 검증
  4) 빔 탐색(조건 최대 3개): 수급만 / 가격만 / 가격+수급 — 학습 LCB로 찾고, 검증 LCB로 5개 고르고, 시험 1회
주의: 수급 확정치는 장 마감 후(대략 16~18시) 나온다. D+1 시가 진입(r_oc, r_o3)은 문제없지만
      D 종가 매수(r_cc)는 정규장 종가 시점엔 확정 수급을 모른다 → r_cc 결과는 참고용(룩어헤드 소지).
실행: .research-venv\\Scripts\\python.exe research\\discover_flow.py
"""
from __future__ import annotations

import json
import math
import os
import time

import numpy as np

np.seterr(all="ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "mcp-market-data", ".cache")
OUT = os.path.join(ROOT, "research", "out")
os.makedirs(OUT, exist_ok=True)

COST = 0.45
MIN_TV = 5e8
MIN_PX = 1000
TRAIN_END, VALID_END = "20250701", "20260101"
MIN_ROWS, MIN_DAYS = 400, 100
BEAM, MAX_DEPTH = 40, int(os.environ.get("FLOW_DEPTH", "3"))

t0 = time.time()
LOGF = open(os.path.join(OUT, "discover_flow_rot_log.txt" if os.environ.get("FLOW_SKIP_SEARCH") else "discover_flow_log.txt"), "w", encoding="utf-8")


def log(*a):
    s = f"[{time.time() - t0:6.0f}s] " + " ".join(str(x) for x in a)
    print(s, flush=True)
    LOGF.write(s + "\n")
    LOGF.flush()


def load(name):
    with open(os.path.join(CACHE, "daily", name), encoding="utf-8") as fp:
        return json.load(fp)["bars"]


uni = json.load(open(os.path.join(CACHE, "universe_kr.json"), encoding="utf-8"))["stocks"]
idx = {}
for m, c in (("KOSPI", "0001"), ("KOSDAQ", "1001")):
    b = load(f"index_{c}.json")
    d = np.array([x["date"] for x in b])
    cl = np.array([x["close"] for x in b], float)
    ma20 = np.convolve(cl, np.ones(20) / 20, "full")[: len(cl)]
    ma20[:19] = np.nan
    r1 = np.r_[np.nan, cl[1:] / cl[:-1] - 1] * 100
    idx[m] = {dd: (cl[i], r1[i], (cl[i] / ma20[i] - 1) * 100 if not np.isnan(ma20[i]) else np.nan) for i, dd in enumerate(d)}


def sma(x, n):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        c = np.cumsum(np.r_[0, x])
        out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def rsum(x, n):
    """NaN이 하나라도 있으면 NaN인 이동합."""
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        w = np.lib.stride_tricks.sliding_window_view(x, n)
        out[n - 1:] = w.sum(axis=1)
    return out


def rolling(x, n, fn):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        w = np.lib.stride_tricks.sliding_window_view(x, n)
        out[n - 1:] = fn(w, axis=1)
    return out


def streak(x):
    """부호 있는 연속일: 순매수 k일 연속이면 +k, 순매도 k일 연속이면 -k, 0이면 0. NaN이면 NaN."""
    out = np.full(len(x), np.nan)
    prev = 0.0
    for i, v in enumerate(x):
        if np.isnan(v):
            prev = 0.0
            continue
        if v > 0:
            prev = prev + 1 if prev > 0 else 1
        elif v < 0:
            prev = prev - 1 if prev < 0 else -1
        else:
            prev = 0
        out[i] = prev
    return out


PRICE_FEATS = ["ret1", "ret3", "ret5", "ret10", "ret20", "ret60", "gap", "body", "clpos", "upshadow", "range",
               "vr1", "vr3", "vr5", "tv20_log", "px_log", "c_ma5", "c_ma20", "c_ma60", "c_ma120", "ma_align",
               "from52h", "from52l", "atr_pct", "atr_ratio", "rsi14", "surge20", "surge60", "since_surge", "maxret20",
               "upstreak", "rs5", "rs20", "idx_ret1", "idx_c_ma20", "kosdaq"]
FLOW_FEATS = ["f_v", "i_v", "p_v", "fi_v", "f_a20", "i_a20", "p_a20",
              "f3", "f5", "f10", "i3", "i5", "i10", "p3", "p5", "fi3", "fi5",
              "f_str", "i_str", "both_buy", "fi_buy_p_sell", "ind_only", "ind_only2",
              "pens_v", "ivtr_v", "pef_v", "scrt_v", "etc_v", "pens3", "ivtr3",
              "rt_pass", "rt_excl"]
FEATS = PRICE_FEATS + FLOW_FEATS
NP = len(PRICE_FEATS)


def num(rows, k):
    out = np.full(len(rows), np.nan)
    for i, r in enumerate(rows):
        v = r.get(k)
        if v not in (None, ""):
            try:
                out[i] = float(v)
            except ValueError:
                pass
    return out


rows, labels, dates, codes = [], [], [], []
n_stock = n_flow_stock = 0
cov = {"flow_rows_total": 0, "flow_rows_dropped_on_fetch": 0, "flow_files": 0, "flow_min": None, "flow_max": None}
for s in uni:
    try:
        b = load(f"stock_{s['code']}.json")
    except (OSError, ValueError):
        continue
    try:
        fdoc = json.load(open(os.path.join(CACHE, "investor", f"{s['code']}.json"), encoding="utf-8"))
    except (OSError, ValueError):
        continue
    cov["flow_files"] += 1
    cov["flow_rows_total"] += fdoc["kept"]
    cov["flow_rows_dropped_on_fetch"] += fdoc["dropped"]
    fr = fdoc["rows"]
    if fr:
        lo_, hi_ = fr[0]["stck_bsop_date"], fr[-1]["stck_bsop_date"]
        cov["flow_min"] = min(cov["flow_min"] or lo_, lo_)
        cov["flow_max"] = max(cov["flow_max"] or hi_, hi_)
    b = [x for x in b if x.get("close") and x.get("open") and x.get("high") and x.get("low")]
    if len(b) < 130 or len(fr) < 30:
        continue
    n_stock += 1
    d = np.array([x["date"] for x in b])
    o = np.array([x["open"] for x in b], float)
    h = np.array([x["high"] for x in b], float)
    lo = np.array([x["low"] for x in b], float)
    c = np.array([x["close"] for x in b], float)
    v = np.array([float(x.get("volume") or 0) for x in b])
    n = len(c)
    pc = np.r_[np.nan, c[:-1]]
    r1 = (c / pc - 1) * 100

    def ret(k):
        return np.r_[np.full(k, np.nan), c[k:] / c[:-k] - 1] * 100

    tr = np.fmax(h - lo, np.fmax(np.abs(h - pc), np.abs(lo - pc)))
    atr14, atr5, atr20 = sma(tr, 14), sma(tr, 5), sma(tr, 20)
    vprev20 = np.r_[np.nan, sma(v, 20)[:-1]]
    v3 = sma(v, 3)
    v5 = sma(v, 5)
    vprior20 = np.r_[np.full(3, np.nan), sma(v, 20)[:-3]]
    tv20 = sma(c * v, 20)
    v20 = sma(v, 20)
    ma5, ma20, ma60, ma120 = sma(c, 5), sma(c, 20), sma(c, 60), sma(c, 120)
    hi250 = rolling(c, min(250, n), np.max) if n >= 250 else rolling(c, 60, np.max)
    lo250 = rolling(c, min(250, n), np.min) if n >= 250 else rolling(c, 60, np.min)
    hi250 = np.where(np.isnan(hi250), rolling(c, 60, np.max), hi250)
    lo250 = np.where(np.isnan(lo250), rolling(c, 60, np.min), lo250)
    dlt = np.r_[0, np.diff(c)]
    g = sma(np.maximum(dlt, 0), 14)
    l_ = sma(np.maximum(-dlt, 0), 14)
    rsi = np.where(l_ > 0, 100 - 100 / (1 + g / np.where(l_ > 0, l_, 1)), 100.0)
    surge = (r1 >= 15).astype(float)
    surge20 = rolling(surge, 20, np.sum)
    surge60 = rolling(surge, 60, np.sum)
    maxret20 = rolling(np.nan_to_num(r1), 20, np.max)
    since = np.full(n, 60.0)
    last = -999
    for i in range(n):
        if surge[i]:
            last = i
        since[i] = min(60, i - last)
    up = np.zeros(n)
    for i in range(1, n):
        up[i] = up[i - 1] + 1 if c[i] > c[i - 1] else 0
    ix = idx[s["market"]]
    ic = np.array([ix.get(dd, (np.nan,) * 3)[0] for dd in d], float)
    ir1 = np.array([ix.get(dd, (np.nan,) * 3)[1] for dd in d], float)
    icm = np.array([ix.get(dd, (np.nan,) * 3)[2] for dd in d], float)

    def iret(k):
        return np.r_[np.full(k, np.nan), ic[k:] / ic[:-k] - 1] * 100

    rng = h - lo
    pfeat = np.column_stack([
        r1, ret(3), ret(5), ret(10), ret(20), ret(60),
        (o / pc - 1) * 100, (c / o - 1) * 100,
        np.where(rng > 0, (c - lo) / np.where(rng > 0, rng, 1), 0.5),
        np.where(rng > 0, (h - np.maximum(o, c)) / np.where(rng > 0, rng, 1), 0),
        rng / pc * 100,
        v / vprev20, v3 / vprior20, v5 / vprev20,
        np.log10(np.maximum(tv20, 1)), np.log10(c),
        (c / ma5 - 1) * 100, (c / ma20 - 1) * 100, (c / ma60 - 1) * 100, (c / ma120 - 1) * 100,
        ((ma5 > ma20) & (ma20 > ma60)).astype(float),
        (c / hi250 - 1) * 100, (c / lo250 - 1) * 100,
        atr14 / c * 100, atr5 / atr20, rsi, surge20, surge60, since, maxret20, up,
        ret(5) - iret(5), ret(20) - iret(20), ir1, icm,
        np.full(n, 1.0 if s["market"] == "KOSDAQ" else 0.0),
    ])

    # ---- 수급: 일봉 날짜에 맞춰 붙인다 (없는 날은 NaN)
    pos = {dd: i for i, dd in enumerate(d)}
    fi_idx = np.array([pos.get(r["stck_bsop_date"], -1) for r in fr])
    okf = fi_idx >= 0

    def col(k):
        a = np.full(n, np.nan)
        a[fi_idx[okf]] = num(fr, k)[okf]
        return a

    F, I, P = col("frgn_ntby_qty"), col("orgn_ntby_qty"), col("prsn_ntby_qty")
    PEN, IVT, PEF, SCR, ETC = col("fund_ntby_qty"), col("ivtr_ntby_qty"), col("pe_fund_ntby_vol"), col("scrt_ntby_qty"), col("etc_ntby_qty")
    VF = col("acml_vol")
    vv = np.where(VF > 0, VF, np.nan)
    v20s = np.where(v20 > 0, v20, np.nan)
    Fp, Ip, Pp = np.r_[np.nan, F[:-1]], np.r_[np.nan, I[:-1]], np.r_[np.nan, P[:-1]]
    fstr, istr = streak(F), streak(I)
    ind_only = ((F < 0) & (I < 0) & (P > 0)).astype(float)
    ind_only_p = ((Fp < 0) & (Ip < 0) & (Pp > 0)).astype(float)
    nanm = np.isnan(F) | np.isnan(I) | np.isnan(P)
    ffeat = np.column_stack([
        F / vv, I / vv, P / vv, (F + I) / vv, F / v20s, I / v20s, P / v20s,
        rsum(F, 3) / v20s, rsum(F, 5) / v20s, rsum(F, 10) / v20s,
        rsum(I, 3) / v20s, rsum(I, 5) / v20s, rsum(I, 10) / v20s,
        rsum(P, 3) / v20s, rsum(P, 5) / v20s, rsum(F + I, 3) / v20s, rsum(F + I, 5) / v20s,
        fstr, istr,
        ((F > 0) & (I > 0)).astype(float),
        ((F > 0) & (I > 0) & (P < 0)).astype(float),
        ind_only, ind_only * ind_only_p,
        PEN / vv, IVT / vv, PEF / vv, SCR / vv, ETC / vv, rsum(PEN, 3) / v20s, rsum(IVT, 3) / v20s,
        ((fstr >= 2) | (istr >= 2)).astype(float),
        ind_only,
    ])
    ffeat[nanm] = np.nan
    feat = np.column_stack([pfeat, ffeat])

    o1 = np.r_[o[1:], np.nan]
    h1 = np.r_[h[1:], np.nan]
    c1 = np.r_[c[1:], np.nan]
    c3 = np.r_[c[3:], np.full(3, np.nan)]
    fill = o1 < c * 1.295
    r_oc = np.where(fill, (c1 / o1 - 1) * 100 - COST, np.nan)
    r_o3 = np.where(fill, (c3 / o1 - 1) * 100 - COST, np.nan)
    fill_c = c < pc * 1.29
    r_cc = np.where(fill_c, (c1 / c - 1) * 100 - COST, np.nan)
    up15 = np.where(np.isnan(h1), np.nan, (h1 >= c * 1.15) * 100.0)   # 퍼센트 단위(평균 = 발생률 %)
    lab = np.column_stack([r_oc, r_o3, r_cc, up15])
    ok = (np.arange(n) >= 60) & (np.arange(n) < n - 3) & (tv20 >= MIN_TV) & (c >= MIN_PX)
    ok &= ~np.isnan(feat).any(axis=1) & ~np.isnan(lab[:, :3]).all(axis=1)
    rows.append(feat[ok].astype(np.float32))
    labels.append(lab[ok])
    dates.append(d[ok])
    codes.append(np.full(ok.sum(), s["code"]))

X = np.vstack(rows)
Y = np.vstack(labels)
D = np.concatenate(dates)
CODE = np.concatenate(codes)
log(f"stocks={n_stock} rows={len(X)} days={len(np.unique(D))} period {min(D)}~{max(D)} coverage={cov}")

UD, DI = np.unique(D, return_inverse=True)
NDAYS = len(UD)
tr_m = D < TRAIN_END
va_m = (D >= TRAIN_END) & (D < VALID_END)
te_m = D >= VALID_END
log(f"train={tr_m.sum()} valid={va_m.sum()} test={te_m.sum()}")


def half(dd):
    return dd[:4] + ("H1" if dd[4:6] <= "06" else "H2")


HALF = np.array([half(x) for x in D])
HALVES = sorted(set(HALF))
TARGETS = {"r_oc": 0, "r_o3": 1, "r_cc": 2, "up15": 3}


def stats(m, y, d):
    sel = m & ~np.isnan(y)
    n = int(sel.sum())
    if n == 0:
        return None
    yy = y[sel]
    dd = d[sel]
    cnt = np.bincount(dd, minlength=NDAYS)
    tot = np.bincount(dd, weights=yy, minlength=NDAYS)
    has = cnt > 0
    daym = tot[has] / cnt[has]
    nd = int(has.sum())
    se = daym.std(ddof=1) / math.sqrt(nd) if nd > 2 else float("inf")
    return {"n": n, "days": nd, "mean": round(float(yy.mean()), 4), "day_mean": round(float(daym.mean()), 4),
            "lcb": round(float(daym.mean() - 2 * se), 4), "t": round(float(daym.mean() / se), 2) if se > 0 else 0.0,
            "win": round(float((yy > 0).mean() * 100), 2), "per_day": round(n / nd, 1)}


def by_half(m, ti):
    out = {}
    for hh in HALVES:
        hm = HALF == hh
        st = stats(m & hm, Y[:, ti], DI)
        bs = stats(hm, Y[:, ti], DI)
        out[hh] = {"rule": None if st is None else {k: st[k] for k in ("n", "day_mean", "t", "per_day")},
                   "base": bs["day_mean"] if bs else None,
                   "excess": None if (st is None or bs is None) else round(st["day_mean"] - bs["day_mean"], 4)}
    return out


def by_split(m, ti):
    y = Y[:, ti]
    return {k: stats(m & sm, y, DI) for k, sm in (("train", tr_m), ("valid", va_m), ("test", te_m))}


results = {"coverage": cov, "rows": int(len(X)), "stocks": n_stock, "period": [str(min(D)), str(max(D))],
           "feats": FEATS, "splits": {"train_end": TRAIN_END, "valid_end": VALID_END}}

# ---------------------------------------------------------------- 1) 기간별 baseline
ALL = np.ones(len(X), bool)
results["baseline"] = {t: {"split": by_split(ALL, ti), "half": {hh: stats(HALF == hh, Y[:, ti], DI) for hh in HALVES}}
                       for t, ti in TARGETS.items()}
for t, ti in TARGETS.items():
    b = results["baseline"][t]
    log(f"[baseline {t}] " + " ".join(f"{hh}={b['half'][hh]['day_mean']:+.3f}(n={b['half'][hh]['n']})" for hh in HALVES))

# ---------------------------------------------------------------- 2) 단변량 5분위
uni_res = {}
for j in range(NP, len(FEATS)):
    name = FEATS[j]
    colv = X[:, j]
    uq = np.unique(colv[tr_m])
    if len(uq) <= 3:
        edges = None
        bins = [(f"=={u:g}", colv == u) for u in uq]
    else:
        edges = np.percentile(colv[tr_m], [20, 40, 60, 80])
        bidx = np.searchsorted(edges, colv, side="right")
        bins = [(f"Q{q + 1}", bidx == q) for q in range(5)]
    res = {}
    for lbl, bm in bins:
        res[lbl] = {t: {k: (v["day_mean"] if v else None) for k, v in by_split(bm, ti).items()} for t, ti in TARGETS.items()}
        res[lbl]["share"] = round(float(bm.mean() * 100), 1)
    uni_res[name] = {"edges": None if edges is None else [float(e) for e in edges], "bins": res}
results["univariate"] = uni_res
def ff(x):
    return "na" if x is None else f"{x:+.2f}"


log("univariate (r_oc / r_o3 day_mean train|valid|test by bin):")
for name, r in uni_res.items():
    parts = []
    for lbl, v in r["bins"].items():
        parts.append(f"{lbl}({v['share']}%):oc " + "|".join(ff(v['r_oc'][k]) for k in ("train", "valid", "test"))
                     + " o3 " + "|".join(ff(v['r_o3'][k]) for k in ("train", "valid", "test")))
    log(f"  {name}: " + " ; ".join(parts))

# ---------------------------------------------------------------- 3) 루틴 현재 규칙
fj = {f: FEATS.index(f) for f in FEATS}
rt_pass = X[:, fj["rt_pass"]] == 1
rt_excl = X[:, fj["rt_excl"]] == 1
ret1 = X[:, fj["ret1"]]
vr1 = X[:, fj["vr1"]]
subsets = {"all": ALL, "movers(ret1>=5&vr1>=2)": (ret1 >= 5) & (vr1 >= 2), "surge(ret1>=10)": ret1 >= 10}
groups = {"pass": rt_pass, "pass&~excl": rt_pass & ~rt_excl, "excl": rt_excl, "neither": ~rt_pass & ~rt_excl,
          "not_pass": ~rt_pass}
rot = {}
for sname, sm in subsets.items():
    rot[sname] = {}
    for gname, gm in groups.items():
        rot[sname][gname] = {t: {"split": by_split(sm & gm, ti), "half": by_half(sm & gm, ti)} for t, ti in TARGETS.items()}
    rot[sname]["_subset_base"] = {t: by_split(sm, ti) for t, ti in TARGETS.items()}
results["rule_of_thumb"] = rot
for sname in subsets:
    for t in ("r_oc", "r_o3", "r_cc", "up15"):
        sb = rot[sname]["_subset_base"][t]
        line = f"[rule-of-thumb {sname} {t}] subset base " + "|".join(f"{sb[k]['day_mean']:+.3f}" if sb[k] else "na" for k in ("train", "valid", "test"))
        for gname in groups:
            sp = rot[sname][gname][t]["split"]
            line += f" ; {gname} " + "|".join(f"{sp[k]['day_mean']:+.3f}(n{sp[k]['n']},t{sp[k]['t']})" if sp[k] else "na" for k in ("train", "valid", "test"))
        log(line)


def paired(ma, mb, ti, sm):
    """같은 날 A군 평균 − B군 평균을 날짜별로 구해 평균·t (두 군이 모두 있는 날만)."""
    y = Y[:, ti]
    out = {}
    for k, spm in (("train", tr_m), ("valid", va_m), ("test", te_m)) + tuple((hh, HALF == hh) for hh in HALVES):
        r = []
        for m in (ma & sm & spm, mb & sm & spm):
            sel = m & ~np.isnan(y)
            cnt = np.bincount(DI[sel], minlength=NDAYS)
            tot = np.bincount(DI[sel], weights=y[sel], minlength=NDAYS)
            r.append((cnt, tot))
        both = (r[0][0] > 0) & (r[1][0] > 0)
        if both.sum() < 5:
            out[k] = None
            continue
        dif = r[0][1][both] / r[0][0][both] - r[1][1][both] / r[1][0][both]
        se = dif.std(ddof=1) / math.sqrt(len(dif))
        out[k] = {"diff": round(float(dif.mean()), 4), "t": round(float(dif.mean() / se), 2), "days": int(both.sum())}
    return out


pair_res = {}
for sname, sm in subsets.items():
    pair_res[sname] = {}
    for pname, (ma, mb) in {"pass_vs_notpass": (rt_pass, ~rt_pass), "excl_vs_rest": (rt_excl, ~rt_excl)}.items():
        pair_res[sname][pname] = {t: paired(ma, mb, ti, sm) for t, ti in TARGETS.items()}
        for t in TARGETS:
            pr = pair_res[sname][pname][t]
            log(f"[paired {sname} {pname} {t}] " + " ".join(f"{k}:{v['diff']:+.3f}(t{v['t']})" if v else f"{k}:na" for k, v in pr.items()))
results["rule_of_thumb_paired"] = pair_res

if os.environ.get("FLOW_SKIP_SEARCH"):
    with open(os.path.join(OUT, "discover_flow_rule_of_thumb.json"), "w", encoding="utf-8") as fp:
        json.dump({k: results[k] for k in ("coverage", "rows", "stocks", "period", "baseline", "rule_of_thumb", "rule_of_thumb_paired")},
                  fp, ensure_ascii=False, indent=1)
    log("saved rule-of-thumb only (search skipped)")
    raise SystemExit(0)

# ---------------------------------------------------------------- 4) 빔 탐색
conds_all = []
for j, name in enumerate(FEATS):
    colv = X[tr_m, j]
    uq = np.unique(colv)
    if len(uq) <= 3:
        for u in uq:
            conds_all.append((j, "==", float(u)))
        continue
    for q in (10, 25, 50, 75, 90):
        e = float(np.percentile(colv, q))
        conds_all.append((j, ">=", e))
        conds_all.append((j, "<=", e))
    if j >= NP and colv.min() < 0 < colv.max():   # 수급 부호 조건: 순매수(>0) / 순매도(<0)
        conds_all.append((j, ">=", 1e-9))
        conds_all.append((j, "<=", -1e-9))
conds_all = list(dict.fromkeys(conds_all))


def mask_of(rule, Xs):
    m = np.ones(len(Xs), bool)
    for j, op, e in rule:
        colv = Xs[:, j]
        m &= (colv >= e) if op == ">=" else (colv <= e) if op == "<=" else (colv == e)
    return m


def fmt_rule(rule):
    return " & ".join(f"{FEATS[j]} {op} {e:.4g}" for j, op, e in rule)


Xtr, Dtr = X[tr_m], DI[tr_m]
Xva, Dva = X[va_m], DI[va_m]
Xte, Dte = X[te_m], DI[te_m]
FEATSETS = {"flow_only": lambda j: j >= NP or FEATS[j] in ("kosdaq", "tv20_log"),
            "price_only": lambda j: j < NP,
            "price+flow": lambda j: True}
search = {}
for fs_name, use in FEATSETS.items():
    conds = [cd for cd in conds_all if use(cd[0])]
    search[fs_name] = {}
    for tname, ti in TARGETS.items():
        ytr, yva, yte = Y[tr_m, ti], Y[va_m, ti], Y[te_m, ti]
        beam = [((), np.ones(len(Xtr), bool))]
        seen = {}
        for depth in range(1, MAX_DEPTH + 1):
            cand = []
            for rule, m in beam:
                used = {j for j, _, _ in rule}
                for cnd in conds:
                    if cnd[0] in used:
                        continue
                    j, op, e = cnd
                    colv = Xtr[:, j]
                    m2 = m & ((colv >= e) if op == ">=" else (colv <= e) if op == "<=" else (colv == e))
                    if m2.sum() < MIN_ROWS:
                        continue
                    key = tuple(sorted(rule + (cnd,)))
                    if key in seen:
                        continue
                    st = stats(m2, ytr, Dtr)
                    if st is None or st["days"] < MIN_DAYS:
                        continue
                    seen[key] = st
                    cand.append((st["lcb"], key, m2))
            if not cand:
                break
            cand.sort(key=lambda x: -x[0])
            beam = [(k, m) for _, k, m in cand[:BEAM]]
            log(f"[{fs_name} {tname}] depth {depth}: candidates={len(cand)} best train lcb={cand[0][0]:.3f} {fmt_rule(cand[0][1])}")
        top = sorted(seen.items(), key=lambda kv: -kv[1]["lcb"])[:100]
        scored = []
        for key, st_tr in top:
            st_va = stats(mask_of(key, Xva), yva, Dva)
            if st_va is None or st_va["days"] < 30:
                continue
            scored.append({"rule": fmt_rule(key), "key": [list(k) for k in key], "train": st_tr, "valid": st_va})
        scored.sort(key=lambda r: -r["valid"]["lcb"])
        final = []
        for r in scored[:5]:
            key = tuple(tuple(k) for k in r["key"])
            r["test"] = stats(mask_of(key, Xte), yte, Dte)      # 시험 구간: 여기서 한 번만
            mfull = mask_of(key, X)
            r["half"] = by_half(mfull, ti)
            r["test_up15_rate"] = round(float(np.nanmean(Y[te_m, 3][mask_of(key, Xte)])), 3) if mask_of(key, Xte).any() else None
            final.append(r)
        search[fs_name][tname] = {"baseline": {k: v for k, v in by_split(ALL, ti).items()}, "final": final,
                                  "valid_ranked": scored[:20]}
        for r in final:
            te = r["test"]
            log(f"[{fs_name} {tname}] {r['rule']}")
            log(f"    train {r['train']['day_mean']:+.3f} n={r['train']['n']} t={r['train']['t']} | valid {r['valid']['day_mean']:+.3f} "
                f"n={r['valid']['n']} t={r['valid']['t']} | TEST {te['day_mean'] if te else float('nan'):+.3f} n={te['n'] if te else 0} "
                f"t={te['t'] if te else 0} per_day={te['per_day'] if te else 0} up15={r['test_up15_rate']}")
            log("    half excess vs base: " + " ".join(f"{hh}:{v['excess']:+.3f}" if v["excess"] is not None else f"{hh}:na" for hh, v in r["half"].items()))
results["search"] = search

with open(os.path.join(OUT, "discover_flow.json"), "w", encoding="utf-8") as fp:
    json.dump(results, fp, ensure_ascii=False, indent=1)
log("saved", os.path.join(OUT, "discover_flow.json"))
