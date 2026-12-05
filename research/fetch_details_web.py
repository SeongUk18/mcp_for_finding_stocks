"""
fetch_details.py의 대체 경로: OpenDART API(opendart.fss.or.kr)가 연결을 끊을 때(과다 호출 차단),
DART 웹 뷰어(dart.fss.or.kr)에서 같은 본문을 받는다. 공시당 2회 요청(main.do → viewer.do), 천천히.

대상·저장 형식은 fetch_details.py와 같다(.cache/dart/docs/{rcept_no}.txt, 태그 제거 텍스트).
우선순위: 수주 → 잠정실적 → 손익구조, 각 학습·검증 구간(오래된 것)부터. 실패하면 파일을 만들지 않는다.

실행: mcp-market-data\\.venv\\Scripts\\python.exe research\\fetch_details_web.py [max_docs]
"""
from __future__ import annotations

import glob
import json
import os
import re
import sys
import time

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP = os.path.join(ROOT, "mcp-market-data")
sys.path.insert(0, os.path.join(ROOT, "research"))
sys.argv = sys.argv[:2]
import fetch_details as fd  # noqa: E402

MAX = int(sys.argv[1]) if len(sys.argv) > 1 else 4000
PAUSE = float(os.environ.get("PAUSE", "1.0"))
VIEW = re.compile(r'viewDoc\("(\d+)",\s*"(\d+)",\s*"([^"]*)",\s*"([^"]*)",\s*"([^"]*)",\s*"([^"]*)"')


def clean(t: str) -> str:
    t = re.sub(r"<style.*?</style>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = t.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", t)


def get(c: httpx.Client, url: str, params: dict) -> httpx.Response:
    for attempt in range(5):
        try:
            r = c.get(url, params=params)
            if r.status_code == 200:
                return r
            print("  status", r.status_code, flush=True)
        except Exception as e:  # noqa: BLE001
            print("  err", str(e)[:80], flush=True)
        time.sleep(30 * (attempt + 1))
    raise SystemExit("web viewer unreachable; stop")


def main():
    uni = {s["code"] for s in json.load(open(os.path.join(MCP, ".cache", "universe_kr.json"), encoding="utf-8"))["stocks"]}
    todo = []
    for p in sorted(glob.glob(os.path.join(fd.DART, "list_*.json"))):
        for r in json.load(open(p, encoding="utf-8"))["rows"]:
            k = fd.kind_of(r["report_nm"])
            if k and r["stock_code"] in uni and fd.liquid(r["stock_code"], r["rcept_no"][:8]):
                if "거래정지" in r["report_nm"]:
                    continue
                todo.append((r["rcept_no"], k))
    order = {"contract": 0, "prelim": 1, "pl_change": 2}
    todo.sort(key=lambda x: (order[x[1]], x[0]))
    if os.environ.get("NEWEST_FIRST"):  # API 수집기(오래된 것부터)와 겹치지 않게
        todo.sort(key=lambda x: (order[x[1]], x[0]), reverse=True)
    todo = [t for t in todo if not os.path.exists(os.path.join(fd.DOCS, f"{t[0]}.txt"))]
    print("missing", len(todo), flush=True)
    c = httpx.Client(headers={"User-Agent": "Mozilla/5.0"}, timeout=40)
    n = 0
    for rno, k in todo[:MAX]:
        r = get(c, "https://dart.fss.or.kr/dsaf001/main.do", {"rcpNo": rno})
        m = VIEW.search(r.text)
        time.sleep(PAUSE)
        if not m:
            print("  no viewDoc", rno, flush=True)
            continue
        v = get(c, "https://dart.fss.or.kr/report/viewer.do",
                {"rcpNo": m.group(1), "dcmNo": m.group(2), "eleId": m.group(3), "offset": m.group(4),
                 "length": m.group(5), "dtd": m.group(6)})
        with open(os.path.join(fd.DOCS, f"{rno}.txt"), "w", encoding="utf-8") as fp:
            fp.write(clean(v.text))
        n += 1
        if n % 200 == 0:
            print("docs", n, k, rno[:8], flush=True)
        time.sleep(PAUSE)
    print("done", n)


if __name__ == "__main__":
    main()
