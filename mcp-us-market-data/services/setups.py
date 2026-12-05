"""
셋업 스캔 — 백테스트로 기대값이 양수였던 진입 유형만 찾는다.

국장 (2026-12 전 종목 재검증: 2,484종목, 신호 2024-12~2026-11, 20일 평균 거래대금 5억↑·1,000원↑, 비용 0.45% 차감):
  신호는 t일 종가로 계산하고 진입은 t+1일. 청산은 손절 1.5 ATR · 목표 3 ATR · 5거래일.
  - dip (상승 추세 중 급락 뒤 추가 눌림): +0.23%/거래(4,979건, 표본 내 +0.36 · 표본 외 +0.16, 지수 국면 상·하 모두 플러스).
    같은 기간 조건 없이 매일 산 기준선은 -0.53%. 약한 우위다(t 1.4).
  - high_pullback(-0.30%)·breakout_pullback(-0.10%)은 대형주 90개에서만 플러스였고 전 종목에서는 손실이라 국장에서 뺐다.
  같은 재검증에서 급등 다음 날 추격(-1.06%)·급등 감시 종목 시가 매수(-1.62%)는 분명한 손실이었다.
  분봉(장중 진입)·수급·공시 연구 결과는 research/out/ 에 있다. 공시 이벤트 후보는 services/events.py.
미장: 2026-11 대형·유동성 상위 고정 종목군 약 4년 조사 값 그대로다(전 종목 재검증은 아직 안 했다).

조건 수치는 조사 때 쓴 값 그대로다. 바꾸려면 다시 백테스트해서 표본 외까지 확인해야 한다.
이 파일은 mcp-market-data와 mcp-us-market-data에 같은 내용으로 들어 있다.
"""
from __future__ import annotations

from statistics import mean
from typing import Any

from services import backtest

STOP_ATR = 1.5
TARGET_ATR = 3.0
MAX_HOLD_DAYS = 5
MIN_BARS = 130

# 미장 스캔 기본 종목군. 국장은 전 종목(tools/refresh_universe.py)을 본다.
UNIVERSE = {
    "us": """AAPL MSFT NVDA AMZN GOOGL META TSLA AVGO AMD NFLX CRM ORCL ADBE INTC QCOM MU AMAT LRCX KLAC TXN CSCO IBM NOW
PANW CRWD SNOW PLTR NET DDOG SHOP UBER ABNB COIN PYPL JPM BAC GS MS WFC C V MA AXP UNH LLY JNJ PFE MRK ABBV TMO ISRG
XOM CVX COP SLB CAT DE BA GE HON LMT RTX UPS FDX WMT COST HD LOW TGT NKE SBUX MCD DIS CMCSA T VZ KO PEP PG MRVL ANET
SMCI DELL ZS MDB TEAM ROKU DASH RBLX MRNA GILD AMGN REGN VRTX F GM""".split(),
}


def _c(feature: str, op: str, value: Any) -> dict[str, Any]:
    return {"feature": feature, "op": op, "value": value}


# entry_atr: None이면 다음 거래일 시가 진입, 숫자면 신호일 종가에서 그만큼(ATR 배수) 아래 지정가
SETUPS: dict[str, dict[str, dict[str, Any]]] = {
    "kr": {
        "dip": {
            "label": "상승 추세 중 급락 뒤 추가 눌림",
            "conditions": [_c("ret_5d", "<=", -8), _c("close_vs_ma60", ">=", 0)],
            "entry_atr": 0.5, "needs_regime_up": False,
            "backtest": {"trades": 4979, "win_rate_pct": 46, "avg_return_pct": 0.23,
                         "in_sample_avg": 0.36, "out_of_sample_avg": 0.16, "baseline_avg": -0.53,
                         "regime_up_avg": 0.30, "regime_down_avg": 0.15, "scope": "전 종목 2024-12~2026-11"},
        },
    },
    "us": {
        "dip": {
            "label": "상승 추세 중 급락 뒤 추가 눌림",
            "conditions": [_c("ret_5d", "<=", -8), _c("close_vs_ma60", ">=", 0)],
            "entry_atr": 0.5, "needs_regime_up": False,
            "backtest": {"trades": 218, "win_rate_pct": 60, "avg_return_pct": 2.03,
                         "in_sample_avg": 1.18, "out_of_sample_avg": 2.99, "baseline_avg": 0.33},
        },
        "high_pullback": {
            "label": "신고가권 정배열 종목의 음봉 눌림 (깊은 지정가)",
            "conditions": [_c("pct_from_52w_high", "between", [-8, -1]), _c("ma_aligned", "==", 1),
                           _c("ret_1d", "<", 0), _c("close_vs_ma20", ">", 0)],
            "entry_atr": 1.0, "needs_regime_up": True,
            "backtest": {"trades": 1016, "win_rate_pct": 53, "avg_return_pct": 0.63,
                         "in_sample_avg": 0.66, "out_of_sample_avg": 0.56, "baseline_avg": 0.26,
                         "regime_up_avg": 0.79, "regime_down_avg": 0.07},
        },
    },
}


def add_extra_features(bars: list[dict[str, Any]], feats: list[dict[str, Any]]) -> None:
    """backtest 엔진에 없는 피처. new_high = 오늘 종가가 직전 250일 종가 최고 이상."""
    closes = [float(b["close"]) for b in bars]
    for k, f in enumerate(feats):
        f["new_high"] = 1 if k >= 120 and closes[k] >= max(closes[max(0, k - 249):k]) else 0


def regime_of(bench_closes_by_date: dict[str, float]) -> dict[str, Any]:
    """지수 종가가 자기 20일선 위인지."""
    dates = sorted(bench_closes_by_date)
    if len(dates) < 20:
        return {"up": None}
    closes = [bench_closes_by_date[d] for d in dates]
    ma20 = mean(closes[-20:])
    return {"date": dates[-1], "close": round(closes[-1], 2), "ma20": round(ma20, 2),
            "vs_ma20_pct": round((closes[-1] / ma20 - 1) * 100, 2), "up": closes[-1] > ma20}


def _match(f: dict[str, Any], conditions: list[dict[str, Any]]) -> bool:
    return backtest._match(f, conditions)


def scan(
    market: str,
    data: dict[str, list[dict[str, Any]]],
    bench_by_ticker: dict[str, dict[str, float]],
    regime_by_ticker: dict[str, dict[str, Any]],
    names: dict[str, str] | None = None,
    price_digits: int = 0,
    min_trade_value: float | None = None,
    min_price: float | None = None,
) -> list[dict[str, Any]]:
    """
    종목별 최신 봉에서 셋업 조건을 확인하고, 진입·손절·목표 계획과 채점 원장용 시나리오를 붙인다.
    min_trade_value(20일 평균 거래대금)·min_price(종가)에 못 미치는 종목은 건너뛴다.
    """
    names = names or {}
    out: list[dict[str, Any]] = []

    def px(v: float) -> float | int:
        return int(round(v)) if price_digits == 0 else round(v, price_digits)

    for ticker, bars in data.items():
        bars = [b for b in bars if b.get("close")]
        if len(bars) < MIN_BARS:
            continue
        feats = backtest.compute_features(bars, bench_by_ticker.get(ticker))
        add_extra_features(bars, feats)
        f, last = feats[-1], bars[-1]
        atr = f.get("atr")
        if not atr:
            continue
        tv20 = sum(float(b["close"]) * float(b.get("volume") or 0) for b in bars[-20:]) / 20
        if (min_trade_value and tv20 < min_trade_value) or (min_price and float(last["close"]) < min_price):
            continue
        regime = regime_by_ticker.get(ticker) or {}
        for key, spec in SETUPS[market].items():
            if not _match(f, spec["conditions"]):
                continue
            close = float(last["close"])
            if spec["entry_atr"] is None:
                entry = {"type": "open", "desc": "다음 거래일 시가"}
                scenario = {"id": key, "type": "open"}
            else:
                price = px(close - spec["entry_atr"] * atr)
                entry = {"type": "limit", "price": price,
                         "desc": f"다음 거래일 지정가 (신호일 종가 - ATR {spec['entry_atr']}배). 닿지 않으면 미진입"}
                scenario = {"id": key, "type": "limit", "price": price}
            scenario.update({"stop_offset": px(STOP_ATR * atr), "t1_offset": px(TARGET_ATR * atr),
                             "max_hold_days": MAX_HOLD_DAYS})
            regime_ok = (not spec["needs_regime_up"]) or bool(regime.get("up"))
            out.append({
                "ticker": ticker,
                "name": names.get(ticker),
                "setup": key,
                "setup_label": spec["label"],
                "signal_date": last["date"],
                "regime_ok": regime_ok,
                "close": px(close),
                "atr14": px(atr),
                "entry": entry,
                "stop": f"진입가 - {px(STOP_ATR * atr)} (ATR {STOP_ATR}배)",
                "target": f"진입가 + {px(TARGET_ATR * atr)} (ATR {TARGET_ATR}배)",
                "max_hold_days": MAX_HOLD_DAYS,
                "ledger_scenario": scenario,
                "features": {k: (round(f[k], 2) if isinstance(f.get(k), float) else f.get(k)) for k in (
                    "ret_1d", "ret_5d", "ret_20d", "rs_20d", "volume_ratio_avg20", "close_vs_ma5", "close_vs_ma20",
                    "close_vs_ma60", "ma_aligned", "pct_from_52w_high", "atr_pct", "rsi14")},
                "trade_value": f.get("trade_value"),
                "trade_value_avg20": round(tv20),
            })
    out.sort(key=lambda m: (not m["regime_ok"], -(m["trade_value"] or 0)))
    return out


def describe(market: str) -> dict[str, Any]:
    return {key: {"label": s["label"],
                  "entry": "다음 거래일 시가" if s["entry_atr"] is None else f"신호일 종가 - ATR {s['entry_atr']}배 지정가",
                  "needs_regime_up": s["needs_regime_up"], "backtest": s["backtest"]}
            for key, s in SETUPS[market].items()}
