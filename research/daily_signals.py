"""
규칙 파일(stock-reports/rules/kr-active.json)의 "rules"(주간 연구가 찾은 지표 조건 규칙)를
전 종목의 마지막 완결 일봉에 적용해 오늘 신호를 낸다. 결과 JSON을 stdout으로 출력한다.

tools/refresh_universe.py 의 write_scan()이 스캔 파일을 만들 때 이 스크립트를 .research-venv 로 불러 합친다.
지표 계산은 주간 연구와 같은 features.py 를 쓴다 (찾을 때와 쓸 때 계산이 같아야 규칙이 의미가 있다).

실행: .research-venv\\Scripts\\python.exe research\\daily_signals.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

import features as F  # noqa: E402


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    rules = [r for r in F.load_rules().get("rules", []) if r.get("status", "active") == "active"]
    out = {"rules": [{"id": r["id"], "label": r.get("label"), "conditions": r["conditions"],
                      "entry": r.get("entry"), "exit": r.get("exit"), "evidence": r.get("evidence")} for r in rules],
           "matches": [], "errors": []}
    if not rules:
        print(json.dumps(out, ensure_ascii=False))
        return 0
    idx = F.load_index()
    for s in F.load_universe():
        try:
            a = F.stock_arrays(F.load_bars(f"stock_{s['code']}.json"), s["market"], idx)
        except (OSError, ValueError) as e:
            out["errors"].append(f"{s['code']}: {type(e).__name__}")
            continue
        if a is None or not F.tradable(a)[-1]:
            continue
        X = a["X"][-1:]
        for r in rules:
            if not F.match(X, r["conditions"])[0]:
                continue
            hold = int((r.get("exit") or {}).get("max_hold_days") or 1)
            close, atr = float(a["c"][-1]), float(a["atr14"][-1])
            feats = {k: round(float(X[0, F.FEATS.index(k)]), 2) for k in
                     dict.fromkeys([c["feature"] for c in r["conditions"]] + ["ret1", "ret5", "c_ma20", "vr1", "atr_pct"])}
            out["matches"].append({
                "ticker": s["code"], "name": s["name"], "setup": r["id"], "setup_label": r.get("label"),
                "signal_date": str(a["date"][-1]), "regime_ok": True,
                "close": int(round(close)), "atr14": int(round(atr)) if not np.isnan(atr) else None,
                "entry": {"type": "open", "desc": "다음 거래일 시가"},
                "stop": "없음 (연구 조건)", "target": "없음 (연구 조건)",
                "max_hold_days": hold,
                "exit": f"{hold}거래일째 종가" if hold > 1 else "진입일 종가",
                "ledger_scenario": {"id": r["id"], "type": "open", "max_hold_days": hold},
                "features": feats,
                "trade_value": int(a["c"][-1] * a["v"][-1]),
                "trade_value_avg20": int(a["tv20"][-1]),
            })
    out["matches"].sort(key=lambda m: -m["trade_value"])
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
