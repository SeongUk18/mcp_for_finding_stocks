"""
주간 데이터 증분 갱신 (weekly_research.py 앞 단계). mcp-market-data\\.venv 파이썬으로 실행한다.

1) 수급(KIS FHPTJ04160001): universe 종목마다 캐시 마지막 날짜 이후 행만 받아 덧붙인다
   (fetch_investor_history.fetch_incremental). 캐시가 없는 종목(신규 상장 등)은 전체를 받는다.
   요청은 tools/refresh_universe.py의 간격 제한 함수(_throttled)를 그대로 쓴다(MIN_INTERVAL 0.12초, 단일 스레드).
2) DART 공시 목록: 시장구분별 마지막 캐시 날짜부터 오늘까지 (fetch_disclosures.update_incremental).
3) DART 본문: 최근 21일 접수분 중 본문이 없는 수주·실적·자사주 공시만 받고 전체 재파싱 (fetch_details.update).
   DART 호출은 단일 프로세스·0.8초 간격, 본문 최대 1,500회 — 일일 한도(2만 회)보다 훨씬 적게.

재시작 안전: 종목별 파일을 원자적으로 쓰고, 이미 최신인 종목은 호출하지 않는다.
로그: mcp-market-data\\.cache\\weekly_update.log, 결과 요약: .cache\\weekly_update_status.json (주간 연구가 읽는다)
종료 코드: 모든 단계 성공 0, 하나라도 실패 1 (실패해도 다음 단계는 진행한다).

실행: mcp-market-data\\.venv\\Scripts\\python.exe research\\weekly_update_data.py [--skip-flow] [--skip-dart] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MCP = os.path.join(ROOT, "mcp-market-data")
sys.path.insert(0, HERE)
sys.path.insert(0, MCP)
LOG = os.path.join(MCP, ".cache", "weekly_update.log")
STATUS = os.path.join(MCP, ".cache", "weekly_update_status.json")


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line.encode("ascii", "replace").decode(), flush=True)
    with open(LOG, "a", encoding="utf-8") as fp:
        fp.write(line + "\n")


def step_flow(limit: int) -> dict:
    sys.path.insert(0, os.path.join(MCP, "tools"))
    import refresh_universe as ru  # noqa: E402  (os.chdir + kis_api 간격 제한 패치)
    import fetch_investor_history as fih  # noqa: E402

    ru.MIN_INTERVAL = 0.12

    def req(params):
        return ru._throttled(fih.PATH, fih.TR_ID, params)

    fih.request = req   # fetch_one / fetch_incremental 모두 이 함수를 쓴다
    now = datetime.now()
    today = now.strftime("%Y%m%d")
    # 장 마감 후 확정치가 나오기 전(18시 전)이면 오늘 행은 받지 않는다
    max_date = today if now.hour >= 18 else (now - timedelta(days=1)).strftime("%Y%m%d")
    uni = json.load(open(os.path.join(MCP, ".cache", "universe_kr.json"), encoding="utf-8"))["stocks"]
    codes = [s["code"] for s in uni][: limit or None]
    stat = {"ok": 0, "uptodate": 0, "new": 0, "partial": 0, "fail": 0, "rows_added": 0, "calls": 0}
    t0 = time.time()
    for i, code in enumerate(codes, 1):
        try:
            st, pages, added = fih.fetch_incremental(code, today, max_date)
        except Exception as e:  # noqa: BLE001
            st, pages, added = f"fail:{type(e).__name__}: {str(e)[:100]}", 0, 0
        key = st.split(":")[0]
        stat[key] = stat.get(key, 0) + 1
        stat["rows_added"] += added
        stat["calls"] += pages
        if key in ("fail", "partial"):
            log(f"flow {key} {code}: {st}")
        if i % 250 == 0:
            log(f"flow progress {i}/{len(codes)} {stat} {time.time() - t0:.0f}s")
    stat["max_date"] = max_date
    stat["sec"] = round(time.time() - t0)
    log(f"flow done {stat}")
    return stat


def step_dart() -> dict:
    import fetch_disclosures as fd  # noqa: E402
    import fetch_details as fdt  # noqa: E402

    out = {}
    t0 = time.time()
    out["list"] = fd.update_incremental(date.today())
    log(f"dart list {out['list']}")
    since = (date.today() - timedelta(days=21)).strftime("%Y%m%d")
    out["details"] = fdt.update(since, max_calls=1500, pause=0.8)
    log(f"dart details {out['details']}")
    out["sec"] = round(time.time() - t0)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-flow", action="store_true")
    ap.add_argument("--skip-dart", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    log("weekly update start")
    status = {"started_at": datetime.now().isoformat(timespec="seconds"), "steps": {}, "errors": []}
    for name, fn, skip in (("flow", lambda: step_flow(args.limit), args.skip_flow), ("dart", step_dart, args.skip_dart)):
        if skip:
            status["steps"][name] = "skipped"
            continue
        try:
            status["steps"][name] = fn()
        except BaseException as e:  # noqa: BLE001  (SystemExit 포함 — 다음 단계는 계속)
            status["errors"].append(f"{name}: {type(e).__name__}: {e}")
            log(f"{name} FAILED: {traceback.format_exc()}")
    det = (status["steps"].get("dart") or {}) if isinstance(status["steps"].get("dart"), dict) else {}
    if det.get("details", {}).get("error"):
        status["errors"].append(f"dart details: {det['details']['error']}")
    fl = status["steps"].get("flow")
    parts = []
    if isinstance(fl, dict):
        parts.append(f"수급 +{fl['rows_added']}행(실패 {fl.get('fail', 0)}·부분 {fl.get('partial', 0)}, 호출 {fl['calls']})")
    if det:
        parts.append(f"DART 목록 +{det['list']['added']}건 · 본문 {det['details']['calls']}건")
    if status["errors"]:
        parts.append("오류: " + " / ".join(status["errors"]))
    status["summary"] = ", ".join(parts) or "건너뜀"
    status["finished_at"] = datetime.now().isoformat(timespec="seconds")
    with open(STATUS, "w", encoding="utf-8") as fp:
        json.dump(status, fp, ensure_ascii=False, indent=1)
    log(f"weekly update end: {status['summary']}")
    return 1 if status["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
