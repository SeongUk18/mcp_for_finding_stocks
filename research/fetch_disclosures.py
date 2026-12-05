"""
DART 공시 목록 전수 수집 (유가증권 Y + 코스닥 K), 2024-05-01 ~ 2026-12-02.

- list.json 시장 전체 조회는 3개월 제한 → 1개월 창으로 나눠 받는다.
- last_reprt_at 기본값(N): 원본 공시도 받는다. 정정 공시만 남기면 접수일이 정정일로 밀려 이벤트 날짜가 틀어진다.
- 창(월 × 시장구분) 단위로 .cache/dart/list_{YYYYMM}_{cls}.json 에 저장. 이미 있으면 건너뛴다(재시작 안전).
  진행 중인 달(마지막 창)은 완결 표시가 없으면 다시 받는다.

실행: mcp-market-data\\.venv\\Scripts\\python.exe research\\fetch_disclosures.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP = os.path.join(ROOT, "mcp-market-data")
sys.path.insert(0, MCP)
os.chdir(MCP)
from services.dart_api import _get  # noqa: E402

OUT = os.path.join(MCP, ".cache", "dart")
os.makedirs(OUT, exist_ok=True)
START, END = date(2024, 5, 1), date(2026, 12, 2)
KEEP = ("rcept_no", "rcept_dt", "stock_code", "corp_name", "corp_cls", "report_nm", "flr_nm", "rm", "corp_code")
calls = 0


def windows():
    d = START
    while d <= END:
        nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        yield d, min(nxt - timedelta(days=1), END)
        d = nxt


def fetch(bgn: date, end: date, cls: str) -> list[dict]:
    global calls
    rows, seen, page, total_page = [], set(), 1, 1
    while page <= total_page:
        for attempt in range(12):
            try:
                data = _get("list.json", {"bgn_de": bgn.strftime("%Y%m%d"), "end_de": end.strftime("%Y%m%d"),
                                          "corp_cls": cls, "page_count": "100", "page_no": str(page)})
                break
            except Exception as e:  # noqa: BLE001
                print("  retry", page, e, flush=True)
                time.sleep(min(60, 5 * (attempt + 1)))
        else:
            raise RuntimeError(f"failed {bgn} {cls} page {page}")
        calls += 1
        total_page = int(data.get("total_page") or 1)
        for r in data.get("list") or []:
            if r["rcept_no"] in seen:
                continue
            seen.add(r["rcept_no"])
            rows.append({k: (r.get(k) or "").strip() for k in KEEP})
        page += 1
        time.sleep(0.15)
    return rows


def update_incremental(today: date | None = None) -> dict:
    """주간 갱신용: 시장구분별 캐시의 마지막 end 날짜부터 today까지 받아 월 파일에 rcept_no로 합친다.
    마지막 날은 접수 중이었을 수 있어 다시 받는다. 반환: {calls, added}"""
    import glob as _glob
    today = today or date.today()
    stat = {"calls_before": calls, "added": 0, "windows": []}
    for cls in ("Y", "K"):
        ends = []
        for p in _glob.glob(os.path.join(OUT, f"list_*_{cls}.json")):
            try:
                ends.append(json.load(open(p, encoding="utf-8"))["end"])
            except (OSError, ValueError, KeyError):
                continue
        bgn = date(int(max(ends)[:4]), int(max(ends)[4:6]), int(max(ends)[6:])) if ends else START
        d = bgn
        while d <= today:
            nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
            end = min(nxt - timedelta(days=1), today)
            path = os.path.join(OUT, f"list_{d:%Y%m}_{cls}.json")
            doc = {"bgn": f"{d:%Y%m%d}", "end": f"{end:%Y%m%d}", "cls": cls, "rows": []}
            if os.path.exists(path):
                doc = json.load(open(path, encoding="utf-8"))
            have = {r["rcept_no"]: i for i, r in enumerate(doc["rows"])}
            rows = fetch(d, end, cls)
            for r in rows:
                if r["rcept_no"] in have:
                    doc["rows"][have[r["rcept_no"]]] = r
                else:
                    doc["rows"].append(r)
                    stat["added"] += 1
            doc["bgn"] = min(doc["bgn"], f"{d:%Y%m%d}")
            doc["end"] = max(doc["end"], f"{end:%Y%m%d}")
            tmp = path + ".tmp"
            json.dump(doc, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
            os.replace(tmp, path)
            stat["windows"].append(f"{d:%Y%m%d}-{end:%Y%m%d} {cls}: {len(rows)} rows")
            d = nxt
    stat["calls"] = calls - stat.pop("calls_before")
    return stat


def main():
    ws = list(windows())
    if os.environ.get("REVERSE"):
        ws.reverse()
    for bgn, end in ws:
        for cls in ("Y", "K"):
            path = os.path.join(OUT, f"list_{bgn:%Y%m}_{cls}.json")
            if os.path.exists(path):
                continue
            rows = fetch(bgn, end, cls)
            json.dump({"bgn": f"{bgn:%Y%m%d}", "end": f"{end:%Y%m%d}", "cls": cls, "rows": rows},
                      open(path, "w", encoding="utf-8"), ensure_ascii=False)
            print(f"{bgn:%Y-%m} {cls}: {len(rows)} rows (calls so far {calls})", flush=True)
    print("done, calls", calls)


if __name__ == "__main__":
    main()
