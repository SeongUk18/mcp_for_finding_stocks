"""
공시 이벤트 → 다음 거래일 성과 연구 (numpy만).

입력
  .cache/dart/list_*.json   DART 공시 목록(fetch_disclosures.py)
  .cache/dart/kind_*.json   KIND 접수 시각(fetch_kind_times.py) → 장전/장중/장후 구분
  .cache/dart/details.json  수주·실적 본문 파싱(fetch_details.py) → 크기(매출 대비 %, 영업이익 YoY, 흑자전환)
  .cache/daily/stock_*.json 일봉(수정주가)

이벤트 정의 (진입일 E = 공시가 공개된 뒤 처음 열리는 정규장)
  장전(09:00 전) 공시 & 그날 개장 → E = 그날        (07:00 프리마켓 루틴이 잡을 수 있음)
  장중(09:00~15:30) / 장후(15:30~) / 휴장일 공시   → E = 다음 거래일 (장후 루틴)
  시각을 못 찾은 공시                              → E = 접수일 다음 거래일 (보수적)
  D = E 직전 거래일(장중 공시면 공시 당일 반응이 D에 들어 있다)

성과 (비용 0.45% 차감, E 시가가 전일 종가×1.29 이상이면 체결 불가로 제외)
  r_oc = E 시가→E 종가, r_o3 = E 시가→E+2 종가, gap = E 시가/D 종가, up15 = E 고가 ≥ D 종가×1.15
필터: D 기준 20일 평균 거래대금 ≥ 5억, D 종가 ≥ 1,000원.
구간: 학습 E<20250701, 검증 <20260101, 시험 ≥20260101. 학습에서 찾고 검증으로 고르고 시험은 한 번만.

실행: .research-venv\\Scripts\\python.exe research\\disclosure_study.py
"""
from __future__ import annotations

import glob
import json
import math
import os
import re
import time
from collections import Counter, defaultdict

import numpy as np

np.seterr(all="ignore")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "mcp-market-data", ".cache")
DART = os.path.join(CACHE, "dart")
OUT = os.path.join(ROOT, "research", "out")
os.makedirs(OUT, exist_ok=True)

COST = 0.45
MIN_TV, MIN_PX = 5e8, 1000
TRAIN_END, VALID_END = "20250701", "20260101"
BEAM, MAX_DEPTH = 60, 3
MIN_TR_N, MIN_TR_DAYS, MIN_VA_N = 40, 25, 15
t0 = time.time()
LOG = open(os.path.join(OUT, "disclosure_study_log.txt"), "w", encoding="utf-8")


def log(*a):
    s = " ".join(str(x) for x in a)
    print(f"[{time.time() - t0:5.0f}s] {s}", flush=True)
    LOG.write(s + "\n")
    LOG.flush()


# ---------------------------------------------------------------- 분류
COARSE = [
    ("halt", ("매매거래정지",)),
    ("contract_cancel", ("공급계약해지",)),
    ("contract", ("단일판매", "공급계약체결")),
    ("pl_change", ("손익구조",)),
    ("prelim_earn", ("잠정)실적", "잠정실적", "영업실적", "실적등에대한전망")),
    ("bonus_issue", ("무상증자",)),
    ("rights_offering", ("유상증자결정", "유무상증자결정")),
    ("rights_misc", ("유상증자",)),
    ("cb_bw_issue", ("전환사채권발행결정", "신주인수권부사채권발행결정", "교환사채권발행결정")),
    ("conversion", ("전환청구권행사", "신주인수권행사", "추가상장", "전환가액", "행사가액")),
    ("buyback", ("자기주식취득결정", "자기주식취득신탁계약체결")),
    ("treasury_other", ("자기주식",)),
    ("share_cancel", ("주식소각",)),
    ("dividend", ("배당",)),
    ("max_holder_change", ("최대주주변경",)),
    ("patent", ("특허",)),
    ("clinical", ("임상",)),
    ("license", ("기술이전", "기술도입", "라이선스", "기술수출")),
    ("approval", ("품목허가", "허가", "승인", "인증")),
    ("investment", ("타법인주식및출자증권취득", "신규시설투자", "유형자산취득", "양수결정")),
    ("disposal", ("처분결정", "양도결정")),
    ("mna", ("합병", "분할")),
    ("inquiry", ("조회공시", "풍문")),
    ("market_warning", ("투자주의", "투자경고", "투자위험", "단기과열")),
    ("unfaithful", ("불성실공시",)),
    ("delisting_risk", ("상장폐지", "상장적격성", "관리종목", "감사의견", "회생", "횡령", "배임", "부도")),
    ("lawsuit", ("소송",)),
    ("ir", ("기업설명회",)),
    ("insider_report", ("임원ㆍ주요주주특정증권", "임원·주요주주")),
    ("block5", ("대량보유상황",)),
    ("periodic", ("분기보고서", "반기보고서", "사업보고서", "감사보고서")),
    ("offering_docs", ("투자설명서", "증권신고서", "증권발행실적", "일괄신고", "발행조건확정")),
    ("guarantee", ("채무보증", "담보제공", "금전대여", "차입금")),
    ("governance", ("주주총회", "대표이사", "이사의선임", "사외이사", "지배구조", "주주명부")),
]
WRAPPERS = ("주요사항보고서", "투자판단관련주요경영사항", "기타경영사항", "기타주요경영사항", "기타시장안내", "기타안내사항", "주권매매거래정지", "주권매매거래정지해제")


def norm(nm: str):
    s = re.sub(r"\s+", "", nm or "")
    corr = bool(re.match(r"^\[(기재정정|첨부정정|첨부추가|정정|변경등록|발행조건확정)\]", s)) and "발행조건확정" not in s[:8]
    s = re.sub(r"^(\[[^\]]*\])+", "", s)
    base = re.sub(r"\(.*?\)", "", s)
    inner = re.findall(r"\((.*?)\)", s)
    fine = base
    if base in WRAPPERS and inner:
        fine = base + ":" + inner[0][:24]
    coarse = "other"
    for cat, kws in COARSE:
        if any(k in s for k in kws):
            coarse = cat
            break
    return corr, coarse, fine


# ---------------------------------------------------------------- 데이터 적재
uni = json.load(open(os.path.join(CACHE, "universe_kr.json"), encoding="utf-8"))["stocks"]
UMKT = {s["code"]: s["market"] for s in uni}

disc = {}
for p in sorted(glob.glob(os.path.join(DART, "list_*.json"))):
    for r in json.load(open(p, encoding="utf-8"))["rows"]:
        disc[r["rcept_no"]] = r
log("disclosures (Y+K) total", len(disc), "listed w/ stock_code",
    sum(1 for r in disc.values() if r["stock_code"]), "in universe", sum(1 for r in disc.values() if r["stock_code"] in UMKT))

kind = {}
kind_by_corp = defaultdict(list)
for p in sorted(glob.glob(os.path.join(DART, "kind_*.json"))):
    for r in json.load(open(p, encoding="utf-8"))["rows"]:
        kind[r["acptno"]] = r
        kind_by_corp[(r["acptno"][:8], r["corp"])].append(r)
log("KIND timestamp rows", len(kind))


def shingles(s):
    s = re.sub(r"[\s\[\]()ㆍ·,.]", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def match_times():
    """DART rcept_no → KIND 접수시각.
    거래소 접수분(rcept_no 9번째 자리가 0이 아님, 예 ...900693)은 KIND acptno(...000693)와 번호가 같다.
    금감원 접수분(…00xxxx: 주요사항보고서·정기보고서·지분보고서)은 번호가 달라 같은 날·같은 회사의 KIND 제목과 유사도로 붙인다."""
    out, used = {}, set()
    pending = defaultdict(list)
    for rno, r in disc.items():
        if rno[8] != "0":
            a = rno[:8] + "0" + rno[9:]
            k = kind.get(a)
            if k and k["ts"][:10].replace("-", "") == rno[:8] and (not k["corp"] or k["corp"][:2] == r["corp_name"][:2]):
                out[rno] = (k["ts"], "id")
                used.add(a)
        else:
            pending[(rno[:8], r["corp_name"])].append(rno)
    for key, rnos in pending.items():
        cands = [k for k in kind_by_corp.get(key, []) if k["acptno"] not in used]
        for rno in sorted(rnos):
            nm = disc[rno]["report_nm"]
            inner = re.findall(r"\((.*?)\)", nm)
            target = shingles(inner[0] if nm.replace(" ", "").startswith("주요사항보고서") and inner else re.sub(r"^(\[[^\]]*\])+", "", nm))
            best, bs = None, 0.0
            for k in sorted(cands, key=lambda x: x["acptno"]):
                if k["acptno"] in used:
                    continue
                ks = shingles(re.sub(r"^\[[^\]]*\]", "", k["title"]))
                sc = len(target & ks) / max(1, len(target | ks))
                if sc > bs + 1e-9:
                    best, bs = k, sc
            if best is not None and bs >= 0.3:
                out[rno] = (best["ts"], "title")
                used.add(best["acptno"])
    return out


TS = match_times()

# KIND 시각이 없는 거래소 접수분: 같은 날·같은 접수계열(80=유가, 90=코스닥) 안의 번호 순위로 시각을 추정한다.
# KIND가 있는 날로 보정한 결과 순위 ≥0.55면 93%+가 15:30 이후, 0.10~0.30이면 88~98%가 장중이었다.
_seq = defaultdict(list)
for _r in disc:
    _seq[_r[:10]].append(_r)  # 접수계열별(80 유가 / 90 코스닥 / 00 금감원 접수)
SEQ_PCT = {}
for _k, _l in _seq.items():
    _l.sort()
    for _i, _r in enumerate(_l):
        SEQ_PCT[_r] = _i / max(1, len(_l) - 1)
log("KIND time matched", len(TS), "of", len(disc), Counter(v[1] for v in TS.values()))

details = {}
if os.path.exists(os.path.join(DART, "details.json")):
    details = json.load(open(os.path.join(DART, "details.json"), encoding="utf-8"))
log("parsed details", len(details))


def load_bars(name):
    with open(os.path.join(CACHE, "daily", name), encoding="utf-8") as fp:
        return [x for x in json.load(fp)["bars"] if x.get("close") and x.get("open") and x.get("high") and x.get("low")]


CAL = [x["date"] for x in load_bars("index_0001.json")]
CALSET = set(CAL)
CALIDX = {d: i for i, d in enumerate(CAL)}
idx = {}
for m, c in (("KOSPI", "0001"), ("KOSDAQ", "1001")):
    b = load_bars(f"index_{c}.json")
    cl = np.array([x["close"] for x in b], float)
    ma = np.convolve(cl, np.ones(20) / 20, "full")[: len(cl)]
    ma[:19] = np.nan
    idx[m] = {x["date"]: ((cl[i] / cl[i - 1] - 1) * 100 if i else np.nan, (cl[i] / ma[i] - 1) * 100) for i, x in enumerate(b)}


def next_trading(d: str, inclusive: bool) -> str | None:
    """d(YYYYMMDD) 이후 첫 거래일. inclusive면 d가 거래일일 때 d."""
    if inclusive and d in CALSET:
        return d
    lo, hi = 0, len(CAL)
    while lo < hi:
        mid = (lo + hi) // 2
        if CAL[mid] <= d:
            lo = mid + 1
        else:
            hi = mid
    return CAL[lo] if lo < len(CAL) else None


def sma(x, n):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        c = np.cumsum(np.r_[0, x])
        out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


# ---------------------------------------------------------------- 이벤트
by_stock = defaultdict(list)
n_corr = 0
timing_cnt = Counter()
match_cnt = Counter()
for rno, r in disc.items():
    code = r["stock_code"]
    if code not in UMKT:
        continue
    corr, coarse, fine = norm(r["report_nm"])
    if corr:
        n_corr += 1
        continue
    ts = TS.get(rno, (None,))[0]
    match_cnt["ts" if ts else "no_ts"] += 1
    by_stock[code].append((rno, r, coarse, fine, ts))
log("non-correction events in universe", sum(len(v) for v in by_stock.values()), "corrections dropped", n_corr, dict(match_cnt))

FEATS = ["timing", "hour", "d_r1", "d_body", "d_gap", "d_vr", "d_clpos", "d_range", "ret5", "ret20", "from52h", "c_ma20",
         "atr_pct", "tv20_log", "px_log", "kosdaq", "idx_r1", "idx_c_ma20", "gap", "n_same_day", "repeat90",
         "c_pct", "c_rev_log", "c_cond", "p_op_yoy", "p_sales_yoy", "p_op_qoq", "p_op_turn", "p_ni_yoy",
         "pl_sales_chg", "pl_op_turn", "pl_ni_turn", "pl_op_chg"]
FI = {f: i for i, f in enumerate(FEATS)}
TIMING = {"pre": 0, "intra": 1, "post": 2, "off": 3, "unk": 4}
TIMING_INV = {v: k for k, v in TIMING.items()}
TURN = {"흑자전환": 1, "적자전환": -1, "흑자지속": 0, "적자지속": -0.5, "적자확대": -0.5, "적자축소": 0.5}

rows, labs, meta = [], [], []
timing_src = Counter()
all_base = {"train": [], "valid": [], "test": []}  # 전체 종목-일 기준선 (r_oc, r_o3, up15)
for code, evs in by_stock.items():
    try:
        b = load_bars(f"stock_{code}.json")
    except (OSError, ValueError):
        continue
    if len(b) < 80:
        continue
    d = [x["date"] for x in b]
    di = {x: i for i, x in enumerate(d)}
    o = np.array([x["open"] for x in b], float)
    h = np.array([x["high"] for x in b], float)
    lo = np.array([x["low"] for x in b], float)
    c = np.array([x["close"] for x in b], float)
    v = np.array([float(x.get("volume") or 0) for x in b])
    n = len(c)
    pc = np.r_[np.nan, c[:-1]]
    r1 = (c / pc - 1) * 100
    tv20 = sma(c * v, 20)
    v20prev = np.r_[np.nan, sma(v, 20)[:-1]]
    ma20 = sma(c, 20)
    tr = np.fmax(h - lo, np.fmax(np.abs(h - pc), np.abs(lo - pc)))
    atr = sma(tr, 14)
    hi250 = np.array([c[max(0, i - 249): i + 1].max() for i in range(n)])
    mk = UMKT[code]
    ix = idx[mk]

    # 전체 종목-일 기준선 (E = i)
    for i in range(60, n - 2):
        if d[i] < "20240502" or tv20[i - 1] < MIN_TV or c[i - 1] < MIN_PX or o[i] >= c[i - 1] * 1.29:
            continue
        per = "train" if d[i] < TRAIN_END else "valid" if d[i] < VALID_END else "test"
        all_base[per].append((d[i], (c[i] / o[i] - 1) * 100 - COST, (c[i + 2] / o[i] - 1) * 100 - COST,
                              float(h[i] >= c[i - 1] * 1.15), (o[i] / c[i - 1] - 1) * 100))

    same_day = Counter(rno[:8] for rno, *_ in evs)
    hist = defaultdict(list)  # coarse → rcept dates
    for rno, r, coarse, fine, ts in sorted(evs, key=lambda x: x[0]):
        rdt = rno[:8]
        if ts:
            timing_src["kind"] += 1
            hm = ts[11:16]
            hour = int(hm[:2]) + int(hm[3:]) / 60
            if rdt not in CALSET:
                timing, ed = "off", next_trading(rdt, False)
            elif hm < "09:00":
                timing, ed = "pre", rdt
            elif hm < "15:30":
                timing, ed = "intra", next_trading(rdt, False)
            else:
                timing, ed = "post", next_trading(rdt, False)
        else:
            hour = np.nan
            sp = SEQ_PCT.get(rno)
            if rdt not in CALSET:
                timing = "off"
            # 보정(KIND 시각 있는 2024-05~10): 거래소계열 순위≥0.55 → 93%+ 장후, 0.10~0.30 → 88~98% 장중
            #                                  금감원계열 순위≥0.45 → 95%+ 장후, 0.05~0.30 → 98%+ 장중
            elif sp is not None and sp >= (0.55 if rno[8] != "0" else 0.45):
                timing = "post"
            elif sp is not None and (0.10 if rno[8] != "0" else 0.05) <= sp < 0.30:
                timing = "intra"
            else:
                timing = "unk"
            ed = next_trading(rdt, False)
            timing_src["seq_est" if timing in ("post", "intra") else "none"] += 1
        rep90 = sum(1 for x in hist[coarse] if CALIDX.get(next_trading(x, True), 0) >= CALIDX.get(next_trading(rdt, True), 0) - 62)
        hist[coarse].append(rdt)
        if ed is None or ed not in di:
            continue
        e = di[ed]
        if e < 60 or e + 2 >= n:
            continue
        if tv20[e - 1] < MIN_TV or c[e - 1] < MIN_PX:
            continue
        fill = o[e] < c[e - 1] * 1.29
        r_oc = (c[e] / o[e] - 1) * 100 - COST if fill else np.nan
        r_o3 = (c[e + 2] / o[e] - 1) * 100 - COST if fill else np.nan
        gap = (o[e] / c[e - 1] - 1) * 100
        up15 = float(h[e] >= c[e - 1] * 1.15)
        rng = h[e - 1] - lo[e - 1]
        det = details.get(rno, {})
        kind_ = det.get("kind")
        c_pct = det.get("pct_of_rev") if kind_ == "contract" else None
        c_rev = det.get("revenue") if kind_ == "contract" else None
        c_cond = det.get("conditional") if kind_ == "contract" else None
        feat = [
            TIMING[timing], hour,
            r1[e - 1], (c[e - 1] / o[e - 1] - 1) * 100, (o[e - 1] / c[e - 2] - 1) * 100,
            v[e - 1] / v20prev[e - 1] if v20prev[e - 1] > 0 else np.nan,
            (c[e - 1] - lo[e - 1]) / rng if rng > 0 else 0.5, rng / c[e - 2] * 100,
            (c[e - 1] / c[e - 6] - 1) * 100, (c[e - 1] / c[e - 21] - 1) * 100,
            (c[e - 1] / hi250[e - 1] - 1) * 100, (c[e - 1] / ma20[e - 1] - 1) * 100,
            atr[e - 1] / c[e - 1] * 100, math.log10(max(tv20[e - 1], 1)), math.log10(c[e - 1]),
            1.0 if mk == "KOSDAQ" else 0.0,
            ix.get(d[e - 1], (np.nan, np.nan))[0], ix.get(d[e - 1], (np.nan, np.nan))[1],
            gap, same_day[rdt], rep90,
            c_pct if c_pct is not None else np.nan,
            math.log10(c_rev) if c_rev and c_rev > 0 else np.nan,
            (1.0 if c_cond else 0.0) if c_cond is not None else np.nan,
            det.get("op_yoy", np.nan) if kind_ == "prelim" else np.nan,
            det.get("sales_yoy", np.nan) if kind_ == "prelim" else np.nan,
            det.get("op_qoq", np.nan) if kind_ == "prelim" else np.nan,
            TURN.get(det.get("op_yoy_turn") or "", 0.0) if kind_ == "prelim" and det.get("op_cur") is not None else np.nan,
            det.get("ni_yoy", np.nan) if kind_ == "prelim" else np.nan,
            det.get("sales_chg", np.nan) if kind_ == "pl_change" else np.nan,
            TURN.get(det.get("op_turn") or "", 0.0) if kind_ == "pl_change" and det.get("op_cur") is not None else np.nan,
            TURN.get(det.get("ni_turn") or "", 0.0) if kind_ == "pl_change" and det.get("ni_cur") is not None else np.nan,
            det.get("op_chg", np.nan) if kind_ == "pl_change" else np.nan,
        ]
        rows.append([np.nan if x is None else float(x) for x in feat])
        labs.append([r_oc, r_o3, gap, up15, (h[e] / o[e] - 1) * 100 if fill else np.nan])
        meta.append((code, ed, coarse, fine, rno, r["corp_name"], r["report_nm"].strip(), timing))

X = np.array(rows, float)
Y = np.array(labs, float)
E = np.array([m[1] for m in meta])
CODE = np.array([m[0] for m in meta])
COARSE_A = np.array([m[2] for m in meta])
FINE_A = np.array([m[3] for m in meta])
PAIR = np.unique(np.char.add(CODE, E), return_inverse=True)[1]
UD, DI = np.unique(E, return_inverse=True)
NDAYS = len(UD)
log(f"events after filters={len(X)} (unique stock-entry pairs={PAIR.max() + 1}) entry days={NDAYS} {min(E)}~{max(E)}")
log("timing buckets", dict(Counter(m[7] for m in meta)), "timing source (all universe disclosures)", dict(timing_src))

NTD = {"train": sum(1 for d in CAL if "20240502" <= d < TRAIN_END), "valid": sum(1 for d in CAL if TRAIN_END <= d < VALID_END),
       "test": sum(1 for d in CAL if VALID_END <= d <= max(E))}
PER = {"train": E < TRAIN_END, "valid": (E >= TRAIN_END) & (E < VALID_END), "test": E >= VALID_END}
T_IDX = {"r_oc": 0, "r_o3": 1}


def stats(mask, ti):
    """mask 내 (종목,진입일) 중복 제거 → 날짜별 평균 → 평균·t."""
    sel = np.where(mask & ~np.isnan(Y[:, ti]))[0]
    if len(sel) == 0:
        return None
    _, first = np.unique(PAIR[sel], return_index=True)
    sel = sel[first]
    yy = Y[sel, ti]
    dd = DI[sel]
    cnt = np.bincount(dd, minlength=NDAYS)
    tot = np.bincount(dd, weights=yy, minlength=NDAYS)
    has = cnt > 0
    daym = tot[has] / cnt[has]
    nd = int(has.sum())
    se = daym.std(ddof=1) / math.sqrt(nd) if nd > 2 else float("inf")
    up = Y[sel, 3]
    return {"n": int(len(sel)), "days": nd, "mean": round(float(yy.mean()), 3), "day_mean": round(float(daym.mean()), 3),
            "median": round(float(np.median(yy)), 3), "lcb": float(daym.mean() - 2 * se),
            "t": round(float(daym.mean() / se), 2) if se > 0 else 0.0, "win": round(float((yy > 0).mean() * 100), 1),
            "up15": round(float(np.nanmean(up) * 100), 2), "gap": round(float(np.nanmean(Y[sel, 2])), 2),
            "d_r1": round(float(np.nanmean(X[sel, FI["d_r1"]])), 2)}


# ---------------------------------------------------------------- 기준선
results = {"baseline_all_stock_days": {}, "baseline_all_events": {}}
for per, lst in all_base.items():
    a = np.array([x[1:] for x in lst], float)
    dd = np.array([x[0] for x in lst])
    _, inv = np.unique(dd, return_inverse=True)
    res = {"n": len(a)}
    for j, nm in ((0, "r_oc"), (1, "r_o3")):
        dm = np.bincount(inv, weights=a[:, j]) / np.bincount(inv)
        res[nm] = round(float(dm.mean()), 3)
    res["up15"] = round(float(a[:, 2].mean() * 100), 2)
    res["gap"] = round(float(a[:, 3].mean()), 3)
    results["baseline_all_stock_days"][per] = res
    log(f"baseline all stock-days {per}: {res}")
for per, m in PER.items():
    results["baseline_all_events"][per] = {t: stats(m, ti) for t, ti in T_IDX.items()}
    s = results["baseline_all_events"][per]
    if s["r_oc"] and s["r_o3"]:
        log(f"baseline all disclosure events {per}: r_oc {s['r_oc']['day_mean']} n={s['r_oc']['n']} r_o3 {s['r_o3']['day_mean']} up15 {s['r_oc']['up15']}%")

# ---------------------------------------------------------------- 범주별 서술 통계
desc = []
for level, arr in (("coarse", COARSE_A), ("fine", FINE_A)):
    cnt = Counter(arr[PER["train"]])
    for cat, k in cnt.items():
        if k < (30 if level == "coarse" else 40):
            continue
        m = arr == cat
        row = {"level": level, "cat": cat}
        for per, pm in PER.items():
            for t, ti in T_IDX.items():
                row[f"{per}_{t}"] = stats(m & pm, ti)
        desc.append(row)
desc.sort(key=lambda r: -(r["train_r_oc"]["day_mean"] if r["train_r_oc"] else -99))
results["category_table"] = desc


def short(s):
    return f"{s['day_mean']:+.2f}% n={s['n']} t={s['t']:.1f} up15={s['up15']}%" if s else "-"


log("\n=== 범주별 (r_oc: 시가→종가, 비용 후) ===")
for r in desc:
    log(f"{r['level']:6s} {r['cat'][:40]:40s} | TR {short(r['train_r_oc'])} | VA {short(r['valid_r_oc'])} | TE {short(r['test_r_oc'])}")
# 타이밍 × 범주(대분류)
log("\n=== 대분류 × 공시시각 (r_oc 학습/검증/시험, gap 평균, D 등락) ===")
tim_tab = []
for cat in sorted(set(COARSE_A)):
    for tb, tv in TIMING.items():
        m = (COARSE_A == cat) & (X[:, FI["timing"]] == tv)
        if (m & PER["train"]).sum() < 30:
            continue
        rr = {"cat": cat, "timing": tb, **{per: stats(m & pm, 0) for per, pm in PER.items()},
              **{per + "_o3": stats(m & pm, 1) for per, pm in PER.items()}}
        tim_tab.append(rr)
        tr = rr["train"]
        log(f"{cat:18s} {tb:5s} | TR {short(rr['train'])} gap={tr['gap'] if tr else '-'} dR1={tr['d_r1'] if tr else '-'} | VA {short(rr['valid'])} | TE {short(rr['test'])}")
results["category_x_timing"] = tim_tab

# ---------------------------------------------------------------- 크기별 (수주·실적)
log("\n=== 크기 구간 ===")
mag = []
for cat, f, edges in (("contract", "c_pct", [0, 5, 10, 20, 50, 100, 1e9]),
                      ("prelim_earn", "p_op_yoy", [-1e9, -30, 0, 30, 100, 300, 1e9]),
                      ("prelim_earn", "p_op_turn", [-1.5, -0.75, -0.25, 0.25, 0.75, 1.5]),
                      ("pl_change", "pl_op_turn", [-1.5, -0.75, -0.25, 0.25, 0.75, 1.5]),
                      ("pl_change", "pl_sales_chg", [-1e9, -30, 0, 30, 100, 1e9])):
    col = X[:, FI[f]]
    for lo_, hi_ in zip(edges[:-1], edges[1:]):
        m = (COARSE_A == cat) & (col >= lo_) & (col < hi_)
        rr = {"cat": cat, "feat": f, "lo": lo_, "hi": hi_,
              **{per: stats(m & pm, 0) for per, pm in PER.items()}, **{per + "_o3": stats(m & pm, 1) for per, pm in PER.items()}}
        mag.append(rr)
        log(f"{cat:12s} {f:12s} [{lo_:g},{hi_:g}) | oc TR {short(rr['train'])} | VA {short(rr['valid'])} | TE {short(rr['test'])}")
        log(f"{'':12s} {'':12s} {'':14s} | o3 TR {short(rr['train_o3'])} | VA {short(rr['valid_o3'])} | TE {short(rr['test_o3'])}")
results["magnitude"] = mag

# ---------------------------------------------------------------- 탐색 (빔)
tr_m = PER["train"]
cat_conds = []
for level, arr in (("coarse", COARSE_A), ("fine", FINE_A)):
    for cat, k in Counter(arr[tr_m]).items():
        if k >= MIN_TR_N:
            cat_conds.append((level, cat))
feat_conds = []
for f in FEATS:
    if f == "hour":  # KIND 시각이 있는 달에만 값이 있어 구간별 분포가 달라진다 → 탐색에서 제외
        continue
    j = FI[f]
    col = X[tr_m, j]
    col = col[~np.isnan(col)]
    if len(col) < 50:
        continue
    uniq = np.unique(col)
    if f == "timing":
        for u in uniq:
            feat_conds.append((j, "==", float(u)))
        feat_conds.append((j, "in", (0.0,)))  # 장전 공시
        feat_conds.append((j, "in", (1.0,)))
        feat_conds.append((j, "in", (2.0, 3.0)))  # 장후·휴장
        continue
    if len(uniq) <= 6:
        for u in uniq:
            feat_conds.append((j, "==", float(u)))
            feat_conds.append((j, ">=", float(u)))
        continue
    for q in (10, 20, 33, 50, 67, 80, 90):
        e_ = float(np.percentile(col, q))
        feat_conds.append((j, ">=", e_))
        feat_conds.append((j, "<=", e_))
feat_conds = list(dict.fromkeys(feat_conds))
log(f"\nsearch: category conds={len(cat_conds)} feature conds={len(feat_conds)}")


def cond_mask(cd):
    if cd[0] in ("coarse", "fine"):
        return (COARSE_A if cd[0] == "coarse" else FINE_A) == cd[1]
    j, op, e_ = cd
    col = X[:, j]
    if op == ">=":
        return col >= e_
    if op == "<=":
        return col <= e_
    if op == "==":
        return col == e_
    return np.isin(col, e_)


CM = {}


def cm(cd):
    if cd not in CM:
        CM[cd] = cond_mask(cd)
    return CM[cd]


def fmt(rule):
    out = []
    for cd in rule:
        if cd[0] in ("coarse", "fine"):
            out.append(f"{cd[0]}={cd[1]}")
        else:
            j, op, e_ = cd
            if FEATS[j] == "timing":
                vals = e_ if op == "in" else (e_,)
                out.append("timing in " + "/".join(TIMING_INV[int(x)] for x in vals) if op != "<=" and op != ">=" else f"timing {op} {e_}")
            else:
                out.append(f"{FEATS[j]} {op} {e_:.3g}")
    return " & ".join(out)


search = {}
for tname, ti in T_IDX.items():
    seen = {}
    beam = []
    for cd in cat_conds:
        m = cm(cd)
        st = stats(m & tr_m, ti)
        if st and st["n"] >= MIN_TR_N and st["days"] >= MIN_TR_DAYS:
            seen[(cd,)] = st
            beam.append(((cd,), m))
    beam.sort(key=lambda x: -seen[x[0]]["lcb"])
    beam = beam[:BEAM * 2]
    for depth in range(2, MAX_DEPTH + 1):
        cand = []
        for rule, m in beam:
            used = {cd[0] for cd in rule}
            for cd in feat_conds:
                if cd[0] in used:
                    continue
                key = tuple(sorted(rule, key=str)) + (cd,)
                skey = tuple(sorted(map(str, key)))
                if skey in seen:
                    continue
                m2 = m & cm(cd)
                if (m2 & tr_m).sum() < MIN_TR_N:
                    continue
                st = stats(m2 & tr_m, ti)
                if st is None or st["n"] < MIN_TR_N or st["days"] < MIN_TR_DAYS:
                    continue
                seen[skey] = st
                cand.append((st["lcb"], rule + (cd,), m2, st))
        cand.sort(key=lambda x: -x[0])
        # 빔 다양성: 같은 범주에서 최대 8개
        per_cat = Counter()
        beam = []
        for lcb, rule, m2, st in cand:
            if per_cat[rule[0]] >= 8:
                continue
            per_cat[rule[0]] += 1
            beam.append((rule, m2))
            if len(beam) >= BEAM:
                break
        for lcb, rule, m2, st in cand[:3]:
            log(f"[{tname}] depth{depth} train lcb={lcb:.3f} {fmt(rule)} {short(st)}")
        search.setdefault(tname, []).extend((r, m2) for r, m2 in beam)
    # 학습 상위 → 검증
    pool = {}
    for rule, m in search[tname]:
        pool[fmt(rule)] = (rule, m)
    # depth1 범주 자체도 포함
    for cd in cat_conds:
        pool.setdefault(fmt((cd,)), ((cd,), cm(cd)))
    scored = []
    seen_sets = set()
    for name, (rule, m) in pool.items():
        st_tr = stats(m & tr_m, ti)
        # 학습에서 이미 유의(lcb>0)한 규칙만 검증 후보로 (학습에서 약한 규칙이 검증 운으로 뽑히는 것 방지)
        if not st_tr or st_tr["n"] < MIN_TR_N or st_tr["lcb"] <= 0:
            continue
        sig = hash(np.where(m)[0].tobytes())  # 같은 이벤트 집합(대분류=세분류 중복 등)은 한 번만
        if sig in seen_sets:
            continue
        seen_sets.add(sig)
        st_va = stats(m & PER["valid"], ti)
        if not st_va or st_va["n"] < MIN_VA_N:
            continue
        scored.append({"rule": name, "train": st_tr, "valid": st_va, "_m": m})
    scored.sort(key=lambda r: -r["valid"]["lcb"])
    final = []
    for r in [x for x in scored if x["valid"]["day_mean"] > 0][:8]:
        r["test"] = stats(r["_m"] & PER["test"], ti)
        r["test_other_target"] = stats(r["_m"] & PER["test"], 1 - ti)
        final.append(r)
    log(f"\n=== [{tname}] 검증 상위 → 시험(1회) ===")
    for r in final:
        log(f"{r['rule']}")
        log(f"   TR {short(r['train'])} | VA {short(r['valid'])} | TE {short(r['test'])} events/거래일={r['test']['n'] / NTD['test'] if r['test'] else 0:.2f}")
    for r in scored:
        r.pop("_m", None)
    results[f"search_{tname}"] = {"n_rules_scored": len(scored), "final": final, "valid_top30": scored[:30]}

json.dump(results, open(os.path.join(OUT, "disclosure_study.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1, default=str)
# 이벤트 CSV (검토용)
with open(os.path.join(OUT, "disclosure_events.csv"), "w", encoding="utf-8-sig") as fp:
    fp.write("entry_date,code,corp,coarse,fine,timing,report_nm,rcept_no," + ",".join(FEATS) + ",r_oc,r_o3,gap,up15,hi_from_open\n")
    for k, m in enumerate(meta):
        fp.write(",".join([m[1], m[0], m[5].replace(",", " "), m[2], m[3].replace(",", " "), m[7], m[6].replace(",", " "), m[4]]
                          + [f"{x:.4g}" if not np.isnan(x) else "" for x in X[k]] + [f"{x:.4g}" if not np.isnan(x) else "" for x in Y[k]]) + "\n")
log("saved", os.path.join(OUT, "disclosure_study.json"))
