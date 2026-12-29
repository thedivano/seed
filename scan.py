"""종목 발굴: 코스피·코스닥 전체에서
  1) 종가가 볼린저밴드 하단과 20일선 사이에 있고
  2) 거래량이 직전 20일 평균의 500% 이상으로 튄
종목을 찾아 state/found.json 에 날짜와 함께 쌓아요. 시드 페이지의 '발굴' 목록에 나와요.
상한가(전일 대비 +29.5% 이상 마감) 종목도 kind="up" 으로 같이 쌓아요. 시드의 '상한가' 목록에 나와요.
새로 발굴되면 ntfy 로 알려요. 전에 나왔던 종목도 다시 발굴되면 알리고, 최근 2거래일 안에 발굴된 종목은
쉬어요 (상한가 목록은 알리지 않음).
"""
import json
import os
import re
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import requests

import alert
from alert import KST, UA, _yh, fetch_candles
import themes

VOL_X = 5.0          # 거래량이 직전 20일 평균의 이 배수 이상
MIN_AVG_VOL = 50_000  # 직전 20일 평균 거래량이 이 주식 수 이상
MIN_MCAP = 1000       # 시가총액(억 원)이 이 이상인 종목만
MIN_VALUE = 10e8     # 그날 거래대금이 이 금액(원) 이상인 종목만 (너무 작은 종목 거르기)
LOOKBACK = 5         # 최근 며칠치 신호를 확인할지 (빠진 날 메우기)
KEEP_DAYS = 30       # 이 기간이 지난 발굴 기록은 지움
LIMIT_FROM = "20261101"  # 상한가 종목은 이 날부터 모음
LIMIT_MIN_AVG_VOL = 100_000  # 상한가 종목도 직전 20일 평균 거래량이 이 주식 수 이상인 것만
LIMIT_PCT = 29.5     # 전일 종가 대비 이 % 이상으로 마감하면 상한가로 봄 (가격제한폭 30%, 호가 단위 내림 감안)
FOUND = Path(__file__).parent / "state" / "found.json"


def market_list(mkt):
    """네이버 모바일 시가총액 순 목록에서 일반 주식만 [(코드, 이름, 상장주식수)]."""
    out, page = [], 1
    while page < 40:
        r = requests.get(f"https://m.stock.naver.com/api/stocks/marketValue/{mkt}",
                         params={"page": page, "pageSize": 100}, headers=UA, timeout=15)
        r.raise_for_status()
        d = r.json()
        rows = d.get("stocks") or []
        if not rows:
            break
        for s in rows:
            code, name = str(s.get("itemCode", "")), str(s.get("stockName", ""))
            kind = str(s.get("stockEndType", "stock")).lower()
            if not re.fullmatch(r"\d{6}", code) or kind not in ("stock", ""):
                continue
            if "스팩" in name or "ETN" in name:
                continue
            try:  # 상장주식수 = 시가총액 / 종가 (그날 종가로 시가총액을 다시 계산하려고)
                shares = float(s.get("marketValueRaw") or 0) / float(s.get("closePriceRaw") or 0)
            except (TypeError, ValueError, ZeroDivisionError):
                shares = 0
            out.append((code, name, shares))
        total = int(d.get("totalCount") or 0)
        if total and page * 100 >= total:
            break
        page += 1
    return out


def check(code, name, mkt, shares=0):
    try:
        c = fetch_candles(code, days=200)
    except Exception:
        return [], None, None
    hits = []
    for back in range(LOOKBACK):
        i = len(c) - 1 - back
        if i < 40:
            break
        closes = [r[4] for r in c[i - 19:i + 1]]
        vols = [r[5] for r in c[i - 20:i]]
        date, o, h, l, close, vol = c[i]
        ma20 = sum(closes) / 20
        lower = ma20 - 2 * statistics.pstdev(closes)
        avg = sum(vols) / 20
        if not (lower <= close <= ma20) or avg < MIN_AVG_VOL or vol < VOL_X * avg or close * vol < MIN_VALUE or close * shares / 1e8 < MIN_MCAP:
            continue
        prev = c[i - 1][4]
        hits.append({
            "id": f"{code}_{date}", "prev": c[i - 1][0], "prev2": c[i - 2][0], "code": code, "name": name, "market": mkt, "date": date,
            "close": int(close), "chg": round((close - prev) / prev * 100, 2) if prev else 0,
            "volx": round(vol / avg, 2), "value": round(close * vol / 1e8), "vol": int(vol),
            "mcap": round(close * shares / 1e8),
            "ma20": int(round(ma20)), "lower": int(round(lower)),
        })
    # 상한가: LIMIT_FROM 이후(보관 기간 안)의 모든 날
    cut = max(LIMIT_FROM, (datetime.now(KST) - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d"))
    for i in range(max(21, 1), len(c)):
        date, o, h, l, close, vol = c[i]
        prev = c[i - 1][4]
        if date < cut or not prev or (close - prev) / prev * 100 < LIMIT_PCT:
            continue
        closes = [r[4] for r in c[max(0, i - 19):i + 1]]
        vols = [r[5] for r in c[max(0, i - 20):i]]
        ma20 = sum(closes) / len(closes)
        lower = ma20 - 2 * statistics.pstdev(closes)
        avg = sum(vols) / len(vols) if vols else 0
        if avg < LIMIT_MIN_AVG_VOL:
            continue
        hits.append({
            "id": f"up_{code}_{date}", "kind": "up", "prev": c[i - 1][0], "code": code, "name": name, "market": mkt,
            "date": date, "close": int(close), "chg": round((close - prev) / prev * 100, 2),
            "volx": round(vol / avg, 2) if avg else 0, "value": round(close * vol / 1e8), "vol": int(vol),
            "mcap": round(close * shares / 1e8), "ma20": int(round(ma20)), "lower": int(round(lower)),
        })
    # 미니 차트용 일봉 (최근 130일: 60봉 + 이동평균 60일 계산분) "날짜,시가,고가,저가,종가;..."
    day = ";".join(f"{r[0]},{int(r[1])},{int(r[2])},{int(r[3])},{int(r[4])},{int(r[5])}" for r in c[-130:]) if c else ""
    return hits, ((c[-1][0], c[-1][4], day) if c else None), themes.metrics(c, shares)


def reasons(code, date, prev):
    """거래량이 터진 이유를 짐작할 수 있게: 전날 장 마감(15:30) 뒤 ~ 그날 사이의 공시·뉴스 제목 최대 4개."""
    start, end = prev + "1530", date + "2359"
    out = []
    try:  # 공시
        r = requests.get(f"https://m.stock.naver.com/api/stock/{code}/disclosure", params={"pageSize": 20, "page": 1},
                         headers=UA, timeout=10)
        for d in r.json() or []:
            t = str(d.get("datetime", "")).replace("-", "").replace("T", "").replace(":", "")[:12]
            if start <= t <= end:
                out.append({"k": "공시", "t": d.get("title", ""), "d": t,
                            "u": f"https://m.stock.naver.com/domestic/stock/{code}/disclosure"})
    except Exception:
        pass
    news = []
    try:  # 뉴스 (최신순으로 오니 기간보다 오래되면 멈춤)
        for page in range(1, 8):
            r = requests.get(f"https://m.stock.naver.com/api/news/stock/{code}", params={"pageSize": 20, "page": page},
                             headers=UA, timeout=10)
            groups = r.json() or []
            if not groups:
                break
            oldest = "9"
            for g in groups:
                for n in g.get("items", [])[:1]:  # 같은 내용 기사 묶음은 대표 1개만
                    t = str(n.get("datetime", ""))
                    oldest = min(oldest, t)
                    if start <= t <= end:
                        news.append({"k": n.get("officeName", "뉴스"), "t": n.get("titleFull") or n.get("title", ""),
                                     "d": t, "u": n.get("mobileNewsUrl", "")})
            if oldest < start:
                break
    except Exception:
        pass
    news.sort(key=lambda x: x["d"], reverse=True)
    return (out + news)[:4]


def group_map(kind):
    """kind = "industry"(업종) 또는 "theme"(테마). 종목코드 -> [(이름, 그룹 종목 수)]"""
    groups, page = [], 1
    while page < 20:
        try:
            d = requests.get(f"https://m.stock.naver.com/api/stocks/{kind}", params={"page": page, "pageSize": 100},
                             headers=UA, timeout=15).json()
        except Exception:
            break
        groups += d.get("groups") or []
        if not d.get("groups") or page * 100 >= int(d.get("totalCount") or 0):
            break
        page += 1

    def members(g):
        codes, pg = [], 1
        while pg < 10:
            try:
                d = requests.get(f"https://m.stock.naver.com/api/stocks/{kind}/{g['no']}",
                                 params={"page": pg, "pageSize": 100}, headers=UA, timeout=15).json()
            except Exception:
                break
            st = d.get("stocks") or []
            codes += [x.get("itemCode") for x in st]
            if len(st) < 100:
                break
            pg += 1
        return g, codes

    out = {}
    with ThreadPoolExecutor(8) as ex:
        for g, codes in ex.map(members, groups):
            for c in codes:
                out.setdefault(c, []).append((g.get("name", ""), int(g.get("totalCount") or 999)))
    return out


def extra_info(x):
    """그날 외국인·기관·개인 순매수(주), 지금 PER·PBR."""
    def n(v):
        try:
            return int(str(v).replace(",", "").replace("+", ""))
        except (TypeError, ValueError):
            return None
    # 최근 30거래일 외국인·기관·개인 순매수(주)와 그날 종가 -> 카드의 수급 차트. [[날짜, 외국인, 기관, 개인, 종가], ...] 오래된 날이 앞
    try:
        rows = requests.get(f"https://m.stock.naver.com/api/stock/{x['code']}/trend", params={"pageSize": 30},
                            headers=UA, timeout=10).json()
        flow = []
        for r in rows or []:
            q = [n(r.get(k)) for k in ("foreignerPureBuyQuant", "organPureBuyQuant", "individualPureBuyQuant", "closePrice")]
            if r.get("bizdate") and q[0] is not None:
                flow.append([r["bizdate"], *q])
            if r.get("bizdate") == x["date"] and "frg" not in x:
                x["frg"], x["org"], x["ind"] = q[0], q[1], q[2]
        if flow:
            x["flow"] = sorted(flow)
    except Exception:
        pass
    # 실적: 매출액·영업이익(억 원) 연간·분기, 증권사 전망치(컨센서스)는 est=1
    fin = {}
    for per, key in (("annual", "y"), ("quarter", "q")):
        try:
            d = requests.get(f"https://m.stock.naver.com/api/stock/{x['code']}/finance/{per}", headers=UA, timeout=10).json()
            fi = d.get("financeInfo") or {}
            rows = {r.get("title"): r.get("columns") or {} for r in fi.get("rowList") or []}
            out = []
            for t in fi.get("trTitleList") or []:
                k = t.get("key")
                rv, op = n((rows.get("매출액") or {}).get(k, {}).get("value")), n((rows.get("영업이익") or {}).get(k, {}).get("value"))
                if rv is not None or op is not None:
                    out.append([k, rv, op, 1 if t.get("isConsensus") == "Y" else 0])
            if out:
                fin[key] = out
        except Exception:
            pass
    if fin:
        x["fin"] = fin
    try:
        d = requests.get(f"https://m.stock.naver.com/api/stock/{x['code']}/integration", headers=UA, timeout=10).json()
        for t in d.get("totalInfos") or []:
            if t.get("code") in ("per", "pbr"):
                x[t["code"]] = str(t.get("value") or "")
    except Exception:
        pass


# ---------- 새로 발굴된 종목 알림 (모양은 관심종목 알림과 같음) ----------
RETRY_WAIT = 60  # 전송 한도에 걸리면 이만큼(초) 쉬었다가
RETRY_MAX = 3    # 이 횟수까지 다시 보내 봄


def new_finds(items, prev_ids):
    """직전 목록에 없던 새 신호 (id = 종목_날짜). 전에 나왔던 종목도 새 날짜로 다시 나오면 포함.
    최근 2거래일(prev, prev2) 안에 발굴된 종목은 뺌. 종목마다 가장 최근 신호 1개, 상한가 제외"""
    ids = prev_ids | {x["id"] for x in items if x.get("kind") != "up"}
    out = {}
    for x in items:
        if x.get("kind") == "up" or x["id"] in prev_ids:
            continue
        if not any(f"{x['code']}_{x.get(k)}" in ids for k in ("prev", "prev2")):
            out.setdefault(x["code"], x)
    return list(out.values())


def fill_price(code, market, name):
    """알림에 쓰는 지금 가격·전일 대비를 채움. 실시간 시세(장이 닫혔으면 None)를 돌려줌"""
    if market == "US":
        q, (_, px, _) = None, alert.us_load(code)
    else:
        q = alert.fetch_quote(code)
        px = q["price"] if q else None
    krx = alert.KRX.get(code) or [None] * 6
    px, base = px or krx[0], krx[3]
    if px and base:
        alert.NAMES[code] = name
        alert.PRICE_INFO[code] = (px, (px - base) / base * 100)
    return q


def fill_board():
    """알림 끝에 붙는 관심종목 [지금 가격] 목록. 못 받은 종목은 빼고 보냄"""
    rows = [w for w in alert.load_watchlist() if w["alert"]]

    def one(w):
        try:
            fill_price(w["code"], w["market"], w["name"])
        except Exception as e:
            print(f"[지금 가격 실패] {w['name']}: {e}")

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(one, rows))
    alert.ALERT_ON[:] = list(dict.fromkeys(w["code"] for w in rows))


def send_find(topic, x, live_day):
    """발굴 종목 하나를 차트 사진과 함께 보냄. 전송에 실패하면 오류를 넘김.
    live_day: 장중에 훑었으면 그날 날짜 (그날 신호는 거래량·종가가 아직 확정 전)"""
    code, name = x["code"], x["name"]
    q = None
    try:
        q = fill_price(code, "KR", name)
    except Exception as e:
        print(f"[시세 실패] {name}: {e}")
    if code not in alert.PRICE_INFO:  # 지금 가격을 못 받으면 신호가 난 날의 종가로
        alert.NAMES[code] = name
        alert.PRICE_INFO[code] = (x["close"], x["chg"])
    gap = (x["close"] - x["ma20"]) / x["ma20"] * 100 if x["ma20"] else 0
    msg = f"거래량 {x['volx']:.1f}배 · 20일선 {gap:+.1f}% · 신호일 {x['date'][4:6]}/{x['date'][6:]}"
    if x["date"] == live_day:
        msg += " (장중, 확정 전)"
    png = None
    try:
        from chart_image import daily_chart_png
        rows = alert.merge_live(fetch_candles(code), q, datetime.now(KST).strftime("%Y%m%d"))
        png = daily_chart_png(code, rows[-alert.CHART_DAYS:], f"volume x{x['volx']:.1f}")
    except Exception as e:
        print(f"[차트 이미지 실패] {e}")
    if png:
        alert.send_ntfy_image(topic, f"발굴: {name}", msg, png, code)
    else:
        alert.send_ntfy(topic, f"발굴: {name}", msg, code=code)


def notify(finds, live_day=""):
    """새 종목을 하나씩 알림. 실패해도 프로그램은 멈추지 않고 건수만 남김."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if finds and not topic:
        print("::warning title=발굴 알림 못 보냄::NTFY_TOPIC 이 비어 있어요")
        return
    ok = fail = net = retry = 0
    stop = ""
    if finds:
        fill_board()
    for i, x in enumerate(finds):
        while True:
            try:
                send_find(topic, x, live_day)
                ok, net = ok + 1, 0
                print(f"[발굴 알림] {x['name']}")
                break
            except Exception as e:
                print(f"[알림 실패] {x['name']}: {e}")
                if alert.rate_limited(e) and retry < RETRY_MAX:
                    retry += 1
                    time.sleep(RETRY_WAIT)
                    continue
                fail += 1
                net = net + 1 if isinstance(e, (requests.ConnectionError, requests.Timeout)) else 0
                stop = "ntfy 전송 한도에 걸림" if alert.rate_limited(e) else "ntfy 에 연결이 안 됨" if net >= 2 else ""
                break
        if stop:
            break
    line = f"[알림 결과] 새 발굴 {len(finds)} · 성공 {ok} · 실패 {fail} · 안 보냄 {len(finds) - ok - fail}" + (f" ({stop})" if stop else "")
    print(line)
    if ok < len(finds):
        print(f"::warning title=발굴 알림 전송 실패::{line}")


def main():
    started = datetime.now(KST)
    live_day = started.strftime("%Y%m%d") if started.hour * 100 + started.minute < 1530 else ""
    universe = []
    for mkt in ("KOSPI", "KOSDAQ"):
        lst = market_list(mkt)
        print(f"{mkt}: {len(lst)}종목")
        universe += [(c, n, mkt, sh) for c, n, sh in lst]
    if not universe:
        print("종목 목록을 못 받았어요")
        sys.exit(1)

    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda a: check(*a), universe))
    found = [h for hs, _, _ in res for h in hs]
    last = {a[0]: lp for a, (_, lp, _) in zip(universe, res) if lp}
    met = {a[0]: m for a, (_, _, m) in zip(universe, res) if m}  # 테마 대장주 계산용
    names = {a[0]: a[1] for a in universe}  # 종목별 가장 최근 종가

    old = {}
    prev_ids = None  # 직전 발굴 목록의 신호들 (목록이 없거나 깨졌으면 None: 전부 새것으로 보여서 알림을 쉼)
    if FOUND.exists():
        try:
            old = {x["id"]: x for x in json.loads(FOUND.read_text(encoding="utf-8"))["items"]}
            prev_ids = {x["id"] for x in old.values() if x.get("kind") != "up"}
        except Exception:
            old = {}
    for h in found:
        if old.get(h["id"], {}).get("news"):  # 이미 찾은 이유는 유지 (비어 있으면 다시 찾음)
            h["news"] = old[h["id"]]["news"]
        old[h["id"]] = h  # 최근 5일 신호는 새 값(거래량·시가총액 등)으로 덮어씀
    for x in old.values():  # 거래량이 터진 이유 (한 번 찾으면 그대로 둠)
        if "news" not in x and x.get("prev"):
            x["news"] = reasons(x["code"], x["date"], x["prev"])
    try:  # 어떤 관련주인지: 업종 1개 + 테마 최대 3개 (종목 수가 적은 테마일수록 구체적이라 앞에)
        ind, thm = group_map("industry"), group_map("theme")
        try:  # 테마 대장주 (한국: 네이버 테마, 미국: 정해 둔 테마)
            th = {"updatedAt": datetime.now(KST).isoformat(timespec="minutes"),
                  "KR": themes.kr_curated(met, names), "KR_ALL": themes.kr_themes(thm, met, names),
                  "US": themes.us_themes(_yh)}
            print("한국 테마 종목 확인:", {t: [names.get(c, "??"+c) for c in cs] for t, cs in themes.KR_THEMES.items()})
            (FOUND.parent / "themes.json").write_text(json.dumps(th, ensure_ascii=False), encoding="utf-8")
            print("테마:", [t["theme"] for t in th["KR"][:8]], [t["theme"] for t in th["US"][:5]])
        except Exception as e:
            print("테마 실패:", e)
        for x in old.values():
            if x["code"] in ind:
                x["sector"] = ind[x["code"]][0][0]
            if x["code"] in thm:
                x["themes"] = [n for n, _ in sorted(thm[x["code"]], key=lambda t: t[1])[:3]]
    except Exception as e:
        print("업종·테마 실패:", e)
    with ThreadPoolExecutor(8) as ex:  # 수급·PER·PBR
        list(ex.map(extra_info, old.values()))
    for x in old.values():  # 발굴 뒤 지금 얼마인지 보려고 오늘 종가를 붙임
        if x["code"] in last:
            x["nowDate"], now, x["day"] = last[x["code"]]
            x["now"] = int(now)
    cut = (datetime.now(KST) - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
    items = sorted((x for x in old.values() if x["date"] >= cut and (x.get("kind") == "up" and x.get("vol", 0) / max(x.get("volx", 0), 1e-9) >= LIMIT_MIN_AVG_VOL or x.get("kind") != "up" and x.get("volx", 0) >= VOL_X and x.get("mcap", 0) >= MIN_MCAP and x.get("vol", 0) / max(x.get("volx", 1), 1e-9) >= MIN_AVG_VOL)), key=lambda x: (x["date"], x["volx"]), reverse=True)

    FOUND.parent.mkdir(exist_ok=True)
    FOUND.write_text(json.dumps({"updatedAt": datetime.now(KST).isoformat(timespec="minutes"), "items": items},
                                ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"이번에 찾은 신호 {len(found)}개 (상한가 {sum(h.get('kind') == 'up' for h in found)}) · 목록 {len(items)}개")
    for h in found[:30]:
        print(h["date"], h["name"], f"거래량 {h['volx']}배", h["close"])

    # 결과를 저장한 뒤에 알림 (알림이 막혀도 발굴 목록은 남게)
    if prev_ids is None:
        print("::warning title=발굴 알림 쉼::직전 발굴 목록을 못 읽어서 이번에는 알림을 보내지 않아요")
        return
    try:
        notify(new_finds(items, prev_ids), live_day)
    except Exception as e:
        print(f"::warning title=발굴 알림 실패::{e}")


if __name__ == "__main__":
    main()
