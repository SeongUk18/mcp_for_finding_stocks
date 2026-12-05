"""
KIND(한국거래소 공시) 상세검색에서 공시 접수 '시각'을 받는다. DART list.json에는 날짜만 있다.

KIND 접수번호(acptno) = YYYYMMDD + 6자리, DART rcept_no와 날짜·끝 5자리가 같다
(예: DART 20251015900693 ↔ KIND 20251015000693). 회사명까지 맞춰서 연결한다(join은 disclosure_study.py).

월 단위로 100건씩 전 페이지를 받아 .cache/dart/kind_{YYYYMM}.json에 저장. 있으면 건너뛴다(재시작 안전).
실행: mcp-market-data\\.venv\\Scripts\\python.exe research\\fetch_kind_times.py
"""
from __future__ import annotations

import html
import json
import os
import re
import time
from datetime import date, timedelta

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "mcp-market-data", ".cache", "dart")
os.makedirs(OUT, exist_ok=True)
URL = "https://kind.krx.co.kr/disclosure/details.do"
HDR = {"User-Agent": "Mozilla/5.0", "Referer": URL}
START, END = date(2024, 5, 1), date(2026, 12, 2)
PAUSE = float(os.environ.get("PAUSE", "1.2"))

ROW = re.compile(
    r'<td class="txc">(\d{4}-\d\d-\d\d \d\d:\d\d)</td>\s*<td>(.*?)</td>\s*<td><a href="#viewer" onclick="openDisclsViewer\(\'(\d+)\'[^>]*title=\'([^\']*)\'',
    re.S)
NAME = re.compile(r"title='([^']*)'>")
MKT = re.compile(r"alt='(유가증권|코스닥|코넥스|기타)'")
TOTAL = re.compile(r"전체 <em>([\d,]+)</em>건")


def post(f: str, t: str, page: int, client: httpx.Client) -> str:
    data = {"method": "searchDetailsSub", "currentPageSize": "100", "pageIndex": str(page), "orderMode": "1",
            "orderStat": "D", "forward": "details_sub", "disclosureType01": "", "fromDate": f, "toDate": t,
            "reportNm": "", "searchCodeType": "", "repIsuSrtCd": ""}
    for attempt in range(10):
        try:
            r = client.post(URL, data=data, headers=HDR, timeout=60)
            r.raise_for_status()
            return r.text
        except Exception as e:  # noqa: BLE001
            # 429(요청 과다)면 길게 쉰다
            wait = 120 * (attempt + 1) if "429" in str(e) else 10 * (attempt + 1)
            print("  retry", f, page, str(e)[:80], "wait", wait, flush=True)
            time.sleep(wait)
    raise RuntimeError(f"KIND failed {f} p{page}")


def parse(text: str) -> list[dict]:
    out = []
    for ts, comp, acpt, title in ROW.findall(text):
        nm = NAME.search(comp)
        mk = MKT.search(comp)
        out.append({"ts": ts, "acptno": acpt, "corp": html.unescape(nm.group(1)).strip() if nm else "",
                    "mkt": mk.group(1) if mk else "", "title": html.unescape(title).strip()})
    return out


def main():
    client = httpx.Client()
    months = []
    d = START
    while d <= END:
        nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        months.append((d, min(nxt - timedelta(days=1), END)))
        d = nxt
    if os.environ.get("REVERSE"):
        months.reverse()
    total_req = 0
    for d, end in months:
        path = os.path.join(OUT, f"kind_{d:%Y%m}.json")
        if not os.path.exists(path):
            f, t = d.isoformat(), end.isoformat()
            part_path = path + ".part"
            part = json.load(open(part_path, encoding="utf-8")) if os.path.exists(part_path) else {}
            first = post(f, t, 1, client)
            total = int(TOTAL.search(first).group(1).replace(",", "")) if TOTAL.search(first) else 0
            pages = (total + 99) // 100
            part["1"] = parse(first)
            for p in range(2, pages + 1):
                if str(p) in part:
                    continue
                time.sleep(PAUSE)
                part[str(p)] = parse(post(f, t, p, client))
                total_req += 1
                if p % 10 == 0:
                    json.dump(part, open(part_path, "w", encoding="utf-8"), ensure_ascii=False)
            rows = [r for k in sorted(part, key=int) for r in part[k]]
            seen = {}
            for r in rows:
                seen[r["acptno"]] = r
            json.dump({"from": f, "to": t, "total": total, "rows": list(seen.values())},
                      open(path, "w", encoding="utf-8"), ensure_ascii=False)
            if os.path.exists(part_path):
                os.remove(part_path)
            print(f"{d:%Y-%m}: total={total} parsed={len(rows)} unique={len(seen)} pages={pages}", flush=True)
    print("done", total_req)


if __name__ == "__main__":
    main()
