"""
주간 연구 — 활성 규칙이 아직 통하는지 전 종목으로 다시 확인하고, 데이터에서 새 규칙을 찾는다 (numpy만, .research-venv).

구간 (최신 일봉 날짜 T 기준, 매주 굴러간다)
  시험 test  = T-6개월 이후 (두 분기 q1/q2로 나눠 둘 다 플러스인지 본다)
  검증 valid = 그 전 6개월
  학습 train = 그 이전 데이터 시작부터
수익 라벨은 features.py 그대로 (D+1 시가 진입, 비용 0.45% 차감, D+1 시가 상한가 근처면 체결 불가):
  r_oc = D+1 시가→D+1 종가(1일), r_o3 = →D+3 종가(3일), r_o5 = →D+5 종가(5일)
통계: 날짜 군집(같은 날 거래를 하루 평균으로 묶은 뒤 날짜 평균)으로 t·하한(lcb = 평균 - 2·표준오차)을 낸다.

(a) 활성 규칙 건강검진 — kr-active.json의 builtin(dip, buyback)과 rules(발견 규칙)
    dip: 신호일 ret5<=-8 & c_ma60>=0 → 다음 거래일 종가-0.5ATR 지정가(시가가 더 낮으면 시가 체결),
         손절 1.5ATR·목표 3ATR(진입가 기준)·최대 5거래일, 같은 봉에서 손절·목표가 다 닿으면 손절로 본다,
         종목당 포지션 하나(청산 다음 날부터 새 신호). ATR은 features.py의 단순이동평균 TR(14)이라
         MCP 백테스트 엔진(services/backtest.py·indicators.py)의 ATR과 조금 다를 수 있다.
         기준선은 같은 진입·청산을 모든 거래 가능 종목-일에 적용한 것(겹침 허용).
    buyback: DART 목록에서 정정 아닌 '자기주식취득결정'(신탁 제외) → 접수일 이하 마지막 거래일 D의 종가가
         20일선 대비 max_c_ma20 이하 → D+1 시가 진입, max_hold_days(3) → r_o3. (라이브 스캔 services/events.py와 같은 정의:
         장전 공시도 접수일 다음 거래일 진입으로 본다. 공시 연구(d)는 접수 시각을 따로 쓴다.)
    rules: 조건 일치 → D+1 시가, exit.max_hold_days(1/3/5) → r_oc/r_o3/r_o5
    전체·최근 6개월·3개월·4주 구간별 평균(거래당)·n·t·승률과 같은 구간 기준선(모든 거래 가능 종목, 같은 청산).
    degraded: 최근 6개월 평균<0 & n>=30, 또는 최근 3개월 평균<-0.5 & n>=20.
(b) 일봉 지표 규칙 탐색 — discover_rules.py의 빔 탐색(깊이 3, 학습 분위수 10/25/50/75/90 경계, 학습 lcb로 선택)
    → 학습 lcb>0 상위 500 → 검증 통과(평균>0, t>=1.5) 중 검증 lcb 상위 100개만 시험 구간 평가.
    통과(PASS) = 학습 lcb>0 · 검증 평균>0 & t>=1.5 · 시험 평균>0 & t>=2 & n>=50 & 시험 거래일>=20
                 · 시험 두 분기 모두 평균>0 · 시험 기준선 대비 +0.3%p 이상. (평균은 날짜 군집 평균)
(c) 수급 연구 갱신 — discover_flow.py의 수급 지표(.cache/investor)로 같은 구간·같은 기준. 요약 + 통과 규칙만.
(d) 공시 연구 갱신 — disclosure_study.py의 이벤트 정의(KIND 시각/접수번호 순위 추정)·범주로 같은 구간·같은 기준
    (이벤트는 n_test>=30 허용). 피해야 할 공시 유형(다음 날 시가→종가가 유의하게 음수) 목록.

한계: 지금 상장된 종목만 있다(상장폐지 누락 → 실제보다 좋게 나올 수 있음). 매주 겹치는 구간으로 여러 후보를
      시험하므로(다중 검정) 시험 평가 후보 수를 같이 보고한다.

출력: stock-reports/retro/research/weekly-YYYY-MM-DD.json / .md 와 latest.json / latest.md
실행: .research-venv\\Scripts\\python.exe research\\weekly_research.py
"""
from __future__ import annotations

import gc
import glob
import json
import math
import os
import re
import shutil
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import features as F  # noqa: E402

np.seterr(all="ignore")

FEATS, FEAT_DESC = F.FEATS, F.FEAT_DESC
FJ = {f: i for i, f in enumerate(FEATS)}
CACHE = F.CACHE
DART = os.path.join(CACHE, "dart")
OUT_DIR = os.path.join(F.REPORTS, "retro", "research")
RUN_DATE = os.environ.get("WEEKLY_RUN_DATE") or date.today().isoformat()
TARGETS = ["r_oc", "r_o3", "r_o5"]
HOLD = {"r_oc": 1, "r_o3": 3, "r_o5": 5}
TARGET_OF_HOLD = {1: "r_oc", 3: "r_o3", 5: "r_o5"}
BEAM, MAX_DEPTH = 40, 3
MIN_ROWS, MIN_DAYS = 400, 120
TOP_TRAIN, SHORTLIST = 500, 100
PASS = {"valid_t": 1.5, "test_t": 2.0, "test_n": 50, "test_days": 20, "excess": 0.3}
FLOW_DEPTH = int(os.environ.get("WEEKLY_FLOW_DEPTH", "2"))

t0 = time.time()


def log(*a):
    print(f"[{time.time() - t0:6.0f}s]", *a, flush=True)


def r4(x):
    return None if x is None or (isinstance(x, float) and not math.isfinite(x)) else round(float(x), 4)


def months_before(yyyymmdd: str, k: int) -> str:
    y, m, d = int(yyyymmdd[:4]), int(yyyymmdd[4:6]), int(yyyymmdd[6:])
    m -= k
    while m <= 0:
        m += 12
        y -= 1
    for dd in range(d, 0, -1):
        try:
            return date(y, m, dd).strftime("%Y%m%d")
        except ValueError:
            continue
    return f"{y}{m:02d}01"


def stats(m, y, di, nd):
    """m: 행 마스크, y: 수익(%), di: 날짜 정수 인덱스. 날짜 군집 평균·t·lcb와 거래당 평균·승률."""
    sel = m & ~np.isnan(y)
    n = int(sel.sum())
    if n == 0:
        return None
    yy = y[sel].astype(np.float64)
    dd = di[sel]
    cnt = np.bincount(dd, minlength=nd)
    tot = np.bincount(dd, weights=yy, minlength=nd)
    has = cnt > 0
    daym = tot[has] / cnt[has]
    ndays = int(has.sum())
    se = daym.std(ddof=1) / math.sqrt(ndays) if ndays > 2 else float("inf")
    dm = float(daym.mean())
    return {"n": n, "days": ndays, "mean": r4(yy.mean()), "day_mean": r4(dm),
            "lcb": r4(dm - 2 * se) if math.isfinite(se) else None,
            "t": r4(dm / se) if (math.isfinite(se) and se > 0) else 0.0,
            "win": r4((yy > 0).mean() * 100)}


def lcb_of(st):
    return -1e9 if (st is None or st["lcb"] is None) else st["lcb"]


def rnd(e: float) -> float:
    if e == 0 or not math.isfinite(e):
        return float(e)
    return float(f"{e:.3g}")


# ============================================================ 1) 데이터 적재
def load_dart_lists():
    disc = {}
    for p in sorted(glob.glob(os.path.join(DART, "list_*.json"))):
        try:
            for r in json.load(open(p, encoding="utf-8"))["rows"]:
                disc[r["rcept_no"]] = r
        except (OSError, ValueError) as e:
            log("dart list read fail", p, e)
    return disc


def is_correction(nm: str) -> bool:
    s = re.sub(r"\s+", "", nm or "")
    return bool(re.match(r"^\[(기재정정|첨부정정|첨부추가|정정|변경등록)\]", s))


def is_direct_buyback(nm: str) -> bool:
    s = re.sub(r"\s+", "", nm or "")
    return "자기주식취득결정" in s and "신탁" not in s and not is_correction(nm)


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


def rsum(x, n):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        out[n - 1:] = np.lib.stride_tricks.sliding_window_view(x, n).sum(axis=1)
    return out


def streak(x):
    out = np.full(len(x), np.nan)
    prev = 0.0
    for i, v in enumerate(x):
        if np.isnan(v):
            prev = 0.0
            continue
        prev = (prev + 1 if prev > 0 else 1) if v > 0 else (prev - 1 if prev < 0 else -1) if v < 0 else 0
        out[i] = prev
    return out


FLOW_FEATS = ["f_v", "i_v", "p_v", "fi_v", "f_a20", "i_a20", "p_a20",
              "f3", "f5", "f10", "i3", "i5", "i10", "p3", "p5", "fi3", "fi5",
              "f_str", "i_str", "both_buy", "fi_buy_p_sell", "ind_only", "ind_only2",
              "pens_v", "ivtr_v", "pef_v", "scrt_v", "etc_v", "pens3", "ivtr3",
              "rt_pass", "rt_excl"]
FLOW_DESC = {"f_v": "외인 순매수/당일 거래량", "i_v": "기관 순매수/당일 거래량", "p_v": "개인 순매수/당일 거래량",
             "fi_v": "외인+기관 순매수/당일 거래량", "f_a20": "외인 순매수/20일 평균 거래량", "i_a20": "기관 순매수/20일 평균 거래량",
             "p_a20": "개인 순매수/20일 평균 거래량", "f3": "외인 3일 순매수/20일 평균 거래량", "f5": "외인 5일 순매수/20일 평균",
             "f10": "외인 10일 순매수/20일 평균", "i3": "기관 3일 순매수/20일 평균", "i5": "기관 5일 순매수/20일 평균",
             "i10": "기관 10일 순매수/20일 평균", "p3": "개인 3일 순매수/20일 평균", "p5": "개인 5일 순매수/20일 평균",
             "fi3": "외인+기관 3일 순매수/20일 평균", "fi5": "외인+기관 5일 순매수/20일 평균", "f_str": "외인 연속 순매수(+)/순매도(-) 일수",
             "i_str": "기관 연속 순매수(+)/순매도(-) 일수", "both_buy": "외인·기관 동시 순매수 1/0",
             "fi_buy_p_sell": "외인·기관 순매수 & 개인 순매도 1/0", "ind_only": "개인만 순매수 1/0", "ind_only2": "이틀 연속 개인만 순매수 1/0",
             "pens_v": "연기금 순매수/거래량", "ivtr_v": "투신 순매수/거래량", "pef_v": "사모 순매수/거래량", "scrt_v": "금융투자 순매수/거래량",
             "etc_v": "기타법인 순매수/거래량", "pens3": "연기금 3일 순매수/20일 평균", "ivtr3": "투신 3일 순매수/20일 평균",
             "rt_pass": "외인 또는 기관 2일+ 연속 순매수 1/0", "rt_excl": "개인만 순매수(설거지) 1/0"}


def flow_block(code, d, v):
    """discover_flow.py의 수급 지표(행=일봉 날짜). 파일이 없으면 None."""
    try:
        fdoc = json.load(open(os.path.join(CACHE, "investor", f"{code}.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    fr = fdoc.get("rows") or []
    last = fr[-1]["stck_bsop_date"] if fr else None
    if len(fr) < 30:
        return None, last
    n = len(d)
    pos = {dd: i for i, dd in enumerate(d)}
    fi_idx = np.array([pos.get(r["stck_bsop_date"], -1) for r in fr])
    okf = fi_idx >= 0

    def col(k):
        a = np.full(n, np.nan)
        a[fi_idx[okf]] = num(fr, k)[okf]
        return a

    Fq, Iq, Pq = col("frgn_ntby_qty"), col("orgn_ntby_qty"), col("prsn_ntby_qty")
    PEN, IVT, PEF, SCR, ETC = (col("fund_ntby_qty"), col("ivtr_ntby_qty"), col("pe_fund_ntby_vol"),
                               col("scrt_ntby_qty"), col("etc_ntby_qty"))
    VF = col("acml_vol")
    vv = np.where(VF > 0, VF, np.nan)
    v20 = F.sma(v, 20)
    v20s = np.where(v20 > 0, v20, np.nan)
    Fp, Ip, Pp = np.r_[np.nan, Fq[:-1]], np.r_[np.nan, Iq[:-1]], np.r_[np.nan, Pq[:-1]]
    fstr, istr = streak(Fq), streak(Iq)
    ind_only = ((Fq < 0) & (Iq < 0) & (Pq > 0)).astype(float)
    ind_only_p = ((Fp < 0) & (Ip < 0) & (Pp > 0)).astype(float)
    nanm = np.isnan(Fq) | np.isnan(Iq) | np.isnan(Pq)
    ff = np.column_stack([
        Fq / vv, Iq / vv, Pq / vv, (Fq + Iq) / vv, Fq / v20s, Iq / v20s, Pq / v20s,
        rsum(Fq, 3) / v20s, rsum(Fq, 5) / v20s, rsum(Fq, 10) / v20s,
        rsum(Iq, 3) / v20s, rsum(Iq, 5) / v20s, rsum(Iq, 10) / v20s,
        rsum(Pq, 3) / v20s, rsum(Pq, 5) / v20s, rsum(Fq + Iq, 3) / v20s, rsum(Fq + Iq, 5) / v20s,
        fstr, istr,
        ((Fq > 0) & (Iq > 0)).astype(float), ((Fq > 0) & (Iq > 0) & (Pq < 0)).astype(float),
        ind_only, ind_only * ind_only_p,
        PEN / vv, IVT / vv, PEF / vv, SCR / vv, ETC / vv, rsum(PEN, 3) / v20s, rsum(IVT, 3) / v20s,
        ((fstr >= 2) | (istr >= 2)).astype(float), ind_only,
    ])
    ff[nanm] = np.nan
    return ff.astype(np.float32), last


def sim_limit(o, h, lo, c, atr, entry_atr=0.5, stop_atr=1.5, tgt_atr=3.0, hold=5):
    """모든 신호일 i에 대해 지정가 진입 시뮬레이션. 반환: 수익(%, 비용 차감, 미체결·미완결 NaN), 청산 인덱스."""
    n = len(c)
    ret = np.full(n, np.nan)
    ex = np.full(n, -1)
    m = n - hold          # i+hold <= n-1 → 진입일 e=i+1에서 hold일 다 볼 수 있는 신호
    if m <= 0:
        return ret, ex
    i = np.arange(m)
    e = i + 1
    a = atr[i]
    L = c[i] - entry_atr * a
    fill = (lo[e] <= L) & np.isfinite(a) & (a > 0)
    p = np.minimum(o[e], L)
    s, t = p - stop_atr * a, p + tgt_atr * a
    out = np.full(m, np.nan)
    exi = np.full(m, -1)
    done = ~fill
    hs = ~done & (lo[e] <= s)
    out[hs], exi[hs] = s[hs], e[hs]
    done |= hs
    ht = ~done & (h[e] >= t)
    out[ht], exi[ht] = t[ht], e[ht]
    done |= ht
    for k in range(1, hold):
        dd = e + k
        for cond, px in ((o[dd] <= s, o[dd]), (lo[dd] <= s, s), (o[dd] >= t, o[dd]), (h[dd] >= t, t)):
            hit = ~done & cond
            out[hit], exi[hit] = px[hit], dd[hit]
            done |= hit
    rest = ~done
    last = e + hold - 1
    out[rest], exi[rest] = c[last][rest], last[rest]
    ret[:m] = np.where(fill, (out / p - 1) * 100 - F.COST, np.nan)
    ex[:m] = np.where(fill, exi, -1)
    return ret, ex


def build(rules_doc, disc):
    idx = F.load_index()
    uni = F.load_universe()
    dip_spec = {"ret5_max": -8.0, "c_ma60_min": 0.0}
    bb_cfg = rules_doc.get("builtin", {}).get("buyback", {})
    bb_max = float(bb_cfg.get("max_c_ma20", -2.6))
    # 종목 → 직접 자사주 취득 접수일
    bb_dates = defaultdict(set)
    for r in disc.values():
        if r.get("stock_code") and is_direct_buyback(r.get("report_nm")):
            bb_dates[r["stock_code"]].add(r["rcept_no"][:8])

    Xs, Ys, Ds, Cs, FLs, DIPB, BB = [], [], [], [], [], [], []
    dip_trades = []      # (signal_date, ret)
    stock_px = {}        # 공시 연구용 일봉 배열
    flow_last, n_stock, n_flow = [], 0, 0
    bar_last = []
    for s in uni:
        code = s["code"]
        try:
            bars = F.load_bars(f"stock_{code}.json")
        except (OSError, ValueError):
            continue
        b = [x for x in bars if x.get("close") and x.get("open") and x.get("high") and x.get("low")]
        if b:
            bar_last.append(b[-1]["date"])
        if len(b) >= 80:
            stock_px[code] = (np.array([x["date"] for x in b]), np.array([x["open"] for x in b], float),
                              np.array([x["high"] for x in b], float), np.array([x["low"] for x in b], float),
                              np.array([x["close"] for x in b], float), np.array([float(x.get("volume") or 0) for x in b]))
        a = F.stock_arrays(bars, s["market"], idx)
        if a is None:
            continue
        n_stock += 1
        lab = F.labels(a)
        n = len(a["c"])
        X = a["X"]
        keep = (np.arange(n) >= 60) & F.tradable(a)
        # dip
        dret, dex = sim_limit(a["o"], a["h"], a["l"], a["c"], a["atr14"])
        sig = keep & (X[:, FJ["ret5"]] <= dip_spec["ret5_max"]) & (X[:, FJ["c_ma60"]] >= dip_spec["c_ma60_min"])
        nxt = 0
        for i in np.where(sig)[0]:
            if i < nxt or np.isnan(dret[i]):
                continue
            dip_trades.append((a["date"][i], float(dret[i])))
            nxt = dex[i] + 1
        # buyback: 접수일 이하 마지막 거래일 D
        bb = np.zeros(n, bool)
        for rd in bb_dates.get(code, ()):
            k = int(np.searchsorted(a["date"], rd, side="right")) - 1
            if k >= 0:
                bb[k] = True
        bb &= X[:, FJ["c_ma20"]] <= bb_max
        # 수급
        fl, flast = flow_block(code, a["date"], a["v"])
        if flast:
            flow_last.append(flast)
        if fl is None:
            fl = np.full((n, len(FLOW_FEATS)), np.nan, np.float32)
        else:
            n_flow += 1
        Xs.append(X[keep].astype(np.float32))
        Ys.append(np.column_stack([lab[t][keep] for t in TARGETS]).astype(np.float32))
        Ds.append(a["date"][keep])
        Cs.append(np.full(int(keep.sum()), code))
        FLs.append(fl[keep])
        DIPB.append(dret[keep].astype(np.float32))
        BB.append(bb[keep])
    X = np.vstack(Xs); del Xs
    Y = np.vstack(Ys); del Ys
    D = np.concatenate(Ds); del Ds
    CODE = np.concatenate(Cs); del Cs
    FL = np.vstack(FLs); del FLs
    DIPB = np.concatenate(DIPB)
    BB = np.concatenate(BB)
    gc.collect()
    cov = {"stocks_universe": len(uni), "stocks_with_features": n_stock, "rows_tradable": int(len(X)),
           "daily_last_date_mode": max(set(bar_last), key=bar_last.count) if bar_last else None,
           "daily_first_row": str(np.unique(D)[0]), "daily_last_row": str(np.unique(D)[-1]),
           "investor_files_used": n_flow,
           "investor_last_date_max": max(flow_last) if flow_last else None,
           "investor_last_date_mode": max(set(flow_last), key=flow_last.count) if flow_last else None,
           "investor_files_stale": int(sum(1 for x in flow_last if x < (max(flow_last) if flow_last else "")))}
    return {"X": X, "Y": Y, "D": D, "CODE": CODE, "FL": FL, "DIPB": DIPB, "BB": BB,
            "dip_trades": dip_trades, "stock_px": stock_px, "idx": idx, "cov": cov, "uni": uni, "bb_max": bb_max}


# ============================================================ 2) 구간
def make_splits(T: str):
    test_start = months_before(T, 6)
    valid_start = months_before(T, 12)
    mid = months_before(T, 3)
    w4 = (datetime.strptime(T, "%Y%m%d") - timedelta(days=28)).strftime("%Y%m%d")
    return {"T": T, "train_end": valid_start, "valid_start": valid_start, "test_start": test_start,
            "test_q2_start": mid, "last_3m_start": mid, "last_4w_start": w4}


def period_masks(D, sp):
    return {"full": np.ones(len(D), bool), "last_6m": D >= sp["test_start"], "last_3m": D >= sp["last_3m_start"],
            "last_4w": D >= sp["last_4w_start"]}


# ============================================================ (a) 건강검진
def verdict(per):
    s6, s3 = per.get("last_6m", {}).get("rule"), per.get("last_3m", {}).get("rule")
    why = []
    if s6 and s6["n"] >= 30 and s6["mean"] < 0:
        why.append(f"최근 6개월 평균 {s6['mean']:+.2f}% (n={s6['n']})")
    if s3 and s3["n"] >= 20 and s3["mean"] < -0.5:
        why.append(f"최근 3개월 평균 {s3['mean']:+.2f}% (n={s3['n']})")
    if why:
        return "degraded", why
    if not s6 or s6["n"] < 30:
        return "insufficient", [f"최근 6개월 거래 {s6['n'] if s6 else 0}건 (<30) — 판단 보류"]
    return "keep", why


def health(data, rules_doc, sp, nd, DI):
    D, Y, X = data["D"], data["Y"], data["X"]
    PM = period_masks(D, sp)
    out = {}
    # dip
    tr = data["dip_trades"]
    dd = np.array([x[0] for x in tr]) if tr else np.array([], dtype="<U8")
    yy = np.array([x[1] for x in tr], float)
    ud = {d: i for i, d in enumerate(np.unique(D))}
    ddi = np.array([ud.get(d, 0) for d in dd], int)
    per = {}
    for pn, pm in PM.items():
        lo = {"full": "0", "last_6m": sp["test_start"], "last_3m": sp["last_3m_start"], "last_4w": sp["last_4w_start"]}[pn]
        rm = dd >= lo
        rs = stats(rm, yy, ddi, nd) if len(yy) else None
        bs = stats(pm, data["DIPB"], DI, nd)
        per[pn] = {"rule": rs, "baseline": bs,
                   "excess_mean": r4(rs["mean"] - bs["mean"]) if (rs and bs) else None}
    v, why = verdict(per)
    out["dip"] = {"kind": "builtin", "enabled": rules_doc.get("builtin", {}).get("dip", {}).get("enabled"),
                  "definition": "ret5<=-8 & c_ma60>=0 → 다음날 종가-0.5ATR 지정가, 손절 1.5ATR·목표 3ATR·최대 5거래일 (종목당 1포지션)",
                  "note": "ATR=features.py 단순 SMA(TR,14) — MCP 백테스트 엔진 ATR과 약간 다를 수 있음. 기준선=같은 진입·청산을 모든 거래 가능 종목-일에(겹침 허용).",
                  "periods": per, "verdict": v, "why": why}
    # buyback (r_o3)
    bbc = rules_doc.get("builtin", {}).get("buyback", {})
    tgt = TARGET_OF_HOLD.get(int(bbc.get("max_hold_days", 3)), "r_o3")
    ti = TARGETS.index(tgt)
    per, per_oc = {}, {}
    for pn, pm in PM.items():
        rs = stats(pm & data["BB"], Y[:, ti], DI, nd)
        bs = stats(pm, Y[:, ti], DI, nd)
        per[pn] = {"rule": rs, "baseline": bs, "excess_mean": r4(rs["mean"] - bs["mean"]) if (rs and bs) else None}
        per_oc[pn] = stats(pm & data["BB"], Y[:, 0], DI, nd)
    v, why = verdict(per)
    out["buyback"] = {"kind": "builtin", "enabled": bbc.get("enabled"), "target": tgt,
                      "definition": f"직접 자사주 취득 공시(정정·신탁 제외) & 접수일 이하 마지막 거래일 종가 20일선 대비 <= {data['bb_max']}% → 다음 거래일 시가, {HOLD[tgt]}일 보유",
                      "periods": per, "r_oc_same_signals": per_oc, "verdict": v, "why": why}
    # 발견 규칙
    for r in rules_doc.get("rules", []) or []:
        try:
            tgt = TARGET_OF_HOLD[int(r.get("exit", {}).get("max_hold_days", 1))]
            ti = TARGETS.index(tgt)
            mm = F.match(X, r["conditions"])
        except Exception as e:  # noqa: BLE001
            out[r.get("id", "?")] = {"kind": "rule", "error": f"{type(e).__name__}: {e}"}
            continue
        per = {}
        for pn, pm in PM.items():
            rs = stats(pm & mm, Y[:, ti], DI, nd)
            bs = stats(pm, Y[:, ti], DI, nd)
            per[pn] = {"rule": rs, "baseline": bs, "excess_mean": r4(rs["mean"] - bs["mean"]) if (rs and bs) else None}
        v, why = verdict(per)
        out[r.get("id", "?")] = {"kind": "rule", "label": r.get("label"), "status": r.get("status"), "target": tgt,
                                 "conditions": r["conditions"], "periods": per, "verdict": v, "why": why}
    return out


# ============================================================ 빔 탐색 공용
def make_conds(Xtr, names, sign_from=None):
    conds = []
    for j, name in enumerate(names):
        col = Xtr[:, j]
        col = col[~np.isnan(col)]
        if len(col) == 0:
            continue
        uq = np.unique(col)
        if len(uq) <= 3:
            for u in uq:
                conds.append((j, "==", float(u)))
            continue
        for q in (10, 25, 50, 75, 90):
            e = rnd(float(np.percentile(col, q)))
            conds.append((j, ">=", e))
            conds.append((j, "<=", e))
        if sign_from is not None and j >= sign_from and col.min() < 0 < col.max():
            conds.append((j, ">=", 1e-9))
            conds.append((j, "<=", -1e-9))
    return list(dict.fromkeys(conds))


def cmask(Xs, cnd):
    j, op, e = cnd
    col = Xs[:, j]
    return (col >= e) if op == ">=" else (col <= e) if op == "<=" else (col == e)


def mask_of(rule, Xs):
    m = np.ones(len(Xs), bool)
    for cnd in rule:
        m &= cmask(Xs, cnd)
    return m


def beam_search(Xtr, ytr, dtr, nd, conds, depth=MAX_DEPTH, tag=""):
    beam = [((), np.ones(len(Xtr), bool))]
    seen = {}
    for dep in range(1, depth + 1):
        cand = []
        for rule, m in beam:
            used = {j for j, _, _ in rule}
            for cnd in conds:
                if cnd[0] in used:
                    continue
                m2 = m & cmask(Xtr, cnd)
                if m2.sum() < MIN_ROWS:
                    continue
                key = tuple(sorted(rule + (cnd,)))
                if key in seen:
                    continue
                st = stats(m2, ytr, dtr, nd)
                if st is None or st["days"] < MIN_DAYS:
                    continue
                seen[key] = st
                cand.append((lcb_of(st), key, m2))
        if not cand:
            break
        cand.sort(key=lambda x: -x[0])
        beam = [(k, m) for _, k, m in cand[:BEAM]]
        log(f"  {tag} depth {dep}: candidates={len(cand)} best train lcb={cand[0][0]:.3f}")
        del cand
    return seen


def evaluate(seen, S, nd, base, names, min_test_n, tag=""):
    """seen: 학습 통계. S: 구간 → (X, y, di). base: 구간 → 기준선 통계. 통과 후보와 시험 평가 수를 돌려준다."""
    top = [(k, st) for k, st in seen.items() if lcb_of(st) > 0]
    top.sort(key=lambda kv: -lcb_of(kv[1]))
    top = top[:TOP_TRAIN]
    scored = []
    for key, st_tr in top:
        st_va = stats(mask_of(key, S["valid"][0]), S["valid"][1], S["valid"][2], nd)
        if st_va is None or st_va["day_mean"] <= 0 or st_va["t"] < PASS["valid_t"]:
            continue
        scored.append((key, st_tr, st_va))
    scored.sort(key=lambda r: -lcb_of(r[2]))
    short = scored[:SHORTLIST]
    passing, near = [], []
    for key, st_tr, st_va in short:
        res = {"key": key, "rule": fmt_rule(key, names), "train": st_tr, "valid": st_va}
        for part in ("test", "q1", "q2"):
            Xp, yp, dp = S[part]
            res[part] = stats(mask_of(key, Xp), yp, dp, nd)
        te = res["test"]
        bt = base["test"]
        res["baseline_test"] = bt
        res["excess_test"] = r4(te["day_mean"] - bt["day_mean"]) if (te and bt) else None
        fails = []
        if te is None:
            fails.append("test 없음")
        else:
            if te["day_mean"] <= 0:
                fails.append("test 평균<=0")
            if te["t"] < PASS["test_t"]:
                fails.append(f"test t<{PASS['test_t']}")
            if te["n"] < min_test_n:
                fails.append(f"test n<{min_test_n}")
            if te["days"] < PASS["test_days"]:
                fails.append(f"test 거래일<{PASS['test_days']}")
            for q in ("q1", "q2"):
                if res[q] is None or res[q]["day_mean"] <= 0:
                    fails.append(f"{q} 평균<=0")
            if res["excess_test"] is None or res["excess_test"] < PASS["excess"]:
                fails.append(f"기준선 대비 +{PASS['excess']}%p 미만")
        res["fails"] = fails
        (passing if not fails else near).append(res)
    log(f"  {tag}: train lcb>0 pool={len(top)} valid pass={len(scored)} tested on test={len(short)} PASS={len(passing)}")
    near.sort(key=lambda r: -(r["test"]["day_mean"] if r["test"] else -99))
    return {"train_pool": len(top), "valid_pass": len(scored), "tested_on_test": len(short),
            "passing": passing, "near": near[:10]}


def fmt_rule(key, names):
    out = []
    for j, op, e in key:
        if e == 1e-9:
            out.append(f"{names[j]} > 0")
        elif e == -1e-9:
            out.append(f"{names[j]} < 0")
        else:
            out.append(f"{names[j]} {op} {e:g}")
    return " & ".join(out)


def dedupe(passing, S):
    """시험 구간 일치 행이 70% 넘게 겹치면 시험 lcb가 낮은 쪽을 뺀다."""
    kept, masks = [], []
    for r in sorted(passing, key=lambda r: -lcb_of(r["test"])):
        m = mask_of(r["key"], S["test"][0])
        if any((m & k).sum() > 0.7 * min(m.sum(), k.sum()) for k in masks):
            continue
        kept.append(r)
        masks.append(m)
    return kept


OPK = {">=": "≥", "<=": "≤", "==": "="}


def to_rule_item(r, tgt, n, names, desc, tested_total):
    conds = []
    for j, op, e in r["key"]:
        conds.append({"feature": names[j], "op": op, "value": e})
    label = " · ".join(f"{desc.get(c['feature'], c['feature'])} {OPK[c['op']]} {c['value']:g}" for c in conds)
    label += f" → 다음 거래일 시가 매수, {HOLD[tgt]}거래일째 종가 청산"
    ev = {"source": f"weekly_research {RUN_DATE}", "target": tgt}
    for k in ("train", "valid", "test", "q1", "q2", "baseline_test"):
        ev[k] = r[k]
    ev["excess_test_pct"] = r["excess_test"]
    ev["candidates_tested_this_week"] = tested_total
    item = {"id": f"d{RUN_DATE}-{n}", "label": label, "conditions": conds, "entry": {"type": "open"},
            "exit": {"max_hold_days": HOLD[tgt]}, "evidence": ev, "added": RUN_DATE, "status": "candidate",
            "passes": not r.get("fails"), "target": tgt}
    if r.get("fails"):
        item["fail_reason"] = "; ".join(r["fails"])
    return item


def split_arrays(Xall, Yall, D, sp, DI, cols=None):
    tr = D < sp["train_end"]
    va = (D >= sp["valid_start"]) & (D < sp["test_start"])
    te = D >= sp["test_start"]
    q1 = te & (D < sp["test_q2_start"])
    q2 = D >= sp["test_q2_start"]
    parts = {}
    for nm, m in (("train", tr), ("valid", va), ("test", te), ("q1", q1), ("q2", q2)):
        parts[nm] = (np.asfortranarray(Xall[m]), m)
    return parts


# ============================================================ (b) 일봉 지표 탐색
def discovery(data, sp, nd, DI, tag="price", Xall=None, names=None, sign_from=None, depth=MAX_DEPTH, min_test_n=None):
    Xall = data["X"] if Xall is None else Xall
    names = FEATS if names is None else names
    Y, D = data["Y"], data["D"]
    ok = ~np.isnan(Xall).any(axis=1)
    if Xall is data["X"]:
        pass
    Xo, Yo, Do, DIo = Xall[ok], Y[ok], D[ok], DI[ok]
    parts = split_arrays(Xo, Yo, Do, sp, DIo)
    log(f"[{tag}] rows={len(Xo)} " + " ".join(f"{k}={int(v[1].sum())}" for k, v in parts.items()))
    conds = make_conds(parts["train"][0], names, sign_from)
    log(f"[{tag}] conditions={len(conds)}")
    res = {"rows": int(len(Xo)), "split_rows": {k: int(v[1].sum()) for k, v in parts.items()}, "conditions": len(conds),
           "targets": {}}
    tested_total = 0
    all_pass, near_all = [], []
    for ti, tgt in enumerate(TARGETS):
        S = {k: (v[0], Yo[v[1], ti], DIo[v[1]]) for k, v in parts.items()}
        base = {k: stats(np.ones(len(S[k][1]), bool), S[k][1], S[k][2], nd) for k in S}
        seen = beam_search(S["train"][0], S["train"][1], S["train"][2], nd, conds, depth, tag=f"[{tag} {tgt}]")
        ev = evaluate(seen, S, nd, base, names, min_test_n or PASS["test_n"], tag=f"[{tag} {tgt}]")
        passing = dedupe(ev["passing"], S)
        tested_total += ev["tested_on_test"]
        res["targets"][tgt] = {"baseline": base, "searched": len(seen), "train_pool": ev["train_pool"],
                               "valid_pass": ev["valid_pass"], "tested_on_test": ev["tested_on_test"],
                               "passing_before_dedupe": len(ev["passing"]), "passing": len(passing),
                               "near_top5": [{k: v for k, v in r.items() if k != "key"} for r in ev["near"][:5]]}
        all_pass += [(tgt, r) for r in passing]
        near_all += [(tgt, r) for r in ev["near"]]
        del seen, S
        gc.collect()
    res["tested_on_test_total"] = tested_total
    near_all.sort(key=lambda tr: -(tr[1]["test"]["day_mean"] if tr[1]["test"] else -99))
    res["_near"] = near_all[:10]
    return res, all_pass


# ============================================================ (c) 수급
def flow_study(data, sp, nd, DI):
    FL, X = data["FL"], data["X"]
    has = ~np.isnan(FL).any(axis=1)
    out = {"rows_with_flow": int(has.sum()),
           "flow_first_row": str(np.unique(data["D"][has])[0]) if has.any() else None,
           "flow_last_row": str(np.unique(data["D"][has])[-1]) if has.any() else None,
           "note": "수급 규칙을 실제로 쓰려면 매일 장 마감 후 전 종목 수급 확정치를 받는 파이프라인이 필요하다(아직 없음)."}
    if not has.any():
        return out, []
    Y, D = data["Y"], data["D"]
    # 루틴 규칙(외인/기관 2일+ 연속 순매수 통과, 개인만 순매수 제외) — 시험 구간 같은 날 짝 비교
    te = has & (D >= sp["test_start"])
    rp = FL[:, FLOW_FEATS.index("rt_pass")] == 1
    rx = FL[:, FLOW_FEATS.index("rt_excl")] == 1
    rot = {}
    for ti, tgt in enumerate(TARGETS):
        y = Y[:, ti]
        rot[tgt] = {"test_pass": stats(te & rp, y, DI, nd), "test_not_pass": stats(te & ~rp, y, DI, nd),
                    "test_excl": stats(te & rx, y, DI, nd), "test_all": stats(te, y, DI, nd)}
    out["rule_of_thumb_test"] = rot
    # 탐색: 수급만 / 가격+수급 (가격+수급은 수급 조건이 하나 이상 들어간 규칙만 통과 후보로 본다)
    Xc = np.hstack([X, FL])
    Xc[~has] = np.nan
    names = FEATS + FLOW_FEATS
    NP = len(FEATS)
    out["search"] = {}
    passes = []
    flow_only_cols = [j for j in range(len(names)) if j >= NP or names[j] in ("kosdaq", "tv20_log")]
    Xf = Xc[:, flow_only_cols]
    names_f = [names[j] for j in flow_only_cols]
    r1, p1 = discovery(data, sp, nd, DI, tag="flow_only", Xall=Xf, names=names_f, sign_from=2, depth=FLOW_DEPTH)
    del Xf
    gc.collect()
    out["search"]["flow_only"] = r1
    passes += [(t, r, names_f) for t, r in p1]
    r2, p2 = discovery(data, sp, nd, DI, tag="price+flow", Xall=Xc, names=names, sign_from=NP, depth=FLOW_DEPTH)
    out["search"]["price+flow"] = r2
    p2 = [(t, r) for t, r in p2 if any(j >= NP for j, _, _ in r["key"])]
    passes += [(t, r, names) for t, r in p2]
    out["search_depth"] = FLOW_DEPTH
    out["tested_on_test_total"] = r1["tested_on_test_total"] + r2["tested_on_test_total"]
    del Xc
    gc.collect()
    return out, passes


# ============================================================ (d) 공시 (disclosure_study.py 이벤트 정의)
COARSE = [
    ("halt", ("매매거래정지",)), ("contract_cancel", ("공급계약해지",)), ("contract", ("단일판매", "공급계약체결")),
    ("pl_change", ("손익구조",)), ("prelim_earn", ("잠정)실적", "잠정실적", "영업실적", "실적등에대한전망")),
    ("bonus_issue", ("무상증자",)), ("rights_offering", ("유상증자결정", "유무상증자결정")), ("rights_misc", ("유상증자",)),
    ("cb_bw_issue", ("전환사채권발행결정", "신주인수권부사채권발행결정", "교환사채권발행결정")),
    ("conversion", ("전환청구권행사", "신주인수권행사", "추가상장", "전환가액", "행사가액")),
    ("buyback", ("자기주식취득결정", "자기주식취득신탁계약체결")), ("treasury_other", ("자기주식",)), ("share_cancel", ("주식소각",)),
    ("dividend", ("배당",)), ("max_holder_change", ("최대주주변경",)), ("patent", ("특허",)), ("clinical", ("임상",)),
    ("license", ("기술이전", "기술도입", "라이선스", "기술수출")), ("approval", ("품목허가", "허가", "승인", "인증")),
    ("investment", ("타법인주식및출자증권취득", "신규시설투자", "유형자산취득", "양수결정")), ("disposal", ("처분결정", "양도결정")),
    ("mna", ("합병", "분할")), ("inquiry", ("조회공시", "풍문")), ("market_warning", ("투자주의", "투자경고", "투자위험", "단기과열")),
    ("unfaithful", ("불성실공시",)), ("delisting_risk", ("상장폐지", "상장적격성", "관리종목", "감사의견", "회생", "횡령", "배임", "부도")),
    ("lawsuit", ("소송",)), ("ir", ("기업설명회",)), ("insider_report", ("임원ㆍ주요주주특정증권", "임원·주요주주")),
    ("block5", ("대량보유상황",)), ("periodic", ("분기보고서", "반기보고서", "사업보고서", "감사보고서")),
    ("offering_docs", ("투자설명서", "증권신고서", "증권발행실적", "일괄신고", "발행조건확정")),
    ("guarantee", ("채무보증", "담보제공", "금전대여", "차입금")),
    ("governance", ("주주총회", "대표이사", "이사의선임", "사외이사", "지배구조", "주주명부")),
]
WRAPPERS = ("주요사항보고서", "투자판단관련주요경영사항", "기타경영사항", "기타주요경영사항", "기타시장안내", "기타안내사항",
            "주권매매거래정지", "주권매매거래정지해제")
DFEATS = ["timing", "d_r1", "d_body", "d_gap", "d_vr", "d_clpos", "d_range", "ret5", "ret20", "from52h", "c_ma20",
          "atr_pct", "tv20_log", "px_log", "kosdaq", "idx_r1", "idx_c_ma20", "gap", "n_same_day", "repeat90",
          "c_pct", "c_rev_log", "c_cond", "p_op_yoy", "p_sales_yoy", "p_op_qoq", "p_op_turn", "p_ni_yoy",
          "pl_sales_chg", "pl_op_turn", "pl_ni_turn", "pl_op_chg"]
TIMING = {"pre": 0, "intra": 1, "post": 2, "off": 3, "unk": 4}
TIMING_INV = {v: k for k, v in TIMING.items()}
TURN = {"흑자전환": 1, "적자전환": -1, "흑자지속": 0, "적자지속": -0.5, "적자확대": -0.5, "적자축소": 0.5}


def dnorm(nm):
    s = re.sub(r"\s+", "", nm or "")
    corr = bool(re.match(r"^\[(기재정정|첨부정정|첨부추가|정정|변경등록|발행조건확정)\]", s)) and "발행조건확정" not in s[:8]
    s = re.sub(r"^(\[[^\]]*\])+", "", s)
    base = re.sub(r"\(.*?\)", "", s)
    inner = re.findall(r"\((.*?)\)", s)
    fine = base + ":" + inner[0][:24] if (base in WRAPPERS and inner) else base
    coarse = "other"
    for cat, kws in COARSE:
        if any(k in s for k in kws):
            coarse = cat
            break
    return corr, coarse, fine


def shingles(s):
    s = re.sub(r"[\s\[\]()ㆍ·,.]", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def match_times(disc):
    kind, kind_by_corp = {}, defaultdict(list)
    for p in sorted(glob.glob(os.path.join(DART, "kind_*.json"))):
        try:
            for r in json.load(open(p, encoding="utf-8"))["rows"]:
                kind[r["acptno"]] = r
                kind_by_corp[(r["acptno"][:8], r["corp"])].append(r)
        except (OSError, ValueError):
            continue
    out, used, pending = {}, set(), defaultdict(list)
    for rno, r in disc.items():
        if rno[8] != "0":
            a = rno[:8] + "0" + rno[9:]
            k = kind.get(a)
            if k and k["ts"][:10].replace("-", "") == rno[:8] and (not k["corp"] or k["corp"][:2] == r["corp_name"][:2]):
                out[rno] = k["ts"]
                used.add(a)
        else:
            pending[(rno[:8], r["corp_name"])].append(rno)
    for key, rnos in pending.items():
        cands = [k for k in kind_by_corp.get(key, []) if k["acptno"] not in used]
        if not cands:
            continue
        for rno in sorted(rnos):
            nm = disc[rno]["report_nm"]
            inner = re.findall(r"\((.*?)\)", nm)
            target = shingles(inner[0] if nm.replace(" ", "").startswith("주요사항보고서") and inner else re.sub(r"^(\[[^\]]*\])+", "", nm))
            best, bs = None, 0.0
            for k in sorted(cands, key=lambda x: x["acptno"]):
                if k["acptno"] in used:
                    continue
                ks = shingles(re.sub(r"^\[[^\]]*\]", "", k["title"]))
                sc = len(target & ks) / max(1, len(target | ks))
                if sc > bs + 1e-9:
                    best, bs = k, sc
            if best is not None and bs >= 0.3:
                out[rno] = best["ts"]
                used.add(best["acptno"])
    return out, len(kind)


def disclosure_study(data, disc, sp):
    UMKT = {s["code"]: s["market"] for s in data["uni"]}
    TS, n_kind = match_times(disc)
    seq = defaultdict(list)
    for r in disc:
        seq[r[:10]].append(r)
    SEQ_PCT = {}
    for _, l_ in seq.items():
        l_.sort()
        for i, r in enumerate(l_):
            SEQ_PCT[r] = i / max(1, len(l_) - 1)
    details = {}
    try:
        details = json.load(open(os.path.join(DART, "details.json"), encoding="utf-8"))
    except (OSError, ValueError):
        pass
    idx = data["idx"]
    CAL = sorted(idx["KOSPI"].keys())
    CALSET, CALIDX = set(CAL), {d: i for i, d in enumerate(CAL)}

    def next_trading(d, inclusive):
        if inclusive and d in CALSET:
            return d
        k = int(np.searchsorted(np.array(CAL), d, side="right"))
        return CAL[k] if k < len(CAL) else None

    by_stock = defaultdict(list)
    for rno, r in disc.items():
        code = r.get("stock_code")
        if code not in UMKT:
            continue
        corr, coarse, fine = dnorm(r["report_nm"])
        if corr:
            continue
        by_stock[code].append((rno, r, coarse, fine, TS.get(rno)))
    rows, labs, meta = [], [], []
    tsrc = Counter()
    for code, evs in by_stock.items():
        px = data["stock_px"].get(code)
        if px is None:
            continue
        d, o, h, lo, c, v = px
        di = {x: i for i, x in enumerate(d)}
        n = len(c)
        pc = np.r_[np.nan, c[:-1]]
        r1 = (c / pc - 1) * 100
        tv20 = F.sma(c * v, 20)
        v20prev = np.r_[np.nan, F.sma(v, 20)[:-1]]
        ma20 = F.sma(c, 20)
        tr = np.fmax(h - lo, np.fmax(np.abs(h - pc), np.abs(lo - pc)))
        atr = F.sma(tr, 14)
        hi250 = np.maximum.accumulate(c) if n < 250 else np.r_[np.maximum.accumulate(c[:249]), F.rolling(c, 250, np.max)[249:]]
        mk = UMKT[code]
        ix = idx[mk]
        same_day = Counter(rno[:8] for rno, *_ in evs)
        hist = defaultdict(list)
        for rno, r, coarse, fine, ts in sorted(evs, key=lambda x: x[0]):
            rdt = rno[:8]
            if ts:
                tsrc["kind"] += 1
                hm = ts[11:16]
                if rdt not in CALSET:
                    timing, ed = "off", next_trading(rdt, False)
                elif hm < "09:00":
                    timing, ed = "pre", rdt
                elif hm < "15:30":
                    timing, ed = "intra", next_trading(rdt, False)
                else:
                    timing, ed = "post", next_trading(rdt, False)
            else:
                sp_ = SEQ_PCT.get(rno)
                if rdt not in CALSET:
                    timing = "off"
                elif sp_ is not None and sp_ >= (0.55 if rno[8] != "0" else 0.45):
                    timing = "post"
                elif sp_ is not None and (0.10 if rno[8] != "0" else 0.05) <= sp_ < 0.30:
                    timing = "intra"
                else:
                    timing = "unk"
                ed = next_trading(rdt, False)
                tsrc["seq_est" if timing in ("post", "intra") else "none"] += 1
            rd_i = CALIDX.get(next_trading(rdt, True) or "", 0)
            rep90 = sum(1 for x in hist[coarse] if CALIDX.get(next_trading(x, True) or "", 0) >= rd_i - 62)
            hist[coarse].append(rdt)
            if ed is None or ed not in di:
                continue
            e = di[ed]
            if e < 60 or e + 2 >= n:
                continue
            if tv20[e - 1] < F.MIN_TV or c[e - 1] < F.MIN_PX:
                continue
            fill = o[e] < c[e - 1] * 1.29
            r_oc = (c[e] / o[e] - 1) * 100 - F.COST if fill else np.nan
            r_o3 = (c[e + 2] / o[e] - 1) * 100 - F.COST if fill else np.nan
            gap = (o[e] / c[e - 1] - 1) * 100
            rng = h[e - 1] - lo[e - 1]
            det = details.get(rno, {})
            kd = det.get("kind")
            c_pct = det.get("pct_of_rev") if kd == "contract" else None
            c_rev = det.get("revenue") if kd == "contract" else None
            c_cond = det.get("conditional") if kd == "contract" else None
            feat = [
                TIMING[timing], r1[e - 1], (c[e - 1] / o[e - 1] - 1) * 100, (o[e - 1] / c[e - 2] - 1) * 100,
                v[e - 1] / v20prev[e - 1] if v20prev[e - 1] > 0 else np.nan,
                (c[e - 1] - lo[e - 1]) / rng if rng > 0 else 0.5, rng / c[e - 2] * 100,
                (c[e - 1] / c[e - 6] - 1) * 100, (c[e - 1] / c[e - 21] - 1) * 100,
                (c[e - 1] / hi250[e - 1] - 1) * 100, (c[e - 1] / ma20[e - 1] - 1) * 100,
                atr[e - 1] / c[e - 1] * 100, math.log10(max(tv20[e - 1], 1)), math.log10(c[e - 1]),
                1.0 if mk == "KOSDAQ" else 0.0,
                ix.get(d[e - 1], (np.nan,) * 3)[1], ix.get(d[e - 1], (np.nan,) * 3)[2],
                gap, same_day[rdt], rep90,
                c_pct if c_pct is not None else np.nan,
                math.log10(c_rev) if c_rev and c_rev > 0 else np.nan,
                (1.0 if c_cond else 0.0) if c_cond is not None else np.nan,
                det.get("op_yoy", np.nan) if kd == "prelim" else np.nan,
                det.get("sales_yoy", np.nan) if kd == "prelim" else np.nan,
                det.get("op_qoq", np.nan) if kd == "prelim" else np.nan,
                TURN.get(det.get("op_yoy_turn") or "", 0.0) if kd == "prelim" and det.get("op_cur") is not None else np.nan,
                det.get("ni_yoy", np.nan) if kd == "prelim" else np.nan,
                det.get("sales_chg", np.nan) if kd == "pl_change" else np.nan,
                TURN.get(det.get("op_turn") or "", 0.0) if kd == "pl_change" and det.get("op_cur") is not None else np.nan,
                TURN.get(det.get("ni_turn") or "", 0.0) if kd == "pl_change" and det.get("ni_cur") is not None else np.nan,
                det.get("op_chg", np.nan) if kd == "pl_change" else np.nan,
            ]
            rows.append([np.nan if x is None else float(x) for x in feat])
            labs.append([r_oc, r_o3])
            meta.append((code, ed, coarse, fine))
    X = np.array(rows, float)
    Y = np.array(labs, float)
    E = np.array([m[1] for m in meta])
    CODE = np.array([m[0] for m in meta])
    CO = np.array([m[2] for m in meta])
    FI_ = np.array([m[3] for m in meta])
    PAIR = np.unique(np.char.add(CODE, E), return_inverse=True)[1]
    UD, DI = np.unique(E, return_inverse=True)
    ND = len(UD)
    log(f"[disclosure] events={len(X)} days={ND} {UD[0]}~{UD[-1]} timing source={dict(tsrc)}")
    PER = {"train": E < sp["train_end"], "valid": (E >= sp["valid_start"]) & (E < sp["test_start"]),
           "test": E >= sp["test_start"], "q1": (E >= sp["test_start"]) & (E < sp["test_q2_start"]),
           "q2": E >= sp["test_q2_start"], "full": np.ones(len(E), bool)}

    def est(mask, ti):
        sel = np.where(mask & ~np.isnan(Y[:, ti]))[0]
        if len(sel) == 0:
            return None
        _, first = np.unique(PAIR[sel], return_index=True)
        sel = sel[first]
        m = np.zeros(len(E), bool)
        m[sel] = True
        return stats(m, Y[:, ti], DI, ND)

    # 같은 구간 기준선: 모든 거래 가능 종목-일(features 라벨). 공시 연구는 E 기준이라 D=E-1 행과 같다.
    bD, bY, bDI = data["D"], data["Y"], data["DI"]

    def stock_day_base(lo_, hi_, ti):
        m = (bD >= lo_) & (bD < hi_) if hi_ else (bD >= lo_)
        return stats(m, bY[:, ti], bDI, data["ND"])

    # D 기준 행을 E 기준 구간으로 맞추기 위해 같은 경계(근사: 하루 차이)를 쓴다.
    BASE = {t: {"test": stock_day_base(sp["test_start"], None, ti), "full": stock_day_base("0", None, ti)}
            for ti, t in enumerate(["r_oc", "r_o3"])}
    out = {"events": int(len(X)), "event_days": ND, "period": [str(UD[0]), str(UD[-1])], "timing_source": dict(tsrc),
           "kind_rows": n_kind, "details_parsed": len(details),
           "note": "KIND 접수 시각은 일부 달만 있다. 나머지는 접수번호 순위로 장중/장후를 추정(disclosure_study.py와 같음)."}
    # 자사주 (공시 연구 정의) 교차 확인
    fbb = FI_ == "주요사항보고서:자기주식취득결정"
    cm20 = X[:, DFEATS.index("c_ma20")] <= data["bb_max"]
    out["buyback_study_def"] = {t: {p: est(fbb & cm20 & PER[p], ti) for p in ("train", "valid", "test", "q1", "q2", "full")}
                                for ti, t in enumerate(["r_oc", "r_o3"])}
    # 피해야 할 유형: 전체 기간 r_oc 날짜군집 t<=-2 & 시험 구간 평균<0 (n>=30)
    avoid = []
    for level, arr in (("coarse", CO), ("fine", FI_)):
        for cat, k in Counter(arr).items():
            if k < 30 or cat == "other":   # other = 분류 안 된 잡다한 공시 묶음이라 유형으로 의미가 없다
                continue
            m = arr == cat
            sf = est(m, 0)
            st = est(m & PER["test"], 0)
            if sf and sf["n"] >= 30 and sf["t"] <= -2 and st and st["day_mean"] < 0:
                avoid.append({"level": level, "category": cat, "full_r_oc": sf, "test_r_oc": st,
                              "full_r_o3": est(m, 1),
                              "full_excess_vs_stockday_base": r4(sf["day_mean"] - BASE["r_oc"]["full"]["day_mean"])})
    avoid.sort(key=lambda r: r["full_r_oc"]["t"])
    out["avoid"] = avoid
    # 탐색 (disclosure_study.py: 범주 1개 + 지표 조건 최대 2개)
    tr_m = PER["train"]
    cat_conds = [(lv, cat) for lv, arr in (("coarse", CO), ("fine", FI_)) for cat, k in Counter(arr[tr_m]).items() if k >= 40]
    feat_conds = []
    for f in DFEATS:
        j = DFEATS.index(f)
        col = X[tr_m, j]
        col = col[~np.isnan(col)]
        if len(col) < 50:
            continue
        uq = np.unique(col)
        if f == "timing":
            for u in uq:
                feat_conds.append((j, "==", float(u)))
            feat_conds.append((j, "in", (0.0,)))
            feat_conds.append((j, "in", (2.0, 3.0)))
            continue
        if len(uq) <= 6:
            for u in uq:
                feat_conds.append((j, "==", float(u)))
                feat_conds.append((j, ">=", float(u)))
            continue
        for q in (10, 20, 33, 50, 67, 80, 90):
            e_ = rnd(float(np.percentile(col, q)))
            feat_conds.append((j, ">=", e_))
            feat_conds.append((j, "<=", e_))
    feat_conds = list(dict.fromkeys(feat_conds))
    CM = {}

    def cm(cd):
        if cd not in CM:
            if cd[0] in ("coarse", "fine"):
                CM[cd] = (CO if cd[0] == "coarse" else FI_) == cd[1]
            else:
                j, op, e_ = cd
                col = X[:, j]
                CM[cd] = (col >= e_) if op == ">=" else (col <= e_) if op == "<=" else (col == e_) if op == "==" else np.isin(col, e_)
        return CM[cd]

    def fmt(rule):
        o_ = []
        for cd in rule:
            if cd[0] in ("coarse", "fine"):
                o_.append(f"{cd[0]}={cd[1]}")
            else:
                j, op, e_ = cd
                if DFEATS[j] == "timing":
                    vals = e_ if op == "in" else (e_,)
                    o_.append("timing in " + "/".join(TIMING_INV[int(x)] for x in vals))
                else:
                    o_.append(f"{DFEATS[j]} {op} {e_:g}")
        return " & ".join(o_)

    out["search"] = {}
    passes = []
    tested_total = 0
    for ti, tgt in enumerate(["r_oc", "r_o3"]):
        seen = {}
        beam = []
        for cd in cat_conds:
            st = est(cm(cd) & tr_m, ti)
            if st and st["n"] >= 40 and st["days"] >= 25:
                seen[(cd,)] = st
                beam.append(((cd,), cm(cd)))
        beam.sort(key=lambda x: -lcb_of(seen[x[0]]))
        beam = beam[:120]
        pool = {fmt(r): (r, m) for r, m in beam}
        for depth in range(2, 4):
            cand = []
            for rule, m in beam:
                used = {cd[0] for cd in rule}
                for cd in feat_conds:
                    if cd[0] in used:
                        continue
                    key = tuple(sorted(map(str, rule + (cd,))))
                    if key in seen:
                        continue
                    m2 = m & cm(cd)
                    if (m2 & tr_m).sum() < 40:
                        continue
                    st = est(m2 & tr_m, ti)
                    if st is None or st["n"] < 40 or st["days"] < 25:
                        continue
                    seen[key] = st
                    cand.append((lcb_of(st), rule + (cd,), m2))
            cand.sort(key=lambda x: -x[0])
            per_cat = Counter()
            beam = []
            for _, rule, m2 in cand:
                if per_cat[rule[0]] >= 8:
                    continue
                per_cat[rule[0]] += 1
                beam.append((rule, m2))
                if len(beam) >= 60:
                    break
            for rule, m2 in beam:
                pool[fmt(rule)] = (rule, m2)
        scored, sigs = [], set()
        for name, (rule, m) in pool.items():
            st_tr = est(m & tr_m, ti)
            if not st_tr or st_tr["n"] < 40 or lcb_of(st_tr) <= 0:
                continue
            sig = hash(np.where(m)[0].tobytes())
            if sig in sigs:
                continue
            sigs.add(sig)
            st_va = est(m & PER["valid"], ti)
            if not st_va or st_va["n"] < 15 or st_va["day_mean"] <= 0 or st_va["t"] < PASS["valid_t"]:
                continue
            scored.append((name, m, st_tr, st_va))
        scored.sort(key=lambda r: -lcb_of(r[3]))
        short = scored[:30]
        tested_total += len(short)
        p_here, near = [], []
        bt = BASE[tgt]["test"]
        for name, m, st_tr, st_va in short:
            res = {"rule": name, "target": tgt, "train": st_tr, "valid": st_va,
                   "test": est(m & PER["test"], ti), "q1": est(m & PER["q1"], ti), "q2": est(m & PER["q2"], ti),
                   "baseline_test_stock_days": bt}
            te = res["test"]
            res["excess_test"] = r4(te["day_mean"] - bt["day_mean"]) if (te and bt) else None
            fails = []
            if te is None or te["day_mean"] <= 0:
                fails.append("test 평균<=0")
            elif te["t"] < PASS["test_t"]:
                fails.append("test t<2")
            if te is not None and te["n"] < 30:
                fails.append("test n<30")
            if te is not None and te["days"] < PASS["test_days"]:
                fails.append("test 거래일<20")
            for q in ("q1", "q2"):
                if res[q] is None or res[q]["day_mean"] <= 0:
                    fails.append(f"{q} 평균<=0")
            if res["excess_test"] is None or res["excess_test"] < PASS["excess"]:
                fails.append("기준선 대비 +0.3%p 미만")
            res["fails"] = fails
            (p_here if not fails else near).append(res)
        near.sort(key=lambda r: -(r["test"]["day_mean"] if r["test"] else -99))
        log(f"[disclosure {tgt}] searched={len(seen)} valid pass={len(scored)} tested={len(short)} PASS={len(p_here)}")
        out["search"][tgt] = {"searched": len(seen), "valid_pass": len(scored), "tested_on_test": len(short),
                              "passing": p_here, "near_top5": near[:5]}
        passes += p_here
        CM.clear()
    out["tested_on_test_total"] = tested_total
    return out, passes


# ============================================================ 출력
def fs(st, key="mean"):
    if not st:
        return "-"
    return f"{st[key]:+.2f}% (n={st['n']}, t={st['t']:.1f}, 승률 {st['win']:.0f}%)"


def fq(st):
    return f"{st['day_mean']:+.2f}" if st else "-"


def write_md(res):
    sp, cov = res["splits"], res["data"]
    L = [f"# 주간 연구 {RUN_DATE}", "",
         f"- 데이터: 일봉 마지막 {cov['daily_last_date_mode']} · 종목 {cov['stocks_with_features']}/{cov['stocks_universe']} · 거래 가능 행 {cov['rows_tradable']:,}",
         f"- 수급 캐시: 마지막 {cov['investor_last_date_max']} (최빈 {cov['investor_last_date_mode']}, 뒤처진 파일 {cov['investor_files_stale']}개) · DART 목록 마지막 {res['dart']['list_last_date']}",
         f"- 구간: 학습 ~{sp['train_end']} 전 / 검증 {sp['valid_start']}~ / 시험 {sp['test_start']}~{sp['T']} (q2 {sp['test_q2_start']}~)",
         f"- 데이터 갱신 단계: {res.get('update_status', {}).get('summary', '상태 파일 없음')}",
         f"- 실행 시간 {res['runtime_sec'] / 60:.1f}분", "", "## 활성 규칙 건강검진", "",
         "| 규칙 | 판정(verdict) | 전체 | 최근 6개월 | 최근 3개월 | 최근 4주 | 6개월 기준선 |", "|---|---|---|---|---|---|---|"]
    for rid, h in res["health"].items():
        if "periods" not in h:
            L.append(f"| {rid} | 오류 | {h.get('error')} | | | | |")
            continue
        p = h["periods"]
        L.append(f"| {rid} | **{h['verdict']}** | {fs(p['full']['rule'])} | {fs(p['last_6m']['rule'])} | {fs(p['last_3m']['rule'])} | "
                 f"{fs(p['last_4w']['rule'])} | {fs(p['last_6m']['baseline'])} |")
    for rid, h in res["health"].items():
        if h.get("why"):
            L.append(f"- {rid} degraded 사유: " + "; ".join(h["why"]))
    L.append("- 평균은 거래당 순수익(비용 0.45% 차감), t는 날짜 군집. dip의 ATR은 features.py 단순 SMA라 MCP 엔진과 약간 다를 수 있다.")
    L += ["", "## 새 규칙 후보 (일봉 지표)", ""]
    disc = res["discovery"]
    L.append(f"- 시험 구간에서 평가한 후보 {disc['tested_on_test_total']}개 (매주 겹치는 구간으로 반복 검정 — 우연 통과 가능성 감안)")
    npass = sum(1 for c in res["candidates"] if c["passes"])
    L.append(f"- 통과 {npass}개 / 아깝게 탈락 {len(res['candidates']) - npass}개 (최대 10개 표시)")
    if not npass:
        L.append("- 이번 주 통과(passes=yes) 후보 없음.")
    if res["candidates"]:
        for c in res["candidates"]:
            ev = c["evidence"]
            L.append(f"- `{c['id']}` passes: **{'yes' if c['passes'] else 'no'}** [{c['target']}] {c['label']}"
                     + (f" — 탈락 사유: {c['fail_reason']}" if not c["passes"] else ""))
            L.append(f"  - 학습 {fs(ev['train'], 'day_mean')} / 검증 {fs(ev['valid'], 'day_mean')} / 시험 {fs(ev['test'], 'day_mean')} "
                     f"(q1 {fq(ev['q1'])}, q2 {fq(ev['q2'])}) / 시험 기준선 {fq(ev['baseline_test'])}% → 초과 {ev['excess_test_pct'] if ev['excess_test_pct'] is None else format(ev['excess_test_pct'], '+.2f')}%p")
    L += ["", "## 수급 연구", ""]
    fl = res["flow"]
    if "rule_of_thumb_test" in fl:
        rt = fl["rule_of_thumb_test"]["r_oc"]
        L.append(f"- 수급 행 {fl['rows_with_flow']:,} ({fl['flow_first_row']}~{fl['flow_last_row']}), 탐색 깊이 {fl.get('search_depth')}, 시험 평가 {fl.get('tested_on_test_total')}개")
        L.append(f"- 루틴 수급 통과 조건(시험, r_oc): 통과 {fs(rt['test_pass'])} / 미통과 {fs(rt['test_not_pass'])} / 설거지 {fs(rt['test_excl'])}")
    if res["flow_candidates"]:
        for c in res["flow_candidates"]:
            L.append(f"- 통과(passes: yes): {c['rule']} [{c['target']}] 시험 {fs(c['test'], 'day_mean')} 초과 {c['excess_test']:+.2f}%p")
    else:
        L.append("- 통과 수급 규칙 없음.")
    L.append(f"- {fl.get('note')}")
    L += ["", "## 공시 연구", ""]
    ds = res["disclosure"]
    if "events" in ds:
        b = ds["buyback_study_def"]
        L.append(f"- 이벤트 {ds['events']:,}건 ({ds['period'][0]}~{ds['period'][1]}), 시험 평가 {ds['tested_on_test_total']}개")
        L.append(f"- 자사주(연구 정의·접수시각 반영) r_oc: 학습 {fs(b['r_oc']['train'], 'day_mean')} / 검증 {fs(b['r_oc']['valid'], 'day_mean')} / 시험 {fs(b['r_oc']['test'], 'day_mean')}")
        L.append(f"- 자사주(연구 정의) r_o3: 시험 {fs(b['r_o3']['test'], 'day_mean')}")
        if res["disclosure_candidates"]:
            for c in res["disclosure_candidates"]:
                L.append(f"- 통과(passes: yes): {c['rule']} [{c['target']}] 학습 {fs(c['train'], 'day_mean')} / 검증 {fs(c['valid'], 'day_mean')} / "
                         f"시험 {fs(c['test'], 'day_mean')} (q1 {fq(c['q1'])}, q2 {fq(c['q2'])}) 기준선 대비 {c['excess_test']:+.2f}%p")
            L.append("  - 공시 규칙은 kr-active.json rules(지표 조건) 형식으로 실행할 수 없다. builtin 공시 유형 확장이 필요하다.")
        else:
            L.append("- 통과 공시 규칙 없음.")
        if ds["avoid"]:
            L.append("- 피할 공시 유형 (전체 r_oc t≤-2 & 시험 음수):")
            for a in ds["avoid"][:12]:
                L.append(f"  - {a['category']} ({a['level']}): 전체 {fs(a['full_r_oc'], 'day_mean')}, 시험 {fs(a['test_r_oc'], 'day_mean')}")
    else:
        L.append(f"- 실패: {ds.get('error')}")
    if res["errors"]:
        L += ["", "## 오류", ""] + [f"- {e}" for e in res["errors"]]
    return "\n".join(L) + "\n"


def jdefault(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, tuple):
        return list(o)
    return str(o)


def main():
    errors = []
    rules_doc = F.load_rules()
    disc = load_dart_lists()
    log(f"dart lists rows={len(disc)}")
    data = build(rules_doc, disc)
    D = data["D"]
    UD, DI = np.unique(D, return_inverse=True)
    data["DI"], data["ND"] = DI, len(UD)
    nd = len(UD)
    T = data["cov"]["daily_last_date_mode"] or str(np.unique(D)[-1])
    sp = make_splits(T)
    log(f"data {data['cov']}")
    log(f"splits {sp}")
    upd = None
    try:
        upd = json.load(open(os.path.join(CACHE, "weekly_update_status.json"), encoding="utf-8"))
    except (OSError, ValueError):
        pass
    res = {"date": RUN_DATE, "data_last_date": T, "run_date": RUN_DATE, "generated_at": datetime.now().isoformat(timespec="seconds"),
           "data": data["cov"], "splits": sp, "update_status": upd or {},
           "dart": {"list_rows": len(disc), "list_last_date": max((r["rcept_no"][:8] for r in disc.values()), default=None)},
           "pass_criteria": {**PASS, "train_lcb_gt": 0, "q1_q2_positive": True, "event_test_n": 30,
                             "means": "날짜 군집 평균(day_mean)", "beam": BEAM, "depth": MAX_DEPTH,
                             "top_train": TOP_TRAIN, "shortlist": SHORTLIST},
           "errors": errors}
    log("(a) health")
    res["health"] = health(data, rules_doc, sp, nd, DI)
    for k, h in res["health"].items():
        p = h.get("periods", {})
        log(f"  {k}: {h.get('verdict')} full={fs(p.get('full', {}).get('rule'))} 6m={fs(p.get('last_6m', {}).get('rule'))} "
            f"3m={fs(p.get('last_3m', {}).get('rule'))} 4w={fs(p.get('last_4w', {}).get('rule'))}")
    log("(b) discovery")
    disc_res, passes = discovery(data, sp, nd, DI, tag="price")
    res["discovery"] = disc_res
    near = disc_res.pop("_near", [])
    res["candidates"] = [to_rule_item(r, t, i + 1, FEATS, FEAT_DESC, disc_res["tested_on_test_total"])
                         for i, (t, r) in enumerate(passes + near)]
    gc.collect()
    log("(c) flow")
    try:
        fl, fpass = flow_study(data, sp, nd, DI)
        for v in fl.get("search", {}).values():
            v.pop("_near", None)
        res["flow"] = fl
        desc = {**FEAT_DESC, **FLOW_DESC}
        res["flow_candidates"] = []
        for i, (t, r, names) in enumerate(fpass):
            item = to_rule_item(r, t, i + 1, names, desc, fl["tested_on_test_total"])
            item["id"] = f"f{RUN_DATE}-{i + 1}"
            item["needs"] = "일별 수급 확정치 수집 파이프라인(없음)"
            res["flow_candidates"].append({"rule": r["rule"], "target": t, "test": r["test"], "excess_test": r["excess_test"],
                                           "item": item})
    except Exception as e:  # noqa: BLE001
        import traceback
        errors.append(f"flow: {type(e).__name__}: {e}")
        traceback.print_exc()
        res["flow"], res["flow_candidates"] = {"error": str(e)}, []
    data["FL"] = None
    gc.collect()
    log("(d) disclosure")
    try:
        ds, dpass = disclosure_study(data, disc, sp)
        res["disclosure"] = ds
        res["disclosure_candidates"] = dpass
        res["avoid"] = [{"report_type": a["category"], "level": a["level"], "n": a["full_r_oc"]["n"],
                         "next_day_open_close_avg": a["full_r_oc"]["day_mean"], "t": a["full_r_oc"]["t"],
                         "period": f"{ds['period'][0]}~{ds['period'][1]}",
                         "test_period": f"{sp['test_start']}~{sp['T']}", "test_n": a["test_r_oc"]["n"],
                         "test_next_day_open_close_avg": a["test_r_oc"]["day_mean"],
                         "excess_vs_all_stock_days": a["full_excess_vs_stockday_base"]} for a in ds["avoid"]]
    except Exception as e:  # noqa: BLE001
        import traceback
        errors.append(f"disclosure: {type(e).__name__}: {e}")
        traceback.print_exc()
        res["disclosure"], res["disclosure_candidates"], res["avoid"] = {"error": str(e)}, [], []
    res["runtime_sec"] = round(time.time() - t0, 1)
    # 정리: 내부 키 제거
    for c in res["discovery"]["targets"].values():
        for r in c.get("near_top5", []):
            r.pop("key", None)
    os.makedirs(OUT_DIR, exist_ok=True)
    jp = os.path.join(OUT_DIR, f"weekly-{RUN_DATE}.json")
    mp = os.path.join(OUT_DIR, f"weekly-{RUN_DATE}.md")
    with open(jp, "w", encoding="utf-8") as fp:
        json.dump(res, fp, ensure_ascii=False, indent=1, default=jdefault)
    with open(mp, "w", encoding="utf-8") as fp:
        fp.write(write_md(res))
    shutil.copyfile(jp, os.path.join(OUT_DIR, "latest.json"))
    shutil.copyfile(mp, os.path.join(OUT_DIR, "latest.md"))
    log(f"saved {jp} / {mp} runtime {res['runtime_sec']}s errors={errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
