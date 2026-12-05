"""
공시 본문(document.xml)에서 크기(magnitude)를 뽑는다. 대상은 수주·실적 공시만(호출 예산 때문에).

- 단일판매ㆍ공급계약체결: 계약금액 총액(원), 최근 매출액(원), 매출액 대비(%), 조건부 여부
- 영업(잠정)실적(공정공시) / 연결재무제표기준영업(잠정)실적: 매출액·영업이익 당해실적, 전기대비·전년동기대비 증감율, 흑자/적자전환
- 매출액또는손익구조30%(15%)이상변동: 매출액·영업이익·순이익 당해/직전, 증감비율, 흑자/적자전환

원본 공시만(정정 제외), 분석 유니버스 종목(universe_kr.json)만, 2024-05-01 이후.
원문 텍스트(태그 제거)를 .cache/dart/docs/{rcept_no}.txt 로, 파싱 결과를 .cache/dart/details.json 으로 저장.
재시작 안전: 이미 받은 문서는 건너뛴다. MAX_CALLS로 호출 상한.

실행: mcp-market-data\\.venv\\Scripts\\python.exe research\\fetch_details.py [max_calls]
"""
from __future__ import annotations

import glob
import io
import json
import os
import re
import sys
import time
import zipfile

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP = os.path.join(ROOT, "mcp-market-data")
sys.path.insert(0, MCP)
os.chdir(MCP)
from config import DART_API_KEY  # noqa: E402

DART = os.path.join(MCP, ".cache", "dart")
DOCS = os.path.join(DART, "docs")
os.makedirs(DOCS, exist_ok=True)
MAX_CALLS = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 12000
PAUSE = float(os.environ.get("PAUSE", "0.8"))


def kind_of(nm: str) -> str | None:
    n = nm.replace(" ", "")
    if "정정" in n[:8] or "해지" in n or "유동성공급" in n:
        return None
    if "단일판매" in n or "공급계약체결" in n:
        return "contract"
    if "잠정" in n and "실적" in n:
        return "prelim"
    if "손익구조" in n:
        return "pl_change"
    if "자기주식취득결정" in n and "신탁" not in n:
        return "buyback"
    return None


def fetch_text(rcept_no: str, client: httpx.Client) -> str | None:
    for attempt in range(4):
        try:
            r = client.get("https://opendart.fss.or.kr/api/document.xml",
                           params={"crtfc_key": DART_API_KEY, "rcept_no": rcept_no}, timeout=40)
            if not r.content.startswith(b"PK"):
                txt = r.text[:300]
                if "020" in txt or "사용한도" in txt:
                    raise SystemExit(f"daily limit hit: {txt}")
                return None
            z = zipfile.ZipFile(io.BytesIO(r.content))
            parts = []
            for n in z.namelist():
                raw = z.read(n)
                for enc in ("utf-8", "cp949"):
                    try:
                        parts.append(raw.decode(enc))
                        break
                    except UnicodeDecodeError:
                        continue
            t = " ".join(parts)
            t = re.sub(r"<style.*?</style>", " ", t, flags=re.S | re.I)
            t = re.sub(r"<[^>]+>", " ", t)
            t = t.replace("&nbsp;", " ").replace("&amp;", "&")
            return re.sub(r"\s+", " ", t)
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001
            print("  retry", rcept_no, str(e)[:80], flush=True)
            time.sleep(30 * (attempt + 1))
    # 네트워크 오류(연결 차단 등)는 빈 파일로 남기지 않는다 → 다음 실행에서 다시 받는다
    raise SystemExit(f"network failure at {rcept_no}; stop and retry later")


NUM = r"(-?[\d,]+(?:\.\d+)?|-)"


def num(s: str | None):
    if s is None:
        return None
    s = s.replace(",", "").strip()
    if s in ("", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_contract(t: str) -> dict:
    out = {}
    m = re.search(r"계약금액\s*총액\s*\(원\)\s*" + NUM, t) or re.search(r"계약금액\s*\(원\)\s*" + NUM, t)
    out["amount"] = num(m.group(1)) if m else None
    m = re.search(r"최근\s*매출액\s*\(원\)\s*" + NUM, t)
    out["revenue"] = num(m.group(1)) if m else None
    m = re.search(r"매출액\s*대비\s*\(%\)\s*" + NUM, t)
    out["pct_of_rev"] = num(m.group(1)) if m else None
    if out["pct_of_rev"] is None and out["amount"] and out["revenue"]:
        out["pct_of_rev"] = round(out["amount"] / out["revenue"] * 100, 2)
    m = re.search(r"조건부\s*계약여부\s*(해당|미해당)", t)
    out["conditional"] = (m.group(1) == "해당") if m else None
    m = re.search(r"판매ㆍ공급계약\s*내용\s*(.{0,60}?)\s*2\.\s*계약내역", t)
    out["what"] = m.group(1).strip() if m else None
    m = re.search(r"계약상대(?:방)?\s*(.{0,40}?)\s*-\s*최근\s*매출액", t)
    out["counterparty"] = m.group(1).strip() if m else None
    m = re.search(r"판매ㆍ공급지역\s*(.{0,20}?)\s*5\.", t)
    out["region"] = m.group(1).strip() if m else None
    return out


TOK = r"(-?[\d,]+(?:\.\d+)?|-|흑자전환|적자전환|적자지속|흑자지속|적자확대|적자축소)"


def parse_prelim(t: str) -> dict:
    """잠정실적 표는 회사마다 열 구성이 다르다(7열: 증감율·흑적전환 포함 / 5열 / '증감액 (증감율%)').
    당기·전기·전년동기 금액만 확실히 뽑고, 증감률·흑자전환은 금액으로 직접 계산한다."""
    out = {}
    m = re.search(r"단위\s*:\s*(백만원|천원|억원|원)", t)
    out["unit"] = m.group(1) if m else None
    for key, lab in (("sales", "매출액"), ("op", "영업이익"), ("ni", "당기순이익")):
        m = re.search(lab + r"\s*당해실적\s*(.*?)\s*누계실적", t)
        if not m:
            m = re.search(lab + r"\s*당해실적\s*(.{0,200})", t)
            if not m:
                continue
        seg = re.sub(r"\([^)]*%?\)", " ", m.group(1))  # '(−26.79%)' 제거
        toks = [x for x in seg.split() if x]
        nums = []
        for x in toks:
            if re.fullmatch(r"-?[\d,]+(?:\.\d+)?%?|-", x):
                nums.append(x.rstrip("%"))
            elif x in TURN_WORDS:
                nums.append("T")
            else:
                break
        vals = [x for x in nums]
        # 열 구성 판별
        if len(vals) >= 7 and vals[3] in ("T", "-") and vals[6] in ("T", "-"):
            cur, prevq, yoyprev = vals[0], vals[1], vals[4]
        elif len(vals) >= 5:
            cur, prevq, yoyprev = vals[0], vals[1], vals[3]
        else:
            continue
        cur, prevq, yoyprev = num(cur), num(prevq), num(yoyprev)
        out[f"{key}_cur"], out[f"{key}_prevq"], out[f"{key}_yoyprev"] = cur, prevq, yoyprev
        for suf, base in (("yoy", yoyprev), ("qoq", prevq)):
            if cur is None or base is None:
                continue
            out[f"{key}_{suf}"] = round((cur - base) / abs(base) * 100, 2) if base != 0 else None
            turn = "흑자전환" if base < 0 <= cur else "적자전환" if cur < 0 <= base else "적자지속" if cur < 0 and base < 0 else None
            out[f"{key}_{suf}_turn"] = turn
    return out


TURN_WORDS = ("흑자전환", "적자전환", "적자지속", "흑자지속", "적자확대", "적자축소")


def parse_pl_change(t: str) -> dict:
    out = {}
    for key, lab in (("sales", "매출액"), ("op", "영업이익"), ("ni", "당기순이익")):
        m = re.search(r"-\s*" + lab + r"\s+" + r"\s+".join([TOK] * 5), t)
        if not m:
            continue
        g = m.groups()
        out[f"{key}_cur"] = num(g[0]) if g[0][0] in "-0123456789" else None
        out[f"{key}_prev"] = num(g[1]) if g[1][0] in "-0123456789" else None
        out[f"{key}_chg"] = num(g[3]) if g[3][0] in "-0123456789" else None
        out[f"{key}_turn"] = g[4] if not g[4][0] in "-0123456789" else None
    m = re.search(r"대규모법인여부\s*(해당|미해당)", t)
    out["large"] = (m.group(1) == "해당") if m else None
    m = re.search(r"결산기간\s*당해사업연도\s*직전사업연도\s*-\s*시작일\s*(\S+)\s*\S+\s*-\s*종료일\s*(\S+)", t)
    out["period_end"] = m.group(2) if m else None
    return out


def parse_buyback(t: str) -> dict:
    """직접 자사주 취득결정: 취득예정 주식수(보통주)·금액(원)·취득방법."""
    out = {}
    m = re.search(r"취득\s*예정\s*주식\(주\)\s*보통주식\s*" + NUM, t)
    out["shares"] = num(m.group(1)) if m else None
    m = re.search(r"취득\s*예정\s*금액\(원\)\s*보통주식\s*" + NUM, t)
    out["amount"] = num(m.group(1)) if m else None
    m = re.search(r"취득\s*방법\s*(\S+)", t)
    out["method"] = m.group(1) if m else None
    return out


PARSERS = {"contract": parse_contract, "prelim": parse_prelim, "pl_change": parse_pl_change, "buyback": parse_buyback}


_liq = {}


def liquid(code: str, d: str) -> bool:
    """공시일 직전 20일 평균 거래대금 ≥ 4억·종가 ≥ 900원 (분석 필터 5억·1,000원보다 약간 느슨하게)."""
    if code not in _liq:
        try:
            bars = json.load(open(os.path.join(MCP, ".cache", "daily", f"stock_{code}.json"), encoding="utf-8"))["bars"]
        except (OSError, ValueError):
            _liq[code] = None
            return False
        _liq[code] = [(x["date"], x.get("close") or 0, (x.get("close") or 0) * (x.get("volume") or 0)) for x in bars]
    b = _liq[code]
    if not b:
        return False
    w = [x for x in b if x[0] < d][-20:]
    if len(w) < 20:
        return False
    return sum(x[2] for x in w) / 20 >= 4e8 and w[-1][1] >= 900


def collect_todo() -> list[tuple[str, str]]:
    uni = {s["code"] for s in json.load(open(os.path.join(MCP, ".cache", "universe_kr.json"), encoding="utf-8"))["stocks"]}
    todo = []
    for p in sorted(glob.glob(os.path.join(DART, "list_*.json"))):
        for r in json.load(open(p, encoding="utf-8"))["rows"]:
            k = kind_of(r["report_nm"])
            if k and os.environ.get("KINDS") and k not in os.environ["KINDS"].split(","):
                continue
            if k and r["stock_code"] in uni and liquid(r["stock_code"], r["rcept_no"][:8]):
                todo.append((r["rcept_no"], k))
    return todo


def parse_all(todo) -> int:
    det = {}
    for rno, k in todo:
        path = os.path.join(DOCS, f"{rno}.txt")
        if not os.path.exists(path):
            continue
        t = open(path, encoding="utf-8").read()
        if not t:
            det[rno] = {"kind": k, "error": "empty"}
            continue
        d = PARSERS[k](t)
        d["kind"] = k
        det[rno] = d
    tmp = os.path.join(DART, "details.json.tmp")
    json.dump(det, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, os.path.join(DART, "details.json"))
    return len(det)


def update(since: str, max_calls: int = 1500, pause: float = 0.8, logf=print) -> dict:
    """주간 갱신용: 접수일 >= since(YYYYMMDD) 중 본문이 없는 대상만 받고, 전체를 다시 파싱한다.
    DART 일일 한도·네트워크 오류(SystemExit)는 잡아서 그때까지 받은 것만 파싱한다."""
    todo = collect_todo()
    new = sorted([(r, k) for r, k in todo if r[:8] >= since and not os.path.exists(os.path.join(DOCS, f"{r}.txt"))])
    client = httpx.Client()
    calls, err = 0, None
    for rno, k in new:
        if calls >= max_calls:
            err = "call cap reached"
            break
        try:
            t = fetch_text(rno, client)
        except SystemExit as e:
            err = str(e)
            break
        calls += 1
        with open(os.path.join(DOCS, f"{rno}.txt"), "w", encoding="utf-8") as fp:
            fp.write(t or "")
        time.sleep(pause)
    parsed = parse_all(todo)
    return {"targets_new": len(new), "calls": calls, "parsed": parsed, "error": err}


def main():
    todo = collect_todo()
    # 최근 것부터 (시험 구간 커버리지를 먼저 확보). 실적 → 계약 순으로 섞지 않고 날짜순.
    todo.sort(key=lambda x: x[0], reverse=not os.environ.get("OLDEST_FIRST"))
    if os.environ.get("MIDDLE_FIRST"):  # 병렬 실행용: 가운데부터
        h = len(todo) // 2
        todo = todo[h:] + todo[:h]
    print("targets", len(todo), {k: sum(1 for _, kk in todo if kk == k) for k in PARSERS}, flush=True)
    client = httpx.Client()
    calls = 0
    for rno, k in todo:
        path = os.path.join(DOCS, f"{rno}.txt")
        if os.path.exists(path):
            continue
        if calls >= MAX_CALLS:
            print("call cap reached", flush=True)
            break
        t = fetch_text(rno, client)
        calls += 1
        with open(path, "w", encoding="utf-8") as fp:
            fp.write(t or "")
        if calls % 500 == 0:
            print("calls", calls, flush=True)
        time.sleep(PAUSE)
    # 파싱(전부 다시)
    print("calls", calls, "parsed", parse_all(todo))


if __name__ == "__main__":
    main()
