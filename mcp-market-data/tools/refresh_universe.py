"""
국내 전 종목 일봉 캐시 갱신.

셋업 스캔이 시장 전체(보통주 약 2,500개)를 보려면 일봉이 미리 받아져 있어야 한다.
MCP 도구 호출은 1분 안팎에 끝나야 해서, 도구가 직접 2,500종목을 받을 수는 없다.
이 스크립트를 예약 작업으로 돌려 .cache/daily 에 쌓아 두고, 스캔은 캐시만 읽는다.

실행 (mcp-market-data 폴더에서, venv 파이썬으로):
  python tools/refresh_universe.py            # 최근 3년치 확보 + 오늘 봉 갱신
  python tools/refresh_universe.py --years 3

한투는 초당 호출 수 제한이 있어서 호출 간격을 두고, 제한에 걸리면 잠시 쉬었다 다시 부른다.
진행 상황은 .cache/refresh_universe.log 에 남는다. 콘솔 출력은 ASCII만 쓴다.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE)
sys.path.insert(0, HERE)

from services import daily_history, kis_api, krx_master, rules_file  # noqa: E402
from config import KIS_APPKEY, KIS_APPSECRET, KIS_BASE_URL  # noqa: E402
from services.token_manager import get_access_token  # noqa: E402

import httpx  # noqa: E402

LOG = os.path.join(HERE, ".cache", "refresh_universe.log")
UNIVERSE_PATH = os.path.join(HERE, ".cache", "universe_kr.json")
MIN_INTERVAL = 0.08   # 초당 약 12회. 한투 한도(초당 20회)의 절반 아래로 둬서 같은 키를 쓰는 루틴과 겹쳐도 버티게 한다
RATE_ERRORS = ("EGW00201", "초당", "rate")

_last = [0.0]
_client = httpx.Client(timeout=20)   # 연결을 재사용한다 (호출마다 새로 맺으면 TLS 연결에만 0.5초 넘게 걸린다)


def _orig_request(path, tr_id, params):
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "authorization": f"Bearer {get_access_token()}",
        "appkey": KIS_APPKEY,
        "appsecret": KIS_APPSECRET,
        "tr_id": tr_id,
        "custtype": "P",
    }
    r = _client.get(f"{KIS_BASE_URL}{path}", params=params, headers=headers)
    r.raise_for_status()
    return r.json()


def _throttled(*args, **kwargs):
    for attempt in range(6):
        wait = MIN_INTERVAL - (time.monotonic() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.monotonic()
        try:
            res = _orig_request(*args, **kwargs)
        except Exception as e:  # 네트워크 오류는 잠시 뒤 재시도
            if attempt == 5:
                raise
            time.sleep(2 + attempt * 2)
            continue
        msg = f"{res.get('msg_cd', '')} {res.get('msg1', '')}"
        if any(k in msg for k in RATE_ERRORS):
            time.sleep(1 + attempt)
            continue
        return res
    return res


kis_api._kis_request = _throttled


def log(msg: str) -> None:
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as fp:
        fp.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")


def universe() -> list[dict]:
    """보통주만: 주권(ST), 단축코드 끝자리 0(우선주 제외), 스팩 제외. ETF·ETN·리츠는 그룹이 달라 빠진다."""
    stocks = krx_master.load()["stocks"]
    out = [
        {"code": v["code"], "name": v["name"], "market": v["market"]}
        for v in stocks.values()
        if v["group"] == "ST" and re.fullmatch(r"\d{5}0", v["code"])
        and "스팩" not in v["name"] and "SPAC" not in v["name"].upper()
    ]
    return sorted(out, key=lambda x: x["code"])


SCAN_PATH = os.path.join(HERE, ".cache", "scan_kr.json")
MIN_TRADE_VALUE = 5e8   # 20일 평균 거래대금 5억 원
MIN_PRICE = 1000


def write_scan() -> dict:
    """캐시된 전 종목 일봉으로 셋업 스캔을 돌려 .cache/scan_kr.json 에 쓴다. scan_kr_setups 도구가 이 파일을 읽는다."""
    from services import setups

    uni = json.load(open(UNIVERSE_PATH, encoding="utf-8"))["stocks"]
    bench, regimes = {}, {}
    for name, code in (("KOSPI", "0001"), ("KOSDAQ", "1001")):
        cache = json.load(open(os.path.join(daily_history.CACHE_DIR, f"index_{code}.json"), encoding="utf-8"))
        bench[name] = {b["date"]: b["close"] for b in cache["bars"]}
        regimes[name] = setups.regime_of(bench[name])
    data, names, markets, missing = {}, {}, {}, 0
    for s in uni:
        try:
            cache = json.load(open(os.path.join(daily_history.CACHE_DIR, f"stock_{s['code']}.json"), encoding="utf-8"))
        except (OSError, ValueError):
            missing += 1
            continue
        data[s["code"]] = cache["bars"][-300:]
        names[s["code"]] = s["name"]
        markets[s["code"]] = s["market"]
    rules = rules_file.load()
    matches = setups.scan("kr", data, {t: bench[m] for t, m in markets.items()},
                          {t: regimes[m] for t, m in markets.items()}, names=names, price_digits=0,
                          min_trade_value=MIN_TRADE_VALUE, min_price=MIN_PRICE)
    # 규칙 파일에서 꺼진 내장 셋업은 뺀다
    matches = [m for m in matches if (rules["builtin"].get(m["setup"]) or {}).get("enabled", True)]
    research = run_research_rules()
    matches += research.get("matches", [])
    last_dates = [b[-1]["date"] for b in data.values() if b]
    signal_date = max(set(last_dates), key=last_dates.count) if last_dates else None
    out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "signal_date": signal_date,
        "universe_size": len(uni),
        "loaded": len(data),
        "missing": missing,
        "filters": {"min_trade_value_avg20": MIN_TRADE_VALUE, "min_price": MIN_PRICE,
                    "excluded": "우선주·스팩·ETF·ETN·리츠"},
        "regime": regimes,
        "rules_file": {"path": rules_file.RULES_PATH, "updated": rules.get("_갱신"),
                       "load_error": rules.get("load_error")},
        "research_rules": research.get("rules", []),
        "research_errors": research.get("errors", [])[:20],
        "matches": matches,
    }
    with open(SCAN_PATH, "w", encoding="utf-8") as fp:
        json.dump(out, fp, ensure_ascii=False)
    log(f"scan: loaded={len(data)} missing={missing} matches={len(matches)} "
        f"research_rules={len(research.get('rules', []))} signal_date={signal_date}")
    return out


def run_research_rules() -> dict:
    """주간 연구가 찾은 규칙(rules/kr-active.json 의 rules)을 .research-venv 의 daily_signals.py 로 적용한다."""
    import subprocess

    if not os.path.exists(rules_file.RESEARCH_PY):
        return {"errors": [f"연구용 파이썬 없음: {rules_file.RESEARCH_PY}"]}
    try:
        p = subprocess.run([rules_file.RESEARCH_PY, rules_file.DAILY_SIGNALS], capture_output=True,
                           timeout=600, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        if p.returncode != 0:
            return {"errors": [f"daily_signals 실패: {p.stderr.decode('utf-8', 'replace')[-300:]}"]}
        return json.loads(p.stdout.decode("utf-8"))
    except Exception as e:  # 연구 규칙이 실패해도 내장 셋업 스캔은 저장한다
        return {"errors": [f"daily_signals 실행 오류: {type(e).__name__}: {e}"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=3)
    ap.add_argument("--limit", type=int, default=0, help="테스트용: 앞에서 N종목만")
    ap.add_argument("--scan-only", action="store_true", help="받지 않고 캐시로 스캔 파일만 다시 만든다")
    args = ap.parse_args()
    if args.scan_only:
        write_scan()
        return 0

    today = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=int(args.years * 365))).strftime("%Y%m%d")
    uni = universe()
    if args.limit:
        uni = uni[: args.limit]
    with open(UNIVERSE_PATH, "w", encoding="utf-8") as fp:
        json.dump({"generated_at": datetime.now().isoformat(timespec="seconds"), "start": start,
                   "stocks": uni}, fp, ensure_ascii=False)
    log(f"start: {len(uni)} stocks, {start}~{today}")

    t0 = time.time()
    ok = fail = calls0 = 0
    for name in ("KOSPI", "KOSDAQ"):
        daily_history.get_history(name, start, today)
    for i, s in enumerate(uni, 1):
        try:
            rows, meta = daily_history.get_history(s["code"], start, today)
            ok += 1
            calls0 += meta["fetch_calls"]
        except Exception as e:
            fail += 1
            log(f"fail {s['code']} {s['name']}: {type(e).__name__}: {str(e)[:120]}")
        if i % 100 == 0:
            log(f"progress {i}/{len(uni)} ok={ok} fail={fail} calls={calls0} elapsed={time.time() - t0:.0f}s")
    log(f"done: ok={ok} fail={fail} calls={calls0} elapsed={time.time() - t0:.0f}s")
    if not args.limit:
        write_scan()
    print(f"done ok={ok} fail={fail} elapsed={time.time() - t0:.0f}s")
    return 0 if fail < max(5, len(uni) // 50) else 1


if __name__ == "__main__":
    sys.exit(main())
