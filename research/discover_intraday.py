"""급등 감시목록 장중 진입·청산 규칙 탐색 (분봉 캐시만 사용, API 호출 없음).

감시목록: study_daily_result.json["watchlist"][D] = D일(거래일)에 볼 종목. 전날(D-1) 장후 확정 조건으로 만든 목록.
분봉 라벨 t는 '그 분의 시작'이다(0900 봉 = 09:00~09:01). 결정 시각 K에서는 t < K 봉만 쓰고 t < K 마지막 봉 종가에 산다.
비용: 왕복 0.45% (슬리피지 0.2% 포함). 진입가 >= 전일종가 x1.29 면 체결 안 됨.
청산: EOD(15:19 봉 종가 = 15:20 시점), TP/SL 격자(같은 봉에서 둘 다 닿으면 손절 먼저, 손절은 시가 갭 반영), 다음날 시가, 다음날 종가.
분할: train < 20260401, valid 20260401~20260630, test >= 20260701 (test는 valid로 고른 최종 후보에만 1회 계산).
"""
import json
import math
import os
import time

import numpy as np

ROOT = r"C:\Users\adult\Desktop\mcp_for_finding_stocks"
MCP = os.path.join(ROOT, "mcp-market-data")
MIN_DIR = os.path.join(MCP, ".cache", "minute")
DAY_DIR = os.path.join(MCP, ".cache", "daily")
WL_PATH = r"C:\Users\adult\AppData\Local\Temp\claude\72015727c612ed8b\a8967a35-fa46-48b5-951c-6717fe63777a\scratchpad\study_daily_result.json"
OUT_DIR = os.path.join(ROOT, "research", "out")
os.makedirs(OUT_DIR, exist_ok=True)
LOG = open(os.path.join(OUT_DIR, "discover_intraday_log.txt"), "w", encoding="utf-8")

COST = 0.45
VALID_FROM, TEST_FROM = "20260401", "20260701"
KS = ["0905", "0910", "0930", "1000", "1100", "1300", "1430"]
TPS, SLS = (3, 5, 8), (2, 3, 5)
EXITS = ["eod"] + [f"tp{a}sl{b}" for a in TPS for b in SLS] + ["nopen", "nclose"]
MIN_N = 50


def log(*a):
    s = " ".join(str(x) for x in a)
    print(s, flush=True)
    LOG.write(s + "\n")
    LOG.flush()


def tmin(t):
    return (int(t[:2]) - 9) * 60 + int(t[2:])


wl = json.load(open(WL_PATH, encoding="utf-8"))["watchlist"]
idx_close = {}
for name, c in (("KOSPI", "0001"), ("KOSDAQ", "1001")):
    bb = json.load(open(os.path.join(DAY_DIR, f"index_{c}.json"), encoding="utf-8"))["bars"]
    idx_close[name] = {b["date"]: b["close"] for b in bb}
idx_dates = sorted(idx_close["KOSDAQ"])


def idx_prev_ret(name, date):
    i = idx_dates.index(date) if date in idx_close[name] else None
    if not i or i < 2:
        return np.nan
    d1, d2 = idx_dates[i - 1], idx_dates[i - 2]
    a, b = idx_close[name].get(d1), idx_close[name].get(d2)
    return (a / b - 1) * 100 if a and b else np.nan


DAILY = {}


def daily(code):
    if code not in DAILY:
        try:
            bars = json.load(open(os.path.join(DAY_DIR, f"stock_{code}.json"), encoding="utf-8"))["bars"]
            DAILY[code] = ([b for b in bars if b.get("close") and b.get("open")], None)
        except (OSError, ValueError):
            DAILY[code] = (None, None)
        if DAILY[code][0]:
            DAILY[code] = (DAILY[code][0], {b["date"]: i for i, b in enumerate(DAILY[code][0])})
    return DAILY[code]


PRIOR_F = ["p_ret1", "p_clpos", "p_upsh", "p_body", "p_volr", "p_days_surge", "p_surge_size", "p_ret5", "p_ret20",
           "p_atr", "p_dist52h", "p_ma20dev", "p_logtv", "wl_size", "kospi_prev", "kosdaq_prev"]
INTRA_F = ["gap", "ret_open", "day_ret", "r5", "r15", "r30", "rpos", "dd_high", "up_low", "cumvol_r", "vol_acc",
           "vwap_dev", "n_newhigh", "dist_lim", "min_since_high", "max_up_open", "first5", "vol1m"]
FEATS = PRIOR_F + INTRA_F


def prior_features(bars, di, date, n_wl):
    c = np.array([b["close"] for b in bars[:di]], float)
    h = np.array([b["high"] for b in bars[:di]], float)
    l = np.array([b["low"] for b in bars[:di]], float)
    o = np.array([b["open"] for b in bars[:di]], float)
    v = np.array([float(b.get("volume") or 0) for b in bars[:di]], float)
    r1 = np.r_[np.nan, c[1:] / c[:-1] - 1] * 100
    last = di - 1
    rng = h[last] - l[last]
    av20 = v[last - 20:last].mean()
    win = r1[last - 19:last + 1]
    surge_idx = [j for j in range(last, last - 20, -1) if r1[j] >= 15]
    tr = np.maximum(h[1:], c[:-1]) - np.minimum(l[1:], c[:-1])
    atr = tr[-14:].mean() / c[last] * 100
    tv20 = (c[last - 19:last + 1] * v[last - 19:last + 1]).mean()
    return {
        "p_ret1": r1[last], "p_clpos": (c[last] - l[last]) / rng if rng > 0 else np.nan,
        "p_upsh": (h[last] - max(o[last], c[last])) / c[last - 1] * 100, "p_body": (c[last] / o[last] - 1) * 100,
        "p_volr": v[last] / av20 if av20 > 0 else np.nan,
        "p_days_surge": (last - surge_idx[0]) if surge_idx else np.nan, "p_surge_size": np.nanmax(win),
        "p_ret5": (c[last] / c[last - 5] - 1) * 100, "p_ret20": (c[last] / c[last - 20] - 1) * 100, "p_atr": atr,
        "p_dist52h": (c[last] / h[max(0, last - 249):last + 1].max() - 1) * 100,
        "p_ma20dev": (c[last] / c[last - 19:last + 1].mean() - 1) * 100, "p_logtv": math.log10(tv20) if tv20 > 0 else np.nan,
        "wl_size": n_wl, "kospi_prev": idx_prev_ret("KOSPI", date), "kosdaq_prev": idx_prev_ret("KOSDAQ", date),
    }, v[last - 20:last + 0].mean() if False else v[last - 19:last + 1].mean()


# ---------------------------------------------------------------- build dataset
t0 = time.time()
rows = {k: [] for k in KS}      # per K: (date, code, feats..., exits...)
cov = {"wl_pairs": 0, "no_daily": 0, "no_minute": 0, "bad_minute": 0, "used": 0}
nofill = {k: 0 for k in KS}
for date in sorted(wl):
    codes = wl[date]
    for code in codes:
        cov["wl_pairs"] += 1
        bars, pos = daily(code)
        if not bars or date not in pos or pos[date] < 260:
            if not bars or date not in pos or pos[date] < 25:
                cov["no_daily"] += 1
                continue
        di = pos[date]
        p = os.path.join(MIN_DIR, f"{code}_{date}.json")
        if not os.path.exists(p):
            cov["no_minute"] += 1
            continue
        m = json.load(open(p, encoding="utf-8"))
        m = [b for b in m if "0900" <= b["t"] <= "1519"]
        if len(m) < 200 or m[0]["t"] > "0905":
            cov["bad_minute"] += 1
            continue
        cov["used"] += 1
        pf, avgv20 = prior_features(bars, di, date, len(codes))
        pc = bars[di - 1]["close"]
        tm = np.array([tmin(b["t"]) for b in m])
        O = np.array([b["open"] for b in m], float)
        H = np.array([b["high"] for b in m], float)
        L = np.array([b["low"] for b in m], float)
        C = np.array([b["close"] for b in m], float)
        V = np.array([b["volume"] for b in m], float)
        eod = C[-1]
        nb = bars[di + 1] if di + 1 < len(bars) else None
        day_open = O[0]
        runmax = np.maximum.accumulate(H)
        newhigh = np.r_[0, (H[1:] > runmax[:-1]).astype(int)]
        typ = (H + L + C) / 3
        for K in KS:
            kk = tmin(K)
            n = int(np.searchsorted(tm, kk))      # bars with t < K
            if n < 3 or n >= len(m) - 1:
                continue
            px = C[n - 1]
            if px >= pc * 1.29:
                nofill[K] += 1
                continue
            hi, lo = H[:n].max(), L[:n].min()

            def ref(mins):
                j = int(np.searchsorted(tm, kk - mins)) - 1
                return C[j] if j >= 0 else day_open
            cumv = V[:n].sum()
            el = max(1, kk)
            l5 = V[max(0, int(np.searchsorted(tm, kk - 5))):n].sum()
            vw = (typ[:n] * V[:n]).sum() / cumv if cumv > 0 else np.nan
            j5 = int(np.searchsorted(tm, 5)) - 1
            lr = np.diff(np.log(C[:n]))
            f = dict(pf)
            f.update({
                "gap": (day_open / pc - 1) * 100, "ret_open": (px / day_open - 1) * 100, "day_ret": (px / pc - 1) * 100,
                "r5": (px / ref(5) - 1) * 100, "r15": (px / ref(15) - 1) * 100, "r30": (px / ref(30) - 1) * 100,
                "rpos": (px - lo) / (hi - lo) if hi > lo else 0.5, "dd_high": (px / hi - 1) * 100,
                "up_low": (px / lo - 1) * 100, "cumvol_r": cumv / avgv20 if avgv20 > 0 else np.nan,
                "vol_acc": (l5 / 5) / (cumv / el) if cumv > 0 else np.nan,
                "vwap_dev": (px / vw - 1) * 100 if vw == vw else np.nan, "n_newhigh": newhigh[:n].sum(),
                "dist_lim": (pc * 1.3 / px - 1) * 100, "min_since_high": kk - tm[int(np.argmax(H[:n]))],
                "max_up_open": (hi / day_open - 1) * 100,
                "first5": (C[min(j5, n - 1)] / day_open - 1) * 100 if j5 >= 0 else 0.0,
                "vol1m": lr.std() * 100 if len(lr) > 2 else np.nan,
            })
            ex = [(eod / px - 1) * 100]
            Ha, La, Oa = H[n:], L[n:], O[n:]
            for tp in TPS:
                for sl in SLS:
                    tpp, slp = px * (1 + tp / 100), px * (1 - sl / 100)
                    hit_s = La <= slp
                    hit_t = Ha >= tpp
                    i_s = int(np.argmax(hit_s)) if hit_s.any() else 10 ** 9
                    i_t = int(np.argmax(hit_t)) if hit_t.any() else 10 ** 9
                    if i_s == 10 ** 9 and i_t == 10 ** 9:
                        xp = eod
                    elif i_s <= i_t:
                        xp = min(slp, Oa[i_s])
                    else:
                        xp = max(tpp, Oa[i_t]) if i_t > 0 else tpp
                        xp = tpp if i_t == 0 else xp
                    ex.append((xp / px - 1) * 100)
            ex.append((nb["open"] / px - 1) * 100 if nb else np.nan)
            ex.append((nb["close"] / px - 1) * 100 if nb else np.nan)
            rows[K].append((date, code, [f[x] for x in FEATS], ex))
    if cov["used"] and date[-2:] in ("01", "15"):
        pass
log("coverage", cov, "nofill(>=+29%)", nofill, f"{time.time() - t0:.0f}s")

# ---------------------------------------------------------------- helpers
def split_of(dates):
    return np.where(dates < VALID_FROM, 0, np.where(dates < TEST_FROM, 1, 2))


def stats(y, dates):
    """after-cost y. t = 일별 평균의 t (같은 날 종목끼리 상관 반영)"""
    y = np.asarray(y, float)
    if len(y) == 0:
        return None
    ud, inv = np.unique(dates, return_inverse=True)
    dm = np.bincount(inv, weights=y) / np.bincount(inv)
    t = dm.mean() / (dm.std() / math.sqrt(len(dm))) if len(dm) > 2 and dm.std() > 0 else 0.0
    return {"n": int(len(y)), "avg": round(float(y.mean()), 2), "med": round(float(np.median(y)), 2),
            "win": round(float((y > 0).mean() * 100), 1), "t": round(float(t), 2), "days": int(len(ud))}


DATA = {}
for K in KS:
    r = rows[K]
    D = np.array([x[0] for x in r])
    X = np.array([x[2] for x in r], float)
    Y = np.array([x[3] for x in r], float)
    DATA[K] = (D, np.array([x[1] for x in r]), X, Y, split_of(D))

split_days = {}
for K in KS[:1]:
    D, _, _, _, S = DATA[K]
    for s in range(3):
        split_days[s] = len(np.unique(D[S == s]))
log("trading days per split (with usable watchlist rows @0905):", split_days)

# ---------------------------------------------------------------- baselines
log("\n=== BASELINE (모든 감시목록 종목을 K시각에 매수, after-cost %) ===")
base = {}
for K in KS:
    D, _, X, Y, S = DATA[K]
    for j, e in enumerate(EXITS):
        out = {}
        for s, nm in ((0, "train"), (1, "valid"), (2, "test")):
            msk = (S == s) & np.isfinite(Y[:, j])
            out[nm] = stats(Y[msk, j] - COST, D[msk])
        base[f"{K}/{e}"] = out
        if e in ("eod", "tp5sl3", "tp8sl5", "nopen", "nclose"):
            log(f"{K}/{e:8s} " + " | ".join(f"{nm} n={o['n']} avg={o['avg']} t={o['t']} win={o['win']}"
                                            for nm, o in out.items()))

# ---------------------------------------------------------------- beam search
QS = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]
BEAM, DEPTH, Z, TRAIN_MIN = 25, 3, 2.0, 100


def build_conds(X, S):
    tr = X[S == 0]
    conds, desc = [], []
    for fi, fn in enumerate(FEATS):
        col = tr[:, fi]
        col = col[np.isfinite(col)]
        if len(col) < 100:
            continue
        for q in QS:
            thr = float(np.quantile(col, q))
            for op in (">=", "<="):
                c = X[:, fi] >= thr if op == ">=" else X[:, fi] <= thr
                c &= np.isfinite(X[:, fi])
                key = (fn, op, round(thr, 4))
                if key in desc:
                    continue
                conds.append(c)
                desc.append(key)
    return np.array(conds), desc


def beam(Cb, y, sign):
    """Cb: [nc, N] bool on train-valid rows, y: train target (after-cost for long, -raw-cost for short)."""
    Cf = Cb.astype(np.float32)
    y = y.astype(np.float64)
    seen = {}
    frontier = [((), np.ones(len(y), bool))]
    for depth in range(DEPTH):
        cand = []
        for conds, m in frontier:
            mf = m.astype(np.float64)
            n = Cf @ mf
            s = Cf @ (mf * y)
            ss = Cf @ (mf * y * y)
            with np.errstate(invalid="ignore", divide="ignore"):
                mu = s / n
                sd = np.sqrt(np.maximum(ss / n - mu ** 2, 0))
                lcb = mu - Z * sd / np.sqrt(n)
            lcb[n < TRAIN_MIN] = -np.inf
            for ci in np.argsort(-lcb)[:BEAM * 2]:
                if not np.isfinite(lcb[ci]) or ci in conds:
                    continue
                key = tuple(sorted(conds + (int(ci),)))
                if key in seen:
                    continue
                seen[key] = float(lcb[ci])
                cand.append((float(lcb[ci]), key))
        cand.sort(reverse=True)
        frontier = []
        for sc, key in cand[:BEAM]:
            m = np.all(Cb[list(key)], axis=0)
            frontier.append((key, m))
    return sorted(seen.items(), key=lambda kv: -kv[1])


def describe(desc, key):
    return " & ".join(f"{desc[c][0]}{desc[c][1]}{desc[c][2]:g}" for c in key)


results = {"coverage": cov, "nofill": nofill, "split_days": split_days, "baseline": base, "long": [], "short": []}
t1 = time.time()
LONG_CANDS, SHORT_CANDS = [], []
for K in KS:
    D, CODE, X, Y, S = DATA[K]
    Cb_all, desc = build_conds(X, S)
    for j, e in enumerate(EXITS):
        fin = np.isfinite(Y[:, j])
        trm = (S == 0) & fin
        yl = Y[trm, j] - COST
        top = beam(Cb_all[:, trm], yl, 1)[:40]
        for key, lcb in top:
            LONG_CANDS.append((K, j, e, key, lcb, desc))
        if e in ("eod", "nopen", "nclose"):
            ys = -Y[trm, j]                 # 하락 크기 (비용 미적용, 정보용)
            tops = beam(Cb_all[:, trm], ys, -1)[:25]
            for key, lcb in tops:
                SHORT_CANDS.append((K, j, e, key, lcb, desc))
    log(f"beam {K} done {time.time() - t1:.0f}s  long cands={len(LONG_CANDS)}")


def eval_rule(K, j, key, desc, splits, short=False):
    D, CODE, X, Y, S = DATA[K]
    Cb, _ = CB_CACHE[K]
    m = np.all(Cb[list(key)], axis=0) & np.isfinite(Y[:, j])
    out = {}
    for s, nm in splits:
        mm = m & (S == s)
        y = -Y[mm, j] if short else Y[mm, j] - COST
        st = stats(y, D[mm])
        if st:
            st["per_day"] = round(st["n"] / split_days[s], 2)
        out[nm] = st
    return out


CB_CACHE = {K: build_conds(DATA[K][2], DATA[K][4]) for K in KS}

# train+valid 평가 → 선택 → test 1회
log("\n=== LONG: train LCB 상위 → valid 평가 ===")
evald = []
for K, j, e, key, lcb, desc in LONG_CANDS:
    r = eval_rule(K, j, key, desc, ((0, "train"), (1, "valid")))
    if not r["valid"] or r["valid"]["n"] < MIN_N or r["train"]["n"] < MIN_N:
        continue
    evald.append({"K": K, "exit": e, "j": j, "key": key, "rule": describe(desc, key), "train_lcb": round(lcb, 3),
                  "train": r["train"], "valid": r["valid"]})
log("long candidates with n>=50 in train&valid:", len(evald), " of", len(LONG_CANDS))
npos = sum(1 for c in evald if c["valid"]["avg"] > 0)
nsig = sum(1 for c in evald if c["valid"]["avg"] > 0 and c["valid"]["t"] >= 2)
log(f"valid avg>0: {npos} ({npos / max(1, len(evald)) * 100:.0f}%), valid avg>0 & t>=2: {nsig}")
by_train = sorted(evald, key=lambda c: -c["train_lcb"])[:15]
log("-- top 15 by train LCB (valid shown) --")
for c in by_train:
    log(f"[{c['K']}/{c['exit']}] {c['rule']}\n    train {c['train']}\n    valid {c['valid']}")

# 최종 후보: valid avg>0, valid t>=2, train t>=2 → min(train t, valid t) 순, 규칙 중복(같은 K/exit/조건 집합) 제거, 최대 12개
final = [c for c in evald if c["valid"]["avg"] > 0 and c["valid"]["t"] >= 2 and c["train"]["t"] >= 2]
final.sort(key=lambda c: -min(c["train"]["t"], c["valid"]["t"]))
seen_r, fin2 = set(), []
for c in final:
    sig = (c["K"], c["rule"])
    if sig in seen_r:
        continue
    seen_r.add(sig)
    fin2.append(c)
    if len(fin2) >= 12:
        break
log(f"\n=== LONG FINALISTS (valid로 선택, test 1회 계산) : {len(fin2)} ===")
for c in fin2:
    D, CODE, X, Y, S = DATA[c["K"]]
    desc = CB_CACHE[c["K"]][1]
    r = eval_rule(c["K"], c["j"], c["key"], desc, ((2, "test"),))
    c["test"] = r["test"]
    c["base_test"] = base[f"{c['K']}/{c['exit']}"]["test"]
    log(f"[{c['K']}/{c['exit']}] {c['rule']}\n    train {c['train']}\n    valid {c['valid']}\n    test  {c['test']}"
        f"\n    (baseline test avg {c['base_test']['avg'] if c['base_test'] else None})")
results["long"] = [{k: v for k, v in c.items() if k not in ("j", "key")} for c in fin2]
results["long_top_train"] = [{k: v for k, v in c.items() if k not in ("j", "key")} for c in by_train]
results["long_counts"] = {"cands": len(evald), "valid_pos": npos, "valid_sig": nsig}

# ---------------------------------------------------------------- SHORT (avoid) side
log("\n=== AVOID (하락 예측, 비용 미적용 하락폭 = -raw return) ===")
sev = []
for K, j, e, key, lcb, desc in SHORT_CANDS:
    r = eval_rule(K, j, key, desc, ((0, "train"), (1, "valid"), (2, "test")), short=True)
    if any(r[s] is None or r[s]["n"] < MIN_N for s in ("train", "valid", "test")):
        continue
    sev.append({"K": K, "exit": e, "rule": describe(desc, key), "train": r["train"], "valid": r["valid"],
                "test": r["test"], "score": min(r["train"]["t"], r["valid"]["t"])})
sev.sort(key=lambda c: -c["score"])
seen_r, sfin = set(), []
for c in sev:
    if (c["K"], c["rule"]) in seen_r:
        continue
    seen_r.add((c["K"], c["rule"]))
    sfin.append(c)
    if len(sfin) >= 15:
        break
for c in sfin:
    log(f"[{c['K']}/{c['exit']}] {c['rule']}  (값 = 평균 하락폭%)\n    train {c['train']}\n    valid {c['valid']}\n    test  {c['test']}")
results["short"] = sfin

# ---------------------------------------------------------------- univariate: 단일 피처 5분위 (EOD, nclose)
log("\n=== 단일 피처 분위 (K=0930, 1000; exit eod/nclose; after-cost avg by quintile, train | valid | test) ===")
uni = {}
for K in ("0930", "1000"):
    D, CODE, X, Y, S = DATA[K]
    for e in ("eod", "nclose"):
        j = EXITS.index(e)
        for fi, fn in enumerate(FEATS):
            col = X[:, fi]
            ok = np.isfinite(col) & np.isfinite(Y[:, j])
            qs = np.quantile(col[ok & (S == 0)], [0.2, 0.4, 0.6, 0.8])
            b = np.digitize(col, qs)
            line = []
            for s in range(3):
                line.append([round(float((Y[ok & (S == s) & (b == q), j] - COST).mean()), 2)
                             if (ok & (S == s) & (b == q)).sum() >= 20 else None for q in range(5)])
            uni[f"{K}/{e}/{fn}"] = line
            sp = [(l[4] - l[0]) if l[0] is not None and l[4] is not None else None for l in line]
            if all(x is not None for x in sp) and (all(x > 0.5 for x in sp) or all(x < -0.5 for x in sp)):
                log(f"{K}/{e}/{fn:15s} Q1..Q5 train {line[0]} | valid {line[1]} | test {line[2]}")
results["univariate"] = uni
json.dump(results, open(os.path.join(OUT_DIR, "discover_intraday.json"), "w", encoding="utf-8"),
          ensure_ascii=False, default=lambda o: o.item() if hasattr(o, "item") else str(o))
log(f"\ndone {time.time() - t0:.0f}s")
