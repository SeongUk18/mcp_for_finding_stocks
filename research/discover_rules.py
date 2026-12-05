"""
급등·단타 규칙 탐색 (국장, 전 종목 일봉).

규칙을 미리 정하지 않는다. 신호일(D) 종가까지의 지표 30여 개를 만들고, "D+1에 사면 돈이 남는" 조건 조합을
데이터에서 찾는다(빔 탐색, 조건 최대 3개). 찾을 때는 학습 구간만 쓰고, 고를 때는 검증 구간을 쓰고,
마지막에 숨겨 둔 시험 구간에서 한 번만 확인한다.

  학습 2024-03 ~ 2025-06 / 검증 2025-07 ~ 2025-12 / 시험 2026-01 ~ (탐색·선택에 쓰지 않음)

수익 정의 (모두 왕복 비용+슬리피지 0.45% 차감, D+1 시가가 상한가 근처면 체결 불가로 제외)
  r_oc : D+1 시가에 사서 D+1 종가에 판다 (프리장·시초 매수 당일 청산)
  r_o3 : D+1 시가에 사서 D+3 종가에 판다
  r_cc : D 종가에 사서 D+1 종가에 판다 (장후·애프터마켓 매수). D가 상한가 마감(+29% 이상)이면 못 사므로 제외
급등 지표: up15 = D+1 고가가 D 종가 대비 +15% 이상

한계: 지금 상장된 종목만 있다(상장폐지 종목 누락 → 실제보다 좋게 나올 수 있음).
      2026-09-14 이후 일봉 종가는 20:00 애프터마켓 마감 가격이다.
      수급(외인·기관) 이력은 없어 지표에 넣지 못했다.

실행: C:\\Users\\adult\\Desktop\\mcp_for_finding_stocks\\.research-venv\\Scripts\\python.exe research\\discover_rules.py
"""
from __future__ import annotations

import json
import math
import os
import sys
import time

import numpy as np

np.seterr(all="ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "mcp-market-data", ".cache")
OUT = os.path.join(ROOT, "research", "out")
os.makedirs(OUT, exist_ok=True)

COST = 0.45
MIN_TV = 5e8          # 20일 평균 거래대금
MIN_PX = 1000
TRAIN_END, VALID_END = "20250701", "20260101"
MIN_ROWS, MIN_DAYS = 400, 120
BEAM, MAX_DEPTH = 40, 3

t0 = time.time()


def log(*a):
    print(f"[{time.time() - t0:6.0f}s]", *a, flush=True)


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


def rolling(x, n, fn):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        w = np.lib.stride_tricks.sliding_window_view(x, n)
        out[n - 1:] = fn(w, axis=1)
    return out


FEATS = ["ret1", "ret3", "ret5", "ret10", "ret20", "ret60", "gap", "body", "clpos", "upshadow", "range",
         "vr1", "vr3", "vr5", "tv20_log", "px_log", "c_ma5", "c_ma20", "c_ma60", "c_ma120", "ma_align",
         "from52h", "from52l", "atr_pct", "atr_ratio", "rsi14", "surge20", "surge60", "since_surge", "maxret20",
         "upstreak", "rs5", "rs20", "idx_ret1", "idx_c_ma20", "kosdaq"]

rows, labels, dates, codes = [], [], [], []
n_stock = 0
for s in uni:
    try:
        b = load(f"stock_{s['code']}.json")
    except (OSError, ValueError):
        continue
    b = [x for x in b if x.get("close") and x.get("open") and x.get("high") and x.get("low")]
    if len(b) < 130:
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
    feat = np.column_stack([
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
    # 라벨: D+1 진입
    o1 = np.r_[o[1:], np.nan]
    h1 = np.r_[h[1:], np.nan]
    c1 = np.r_[c[1:], np.nan]
    c3 = np.r_[c[3:], np.full(3, np.nan)]
    fill = o1 < c * 1.295
    r_oc = np.where(fill, (c1 / o1 - 1) * 100 - COST, np.nan)
    r_o3 = np.where(fill, (c3 / o1 - 1) * 100 - COST, np.nan)
    # D 종가 매수는 상한가 마감 종목이면 잔량에 막혀 살 수 없다 → 제외
    fill_c = c < pc * 1.29
    r_cc = np.where(fill_c, (c1 / c - 1) * 100 - COST, np.nan)
    up15 = (h1 >= c * 1.15).astype(float)
    lab = np.column_stack([r_oc, r_o3, r_cc, up15])
    ok = (np.arange(n) >= 60) & (np.arange(n) < n - 3) & (tv20 >= MIN_TV) & (c >= MIN_PX)
    ok &= ~np.isnan(feat).any(axis=1) & ~np.isnan(lab[:, :3]).all(axis=1)
    rows.append(feat[ok])
    labels.append(lab[ok])
    dates.append(d[ok])
    codes.append(np.full(ok.sum(), s["code"]))

X = np.vstack(rows)
Y = np.vstack(labels)
D = np.concatenate(dates)
CODE = np.concatenate(codes)
log(f"stocks={n_stock} rows={len(X)} days={len(np.unique(D))} period {min(D)}~{max(D)}")

UD, DI = np.unique(D, return_inverse=True)
NDAYS = len(UD)
tr_m = D < TRAIN_END
va_m = (D >= TRAIN_END) & (D < VALID_END)
te_m = D >= VALID_END
log(f"train={tr_m.sum()} valid={va_m.sum()} test={te_m.sum()}")

# 조건 후보: 학습 구간 분위수(10~90%) 경계로 "≥" / "≤"
conds = []
for j, name in enumerate(FEATS):
    col = X[tr_m, j]
    uniq = np.unique(col)
    if len(uniq) <= 3:
        for u in uniq:
            conds.append((j, "==", float(u)))
        continue
    for q in (10, 25, 50, 75, 90):
        e = float(np.percentile(col, q))
        conds.append((j, ">=", e))
        conds.append((j, "<=", e))
conds = list(dict.fromkeys(conds))
log(f"conditions={len(conds)}")


def mask_of(rule, Xs):
    m = np.ones(len(Xs), bool)
    for j, op, e in rule:
        col = Xs[:, j]
        m &= (col >= e) if op == ">=" else (col <= e) if op == "<=" else (col == e)
    return m


def stats(m, y, d):
    """d는 날짜 정수 인덱스(np.unique의 inverse)다."""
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
    return {"n": n, "days": nd, "mean": float(yy.mean()), "day_mean": float(daym.mean()),
            "lcb": float(daym.mean() - 2 * se), "t": float(daym.mean() / se) if se > 0 else 0.0,
            "win": float((yy > 0).mean() * 100), "per_day": round(n / nd, 1)}


def fmt_rule(rule):
    return " & ".join(f"{FEATS[j]} {op} {e:.3g}" for j, op, e in rule)


Xtr, Dtr = X[tr_m], DI[tr_m]
Xva, Dva = X[va_m], DI[va_m]
Xte, Dte = X[te_m], DI[te_m]
results = {}
TARGETS = {"r_oc": 0, "r_o3": 1, "r_cc": 2}
for tname, ti in TARGETS.items():
    ytr, yva, yte = Y[tr_m, ti], Y[va_m, ti], Y[te_m, ti]
    base = {"train": stats(np.ones(len(ytr), bool), ytr, Dtr), "valid": stats(np.ones(len(yva), bool), yva, Dva),
            "test": stats(np.ones(len(yte), bool), yte, Dte)}
    log(f"[{tname}] baseline train={base['train']['day_mean']:.3f} valid={base['valid']['day_mean']:.3f} test={base['test']['day_mean']:.3f}")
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
                col = Xtr[:, j]
                m2 = m & ((col >= e) if op == ">=" else (col <= e) if op == "<=" else (col == e))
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
        cand.sort(key=lambda x: -x[0])
        beam = [(k, m) for _, k, m in cand[:BEAM]]
        log(f"[{tname}] depth {depth}: candidates={len(cand)} best train lcb={cand[0][0]:.3f} {fmt_rule(cand[0][1])}")
    # 학습 상위 100개 → 검증 구간 성적
    top = sorted(seen.items(), key=lambda kv: -kv[1]["lcb"])[:100]
    scored = []
    for key, st_tr in top:
        st_va = stats(mask_of(key, Xva), yva, Dva)
        if st_va is None or st_va["days"] < 30:
            continue
        scored.append({"rule": fmt_rule(key), "key": [list(k) for k in key], "train": st_tr, "valid": st_va})
    scored.sort(key=lambda r: -r["valid"]["lcb"])
    # 검증으로 고른 상위 5개만 시험 구간에서 확인 (한 번만)
    final = []
    for r in scored[:5]:
        key = tuple(tuple(k) for k in r["key"])
        r["test"] = stats(mask_of(key, Xte), yte, Dte)
        mt = mask_of(key, Xte)
        r["test_up15_rate"] = float(Y[te_m, 3][mt].mean() * 100) if mt.any() else None
        final.append(r)
    base_up15 = float(Y[te_m, 3].mean() * 100)
    results[tname] = {"baseline": base, "base_up15_test": base_up15, "final": final, "valid_ranked": scored[:20]}
    for r in final:
        log(f"[{tname}] {r['rule']}")
        log(f"    train {r['train']['day_mean']:+.2f}% n={r['train']['n']} | valid {r['valid']['day_mean']:+.2f}% n={r['valid']['n']} "
            f"| TEST {r['test']['day_mean'] if r['test'] else float('nan'):+.2f}% n={r['test']['n'] if r['test'] else 0} "
            f"t={r['test']['t'] if r['test'] else 0:.1f} per_day={r['test']['per_day'] if r['test'] else 0} up15={r['test_up15_rate']}")

json.dump({"feats": FEATS, "periods": {"train_end": TRAIN_END, "valid_end": VALID_END}, "results": results},
          open(os.path.join(OUT, "discover_rules.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
log("saved", os.path.join(OUT, "discover_rules.json"))
