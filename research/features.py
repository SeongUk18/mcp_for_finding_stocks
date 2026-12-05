"""
국장 일봉 지표 — 규칙 탐색(weekly_research, discover_rules)과 매일 스캔(daily_signals)이 같은 계산을 쓰도록 모은 모듈.

모든 지표는 그날 종가까지의 정보만 쓴다. 규칙 조건은 {"feature": 이름, "op": ">="|"<="|"==", "value": 수}의 목록이다.
numpy만 쓴다 (.research-venv).
"""
from __future__ import annotations

import json
import os

import numpy as np

np.seterr(all="ignore")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "mcp-market-data", ".cache")
REPORTS = os.path.join(os.path.dirname(ROOT), "stock-reports")
RULES_PATH = os.environ.get("PICKBOT_RULES") or os.path.join(REPORTS, "rules", "kr-active.json")

COST = 0.45          # 왕복 비용 + 슬리피지 (%)
MIN_TV = 5e8         # 20일 평균 거래대금
MIN_PX = 1000
LIMIT_UP_FILL = 1.295  # 다음 날 시가가 전일 종가의 이 배수 이상이면 체결 불가로 본다

FEATS = ["ret1", "ret3", "ret5", "ret10", "ret20", "ret60", "gap", "body", "clpos", "upshadow", "range",
         "vr1", "vr3", "vr5", "tv20_log", "px_log", "c_ma5", "c_ma20", "c_ma60", "c_ma120", "ma_align",
         "from52h", "from52l", "atr_pct", "atr_ratio", "rsi14", "surge20", "surge60", "since_surge", "maxret20",
         "upstreak", "rs5", "rs20", "idx_ret1", "idx_c_ma20", "kosdaq"]
FEAT_DESC = {
    "ret1": "1일 수익률(%)", "ret3": "3일 수익률(%)", "ret5": "5일 수익률(%)", "ret10": "10일 수익률(%)",
    "ret20": "20일 수익률(%)", "ret60": "60일 수익률(%)", "gap": "시가 갭(%)", "body": "몸통 종가/시가(%)",
    "clpos": "종가 위치 0~1 (1=고가 마감)", "upshadow": "윗꼬리 비율 0~1", "range": "고저 폭/전일 종가(%)",
    "vr1": "거래량/직전 20일 평균", "vr3": "3일 평균 거래량/그 전 20일 평균", "vr5": "5일 평균 거래량/직전 20일 평균",
    "tv20_log": "log10(20일 평균 거래대금)", "px_log": "log10(종가)", "c_ma5": "종가의 5일선 대비(%)",
    "c_ma20": "종가의 20일선 대비(%)", "c_ma60": "종가의 60일선 대비(%)", "c_ma120": "종가의 120일선 대비(%)",
    "ma_align": "5>20>60 정배열 1/0", "from52h": "250일 최고 종가 대비(%)", "from52l": "250일 최저 종가 대비(%)",
    "atr_pct": "ATR14/종가(%)", "atr_ratio": "ATR5/ATR20", "rsi14": "RSI14", "surge20": "20일 내 +15% 급등 일수",
    "surge60": "60일 내 +15% 급등 일수", "since_surge": "마지막 +15% 급등 뒤 경과일(최대 60)",
    "maxret20": "20일 내 최대 1일 상승률(%)", "upstreak": "연속 상승 일수", "rs5": "지수 대비 5일 초과수익(%p)",
    "rs20": "지수 대비 20일 초과수익(%p)", "idx_ret1": "소속 지수 1일 수익률(%)",
    "idx_c_ma20": "소속 지수의 20일선 대비(%)", "kosdaq": "코스닥 1/코스피 0",
}


def load_bars(name: str) -> list[dict]:
    with open(os.path.join(CACHE, "daily", name), encoding="utf-8") as fp:
        return json.load(fp)["bars"]


def load_universe() -> list[dict]:
    with open(os.path.join(CACHE, "universe_kr.json"), encoding="utf-8") as fp:
        return json.load(fp)["stocks"]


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


def load_index() -> dict[str, dict[str, tuple]]:
    """시장 → {날짜: (지수 종가, 1일 수익률, 20일선 대비)}"""
    idx = {}
    for m, code in (("KOSPI", "0001"), ("KOSDAQ", "1001")):
        b = load_bars(f"index_{code}.json")
        d = [x["date"] for x in b]
        cl = np.array([x["close"] for x in b], float)
        ma20 = sma(cl, 20)
        r1 = np.r_[np.nan, cl[1:] / cl[:-1] - 1] * 100
        idx[m] = {dd: (cl[i], r1[i], (cl[i] / ma20[i] - 1) * 100) for i, dd in enumerate(d)}
    return idx


def stock_arrays(bars: list[dict], market: str, idx: dict) -> dict | None:
    """한 종목의 지표 행렬(행=날짜, 열=FEATS)과 가격 배열. 130봉 미만이면 None."""
    b = [x for x in bars if x.get("close") and x.get("open") and x.get("high") and x.get("low")]
    if len(b) < 130:
        return None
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
    v3, v5 = sma(v, 3), sma(v, 5)
    vprior20 = np.r_[np.full(3, np.nan), sma(v, 20)[:-3]]
    tv20 = sma(c * v, 20)
    ma5, ma20, ma60, ma120 = sma(c, 5), sma(c, 20), sma(c, 60), sma(c, 120)
    hi250 = rolling(c, 250, np.max) if n >= 250 else np.full(n, np.nan)
    lo250 = rolling(c, 250, np.min) if n >= 250 else np.full(n, np.nan)
    hi250 = np.where(np.isnan(hi250), rolling(c, 60, np.max), hi250)
    lo250 = np.where(np.isnan(lo250), rolling(c, 60, np.min), lo250)
    dlt = np.r_[0, np.diff(c)]
    g, l_ = sma(np.maximum(dlt, 0), 14), sma(np.maximum(-dlt, 0), 14)
    rsi = np.where(l_ > 0, 100 - 100 / (1 + g / np.where(l_ > 0, l_, 1)), 100.0)
    surge = (r1 >= 15).astype(float)
    surge20, surge60 = rolling(surge, 20, np.sum), rolling(surge, 60, np.sum)
    maxret20 = rolling(np.nan_to_num(r1), 20, np.max)
    since = np.full(n, 60.0)
    last = -999
    up = np.zeros(n)
    for i in range(n):
        if surge[i]:
            last = i
        since[i] = min(60, i - last)
        if i and c[i] > c[i - 1]:
            up[i] = up[i - 1] + 1
    ix = idx[market if market in idx else "KOSPI"]
    nan3 = (np.nan,) * 3
    ic = np.array([ix.get(dd, nan3)[0] for dd in d], float)
    ir1 = np.array([ix.get(dd, nan3)[1] for dd in d], float)
    icm = np.array([ix.get(dd, nan3)[2] for dd in d], float)

    def iret(k):
        return np.r_[np.full(k, np.nan), ic[k:] / ic[:-k] - 1] * 100

    rng = h - lo
    X = np.column_stack([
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
        np.full(n, 1.0 if market == "KOSDAQ" else 0.0),
    ])
    return {"date": d, "o": o, "h": h, "l": lo, "c": c, "v": v, "pc": pc, "atr14": atr14, "tv20": tv20, "X": X}


def labels(a: dict) -> dict:
    """다음 거래일(D+1) 진입 기준 결과. 모두 비용 차감(%). 상한가 시가면 체결 불가(nan)."""
    o, h, c, pc = a["o"], a["h"], a["c"], a["pc"]
    o1, h1, c1 = np.r_[o[1:], np.nan], np.r_[h[1:], np.nan], np.r_[c[1:], np.nan]
    c3 = np.r_[c[3:], np.full(3, np.nan)]
    c5 = np.r_[c[5:], np.full(5, np.nan)]
    fill = o1 < c * LIMIT_UP_FILL
    return {
        "r_oc": np.where(fill, (c1 / o1 - 1) * 100 - COST, np.nan),   # D+1 시가 → D+1 종가
        "r_o3": np.where(fill, (c3 / o1 - 1) * 100 - COST, np.nan),   # D+1 시가 → D+3 종가
        "r_o5": np.where(fill, (c5 / o1 - 1) * 100 - COST, np.nan),   # D+1 시가 → D+5 종가
        "up15": (h1 >= c * 1.15).astype(float),
    }


def tradable(a: dict) -> np.ndarray:
    return (a["tv20"] >= MIN_TV) & (a["c"] >= MIN_PX)


def match(X: np.ndarray, conditions: list[dict]) -> np.ndarray:
    m = np.ones(len(X), bool)
    for cnd in conditions:
        j = FEATS.index(cnd["feature"])
        col, e = X[:, j], float(cnd["value"])
        op = cnd["op"]
        m &= (col >= e) if op == ">=" else (col <= e) if op == "<=" else (col == e)
    return m & ~np.isnan(X).any(axis=1)


def load_rules() -> dict:
    with open(RULES_PATH, encoding="utf-8") as fp:
        return json.load(fp)
