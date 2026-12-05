"""
종목별 투자자(외국인·기관·개인 등) 일별 순매수 이력 수집 (KIS FHPTJ04160001).

전 종목(universe_kr.json)에 대해 20261202부터 30거래일씩 뒤로 넘기며 20240501까지 받는다.
종목별로 mcp-market-data/.cache/investor/{code}.json 에 원자적으로 저장하고, 끝난 종목은 건너뛴다(재시작 안전).
일봉 캐시와 날짜·종가를 대조해 어긋나는 행은 버리고 개수를 센다.

호출 간격 0.15초(초당 약 6~7회) — 같은 계정으로 분봉 수집이 동시에 돌고 있어 한도(초당 20회)를 나눠 쓴다.
요청 함수는 tools/refresh_universe.py 의 패턴(지속 httpx 연결, 간격 제한, EGW00201 재시도)을 그대로 쓰되
여러 스레드가 하나의 간격 제한을 공유하도록 잠금을 둔다.

실행 (mcp-market-data 폴더의 venv 파이썬):
  .venv\\Scripts\\python.exe ..\\research\\fetch_investor_history.py [--limit N] [--workers 3]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MKT = os.path.join(ROOT, "mcp-market-data")
os.chdir(MKT)
sys.path.insert(0, MKT)

from config import KIS_APPKEY, KIS_APPSECRET, KIS_BASE_URL  # noqa: E402
from services.token_manager import get_access_token  # noqa: E402

import httpx  # noqa: E402

OUT_DIR = os.path.join(MKT, ".cache", "investor")
DAILY_DIR = os.path.join(MKT, ".cache", "daily")
LOG = os.path.join(OUT_DIR, "fetch.log")
START_DATE, STOP_DATE = "20261202", "20240501"
PATH = "/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily"
TR_ID = "FHPTJ04160001"
MIN_INTERVAL = 0.15
RATE_ERRORS = ("EGW00201", "초당", "rate")

# 저장할 필드: 순매수 수량(_qty/_vol)과 순매수 금액(_pbmn, 백만원) — 매도·매수 총량은 버린다
KEEP = ["stck_bsop_date", "stck_clpr", "stck_oprc", "stck_hgpr", "stck_lwpr", "acml_vol", "acml_tr_pbmn",
        "frgn_ntby_qty", "frgn_reg_ntby_qty", "frgn_nreg_ntby_qty", "prsn_ntby_qty", "orgn_ntby_qty",
        "scrt_ntby_qty", "ivtr_ntby_qty", "pe_fund_ntby_vol", "bank_ntby_qty", "insu_ntby_qty", "mrbn_ntby_qty",
        "fund_ntby_qty", "etc_ntby_qty", "etc_corp_ntby_vol", "etc_orgt_ntby_vol",
        "frgn_ntby_tr_pbmn", "frgn_reg_ntby_pbmn", "frgn_nreg_ntby_pbmn", "prsn_ntby_tr_pbmn", "orgn_ntby_tr_pbmn",
        "scrt_ntby_tr_pbmn", "ivtr_ntby_tr_pbmn", "pe_fund_ntby_tr_pbmn", "bank_ntby_tr_pbmn", "insu_ntby_tr_pbmn",
        "mrbn_ntby_tr_pbmn", "fund_ntby_tr_pbmn", "etc_ntby_tr_pbmn"]

_client = httpx.Client(timeout=20)
_lock = threading.Lock()
_last = [0.0]
_log_lock = threading.Lock()
_calls = [0]


def log(msg: str) -> None:
    with _log_lock:
        with open(LOG, "a", encoding="utf-8") as fp:
            fp.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")


def _raw(params):
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "authorization": f"Bearer {get_access_token()}",
        "appkey": KIS_APPKEY, "appsecret": KIS_APPSECRET, "tr_id": TR_ID, "custtype": "P",
    }
    r = _client.get(f"{KIS_BASE_URL}{PATH}", params=params, headers=headers)
    r.raise_for_status()
    return r.json()


def request(params):
    res = None
    for attempt in range(8):
        with _lock:   # 모든 스레드가 하나의 간격 제한을 공유한다
            wait = MIN_INTERVAL - (time.monotonic() - _last[0])
            if wait > 0:
                time.sleep(wait)
            _last[0] = time.monotonic()
        _calls[0] += 1
        try:
            res = _raw(params)
        except Exception:
            if attempt == 7:
                raise
            time.sleep(2 + attempt * 2)
            continue
        msg = f"{res.get('msg_cd', '')} {res.get('msg1', '')}"
        if any(k in msg for k in RATE_ERRORS):
            time.sleep(1 + attempt)
            continue
        return res
    return res


def daily_close(code):
    try:
        with open(os.path.join(DAILY_DIR, f"stock_{code}.json"), encoding="utf-8") as fp:
            return {b["date"]: b.get("close") for b in json.load(fp)["bars"]}
    except (OSError, ValueError):
        return None


def fetch_one(code):
    path = os.path.join(OUT_DIR, f"{code}.json")
    if os.path.exists(path):
        return "skip", 0, 0
    bars = daily_close(code)
    rows, seen = [], set()
    dt = START_DATE
    pages = 0
    err = None
    while dt >= STOP_DATE:
        res = request({"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": dt,
                       "FID_ORG_ADJ_PRC": "", "FID_ETC_CLS_CODE": ""})
        pages += 1
        if res is None or res.get("rt_cd") != "0":
            err = f"{(res or {}).get('msg_cd')} {(res or {}).get('msg1')}"
            break
        out = [r for r in (res.get("output2") or []) if r.get("stck_bsop_date")]
        if not out:
            break
        new = 0
        for r in out:
            d = r["stck_bsop_date"]
            if d in seen or d < STOP_DATE:
                continue
            seen.add(d)
            rows.append({k: r.get(k) for k in KEEP})
            new += 1
        oldest = min(r["stck_bsop_date"] for r in out)
        if new == 0 or oldest <= STOP_DATE:
            break
        dt = (datetime.strptime(oldest, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    if err and not rows:
        return "fail:" + err, pages, 0
    # 일봉과 대조: 날짜가 일봉에 있고 종가가 같아야 남긴다
    kept, dropped, nobar = [], 0, 0
    for r in rows:
        d = r["stck_bsop_date"]
        try:
            cl = float(r["stck_clpr"])
        except (TypeError, ValueError):
            dropped += 1
            continue
        if bars is None or d not in bars:
            nobar += 1
            dropped += 1
            continue
        if bars[d] is None or abs(float(bars[d]) - cl) > 1e-6:
            dropped += 1
            continue
        kept.append(r)
    kept.sort(key=lambda r: r["stck_bsop_date"])
    doc = {"code": code, "fetched_at": datetime.now().isoformat(timespec="seconds"), "pages": pages,
           "raw_rows": len(rows), "kept": len(kept), "dropped": dropped, "dropped_nobar": nobar,
           "partial_error": err, "rows": kept}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(doc, fp, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    return ("partial:" + err) if err else "ok", pages, dropped


def fetch_incremental(code, today, max_date=None):
    """주간 갱신용: 캐시 마지막 날짜 이후 행만 today부터 거꾸로 받아 덧붙인다. 캐시가 없으면 fetch_one(전체).
    max_date(YYYYMMDD) 이후 행은 버린다(장중 미확정치 방지). 일봉에 없는 날짜·종가 불일치 행은 버린다.
    반환: (상태, 호출 수, 추가 행 수)"""
    global START_DATE
    path = os.path.join(OUT_DIR, f"{code}.json")
    if not os.path.exists(path):
        START_DATE = today
        st, pages, _ = fetch_one(code)
        return "new:" + st, pages, 0
    with open(path, encoding="utf-8") as fp:
        doc = json.load(fp)
    last = doc["rows"][-1]["stck_bsop_date"] if doc.get("rows") else STOP_DATE
    max_date = max_date or today
    bars = daily_close(code)
    if last >= max_date or (bars and last >= max(bars)):
        return "uptodate", 0, 0
    new, dt, pages, err = {}, today, 0, None
    while pages < 40:
        res = request({"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": dt,
                       "FID_ORG_ADJ_PRC": "", "FID_ETC_CLS_CODE": ""})
        pages += 1
        if res is None or res.get("rt_cd") != "0":
            err = f"{(res or {}).get('msg_cd')} {(res or {}).get('msg1')}"
            break
        out = [r for r in (res.get("output2") or []) if r.get("stck_bsop_date")]
        if not out:
            break
        for r in out:
            d = r["stck_bsop_date"]
            if last < d <= max_date and d not in new:
                new[d] = {k: r.get(k) for k in KEEP}
        oldest = min(r["stck_bsop_date"] for r in out)
        if oldest <= last:
            break
        dt = (datetime.strptime(oldest, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    kept, dropped = [], 0
    for d in sorted(new):
        r = new[d]
        try:
            ok = bars is not None and d in bars and bars[d] is not None and abs(float(bars[d]) - float(r["stck_clpr"])) < 1e-6
        except (TypeError, ValueError):
            ok = False
        if not ok:
            # 일봉이 아직 없는 날 이후는 다음 실행에서 다시 받도록 멈춘다(마지막 날짜를 건너뛰지 않게)
            if bars is not None and d not in bars and d > max(bars):
                break
            dropped += 1
            continue
        kept.append(r)
    if kept:
        doc["rows"] = doc["rows"] + kept
        doc["kept"] = len(doc["rows"])
        doc["dropped"] = doc.get("dropped", 0) + dropped
        doc["incremental_at"] = datetime.now().isoformat(timespec="seconds")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(doc, fp, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    if err:
        return "partial:" + err, pages, len(kept)
    return "ok", pages, len(kept)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args()
    os.makedirs(OUT_DIR, exist_ok=True)
    uni = json.load(open(os.path.join(MKT, ".cache", "universe_kr.json"), encoding="utf-8"))["stocks"]
    codes = [s["code"] for s in uni]
    if args.limit:
        codes = codes[: args.limit]
    log(f"start: {len(codes)} stocks {STOP_DATE}~{START_DATE} interval={MIN_INTERVAL} workers={args.workers}")
    t0 = time.time()
    stat = {"ok": 0, "skip": 0, "fail": 0, "partial": 0, "dropped": 0}
    done = [0]

    def work(code):
        try:
            st, pages, dropped = fetch_one(code)
        except Exception as e:
            st, pages, dropped = f"fail:{type(e).__name__}: {str(e)[:100]}", 0, 0
        with _log_lock:
            done[0] += 1
            key = st.split(":")[0]
            stat[key] += 1
            stat["dropped"] += dropped
            n = done[0]
        if key in ("fail", "partial"):
            log(f"{key} {code}: {st}")
        if n % 50 == 0:
            log(f"progress {n}/{len(codes)} {stat} calls={_calls[0]} elapsed={time.time() - t0:.0f}s")

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        list(ex.map(work, codes))
    log(f"done: {stat} calls={_calls[0]} elapsed={time.time() - t0:.0f}s")
    print("done", stat)


if __name__ == "__main__":
    main()
