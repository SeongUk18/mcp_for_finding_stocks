"""
공시 이벤트 후보 — 전 종목 공시 연구(research/disclosure_study.py, 2024-05~2026-11, 비용 0.45% 차감)에서
표본 내·검증·시험(2026) 세 구간 모두 플러스였던 조합만 찾는다.

  buyback: 주요사항보고서(자기주식취득결정) — 신탁계약이 아닌 직접 취득 — 이 나왔고,
           공시 직전 완결 일봉 종가가 20일선보다 2.6% 이상 아래인 종목. 다음 거래일 시가 진입.
           다음 거래일 시가→종가 평균: 학습 +1.96%(50건) / 검증 +0.96%(18건) / 시험 +1.21%(70건)
           같은 공시라도 20일선 위 종목은 시험 구간 -0.52%로 효과가 없었다.
  필터는 연구와 같다: 20일 평균 거래대금 5억 원 이상, 종가 1,000원 이상.
표본이 작다(거래일당 약 0.3건). 생존 편향(상장폐지 종목 누락)이 있다.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from services import daily_history, dart_api, rules_file

BUYBACK_REPORT = "자기주식취득결정"
BUYBACK_MAX_C_MA20 = -2.6
MIN_TRADE_VALUE = 5e8
MIN_PRICE = 1000
BUYBACK_BACKTEST = {"next_day_open_to_close_avg_pct": {"train": 1.96, "valid": 0.96, "test_2026": 1.21},
                    "open_to_3day_close_avg_pct": {"train": 3.4, "valid": 1.0, "test_2026": 1.3},
                    "trades": {"train": 50, "valid": 18, "test_2026": 70}}


def _list_major_reports(days: int) -> list[dict[str, Any]]:
    """최근 days일 주요사항보고서(pblntf_ty=B) 최종본."""
    end = datetime.now()
    start = end - timedelta(days=days)
    params = {"bgn_de": start.strftime("%Y%m%d"), "end_de": end.strftime("%Y%m%d"),
              "pblntf_ty": "B", "last_reprt_at": "Y", "page_count": "100"}
    rows: list[dict[str, Any]] = []
    for page in range(1, 11):
        data = dart_api._get("list.json", {**params, "page_no": str(page)})
        rows.extend(data.get("list") or [])
        if page >= int(data.get("total_page") or 1):
            break
    return rows


def buyback_candidates(last_bar_date: str, days: int = 5) -> dict[str, Any]:
    """
    last_bar_date(YYYYMMDD, 마지막 완결 일봉) 당일 또는 그 뒤에 접수된 직접 자사주 취득 공시 중
    조건에 맞는 종목. 진입은 last_bar_date 다음 거래일 시가다. 그 전 공시는 진입일이 지나 뺀다.
    """
    spec = rules_file.builtin("buyback")
    if not spec.get("enabled", True):
        return {"rule": "buyback", "enabled": False, "note": "규칙 파일에서 꺼져 있음", "matches": [], "skipped": []}
    max_c_ma20 = float(spec.get("max_c_ma20", BUYBACK_MAX_C_MA20))
    hold = int(spec.get("max_hold_days", 3))
    out: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    rows = _list_major_reports(days)
    seen: set[str] = set()
    for r in rows:
        name = (r.get("report_nm") or "").replace(" ", "")
        code = (r.get("stock_code") or "").strip()
        rcept_dt = r.get("rcept_dt") or ""
        if BUYBACK_REPORT not in name or "신탁" in name or not code or rcept_dt < last_bar_date or code in seen:
            continue
        seen.add(code)
        base = {"ticker": code, "name": r.get("corp_name"), "rcept_dt": rcept_dt,
                "report": (r.get("report_nm") or "").strip(), "url": dart_api.VIEWER + (r.get("rcept_no") or "")}
        start = (datetime.strptime(rcept_dt, "%Y%m%d") - timedelta(days=60)).strftime("%Y%m%d")
        try:
            bars, _ = daily_history.get_history(code, start, rcept_dt)
        except Exception as e:
            skipped.append({**base, "reason": f"일봉 조회 실패 {type(e).__name__}"})
            continue
        bars = [b for b in bars if b.get("close") and b["date"] <= rcept_dt]
        if len(bars) < 20:
            skipped.append({**base, "reason": "일봉 20개 미만"})
            continue
        last = bars[-1]
        close = float(last["close"])
        ma20 = sum(float(b["close"]) for b in bars[-20:]) / 20
        c_ma20 = (close / ma20 - 1) * 100
        tv20 = sum(float(b["close"]) * float(b.get("volume") or 0) for b in bars[-20:]) / 20
        info = {**base, "signal_bar_date": last["date"], "close": int(close), "close_vs_ma20_pct": round(c_ma20, 2),
                "trade_value_avg20": round(tv20)}
        if tv20 < MIN_TRADE_VALUE or close < MIN_PRICE:
            skipped.append({**info, "reason": "거래대금·가격 필터 미달"})
            continue
        if c_ma20 > max_c_ma20:
            skipped.append({**info, "reason": f"20일선 대비 {c_ma20:+.1f}% (조건 {max_c_ma20}% 이하 아님)"})
            continue
        out.append({**info,
                    "entry": {"type": "open", "desc": "다음 거래일 시가"},
                    "exit": f"{hold}거래일째 종가 (연구에 손절·목표 없음)",
                    "ledger_scenario": {"id": "buyback", "type": "open", "max_hold_days": hold}})
    return {"rule": f"직접 자사주 취득 공시 + 직전 종가가 20일선 {max_c_ma20}% 이하 → 다음 거래일 시가 매수, 최대 {hold}거래일",
            "backtest": spec.get("evidence") or BUYBACK_BACKTEST,
            "since": last_bar_date,
            "matches": out,
            "skipped": skipped}
