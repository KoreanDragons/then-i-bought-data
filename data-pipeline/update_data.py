"""'그때 샀다면' 데이터의 최근 몇 달만 새로 받아 고친다. GitHub Actions가 매일 돌린다.

전체를 다시 받지 않고(build_data.py), 이미 있는 파일의 끝부분만 고친다:
  1. 모든 종목의 최근 몇 달 월봉을 야후에서 받는다. 이번 달 봉의 종가 = 가장 최근 거래일 종가다.
  2. 기존 시리즈의 같은 달 값을 바꾸고, 새 달이면 뒤에 붙인다.
  3. 고친 구간에서 한 달에 5배 넘게 오르거나 80% 넘게 내리면(액면분할 등) 그 종목만 처음부터 다시 받는다.
     다시 받아도 깨끗하지 않으면 예전 파일을 그대로 둔다.
  4. 야후에 없는 국내 종목은 네이버에서 최근 일봉을 받아 같은 방식으로 고친다.
  5. 환율(fx.json)과 미국 기준금리(rates.json)는 통째로 다시 만든다(작다).
  6. universe.json 의 asof 를 코스피의 가장 최근 거래일로 바꾼다.
  7. 저금통이 쓰는 지수·환율 일별 종가(daily/*.json, 최근 DAILY_DAYS 거래일)를 다시 만든다.

고친 종목이 전체의 MIN_OK_RATIO 보다 적으면 아무것도 쓰지 않고 실패로 끝난다.
그러면 Actions 가 올리지 않으므로 앱은 어제 파일을 계속 본다.

사용법:  python update_data.py --data <universe.json 이 있는 폴더> [--months 3] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import date, datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import FinanceDataReader as fdr
import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_data import (  # noqa: E402
    INDEXES,
    JUMP_DOWN,
    JUMP_UP,
    build_fx,
    download_monthly,
    download_naver_monthly,
    last_break,
    round_sig,
    series_payload,
)

MIN_OK_RATIO = 0.7
# 저금통 가치 계산에 쓰는 일별 종가. 저금통은 기록한 날부터 움직이므로 최근 2년이면 넉넉하다
DAILY_DAYS = 520
DAILY = {
    # 파일 이름: 야후 심볼
    "IDX-KOSPI": "^KS11",
    "IDX-SP500": "^GSPC",
    "fx": "KRW=X",
}
# 야후 일봉은 날이 빠질 때가 있다(2026-12-17 코스피). 이 이름은 FinanceDataReader(네이버) 값을 먼저 쓰고 빈 날만 야후로 채운다
DAILY_FDR = {"IDX-KOSPI": "KS11"}
FX_MIN, FX_MAX = 500.0, 3000.0
# 장이 아직 안 끝난 날의 봉은 종가가 아니라 장중 가격이다. 그 시장 시각으로 이 시각 전이면 오늘 봉을 뺀다
# (예약 실행이 늦어지거나 손으로 장중에 돌려도 저금통에 장중 가격이 '종가'로 들어가지 않게)
DAILY_CLOSE = {
    "IDX-KOSPI": ("Asia/Seoul", dtime(16, 0)),
    "IDX-SP500": ("America/New_York", dtime(16, 30)),
    "fx": ("Asia/Seoul", dtime(16, 0)),
}


def last_closed_day(name: str, now: datetime | None = None) -> date:
    """이 시장에서 종가가 확정된 가장 늦은 날짜(달력 기준, 휴장일은 따지지 않는다)"""
    tz, close_at = DAILY_CLOSE[name]
    local = (now or datetime.now(ZoneInfo("UTC"))).astimezone(ZoneInfo(tz))
    today = local.date()
    return today if local.time() >= close_at else date.fromordinal(today.toordinal() - 1)
INDEX_YAHOO = {id_: yahoo for id_, yahoo, _name, _market in INDEXES}


def yahoo_symbol(item: list) -> str:
    id_, _name, market, kind = item[0], item[1], item[2], item[3]
    if kind == "I":
        return INDEX_YAHOO[id_]
    if market in ("KS", "KQ"):
        return f"{id_}.{market}"
    return id_.replace(".", "-")


def jumps_from(p: list[float], first: int) -> bool:
    """first 번째 값부터 끝까지, 바로 앞 달과 비교해 급변이 있는지"""
    for i in range(max(1, first), len(p)):
        if p[i - 1] > 0 and (p[i] / p[i - 1] > JUMP_UP or p[i] / p[i - 1] < JUMP_DOWN):
            return True
    return False


def patch(old: dict, recent: pd.Series, last_month: pd.Period) -> dict | None:
    """기존 시리즈 old 의 끝부분을 recent(월 → 종가)로 고친다. 급변이 생기면 None"""
    start = pd.Period(old["s"], freq="M")
    p = list(old["p"])
    first_changed = None
    for per, v in recent.items():
        if per > last_month or not (v > 0):
            continue
        i = (per - start).n
        if i < 0:
            continue
        while len(p) < i:  # 거래가 없던 달은 직전 값으로 채운다
            p.append(p[-1])
        val = round_sig(float(v))
        if i < len(p):
            p[i] = val
        else:
            p.append(val)
        first_changed = i if first_changed is None else min(first_changed, i)
    if first_changed is None:
        return old
    if jumps_from(p, first_changed):
        return None
    return {"s": old["s"], "p": p}


def refetch_full(item: list, yahoo: str) -> dict | None:
    """급변이 생긴 종목을 처음부터 다시 받는다. 깨끗하면 새 시리즈, 아니면 None"""
    s = download_monthly([yahoo], chunk_size=1).get(yahoo)
    if s is not None:
        d = series_payload(s)
        if last_break(d["p"]) == 0:
            return d
    if item[2] in ("KS", "KQ") and item[3] != "I":
        m = download_naver_monthly(item[0])
        if m is not None:
            d = series_payload(m)
            if last_break(d["p"]) == 0:
                return d
    return None


def build_daily(out: Path) -> bool:
    """daily/<이름>.json = {"d": ["YYYY-MM-DD", ...], "p": [종가, ...]}. 하나라도 못 받으면 그 파일은 그대로 둔다"""
    folder = out / "daily"
    folder.mkdir(parents=True, exist_ok=True)
    ok = True
    for name, sym in DAILY.items():
        df = None
        for attempt in range(3):
            try:
                df = yf.download(sym, period="3y", interval="1d", progress=False, auto_adjust=False)
                if df is not None and not df.empty:
                    break
            except Exception as e:  # noqa: BLE001
                print(f"일별 {name} 실패({attempt + 1}/3): {e!r}", file=sys.stderr)
            time.sleep(3)
        close = None
        if df is not None and not df.empty:
            close = df["Close"]
            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0]
            close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
        if name in DAILY_FDR:
            try:
                start = (pd.Timestamp.today() - pd.DateOffset(years=3)).strftime("%Y-%m-%d")
                nav = fdr.DataReader(DAILY_FDR[name], start)["Close"]
                nav.index = pd.to_datetime(nav.index).tz_localize(None).normalize()
                close = nav if close is None else nav.combine_first(close)
            except Exception as e:  # noqa: BLE001
                print(f"일별 {name} 네이버 실패: {e!r}", file=sys.stderr)
        if close is None or close.empty:
            ok = False
            continue
        s = close.dropna()
        s = s[s > 0]
        if name == "fx":
            s = s[(s >= FX_MIN) & (s <= FX_MAX)]
        s.index = pd.to_datetime(s.index).date
        closed = last_closed_day(name)
        s = s[[d <= closed for d in s.index]]
        s = s[~pd.Index(s.index).duplicated(keep="last")].sort_index().iloc[-DAILY_DAYS:]
        if len(s) < 100:
            ok = False
            continue
        payload = {"d": [d.isoformat() for d in s.index], "p": [round_sig(float(v)) for v in s.values]}
        (folder / f"{name}.json").write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        print(f"일별 {name}: {payload['d'][0]} ~ {payload['d'][-1]} ({len(s)}일)")
    return ok


def latest_trading_day() -> str:
    """코스피의 가장 최근 거래일. 못 받으면 오늘"""
    for attempt in range(3):
        try:
            df = yf.download("^KS11", period="10d", interval="1d", progress=False, auto_adjust=False)
            if df is not None and not df.empty:
                return pd.to_datetime(df.index.max()).date().isoformat()
        except Exception as e:  # noqa: BLE001
            print(f"기준일 받기 실패({attempt + 1}/3): {e!r}", file=sys.stderr)
            time.sleep(3)
    return date.today().isoformat()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="universe.json 과 prices/ 가 있는 폴더")
    ap.add_argument("--months", type=int, default=3, help="최근 몇 달을 다시 받을지")
    ap.add_argument("--limit", type=int, default=None, help="테스트용: 앞에서 N개 종목만")
    ap.add_argument("--daily-only", action="store_true", help="지수·환율 일별 종가만 다시 만든다")
    args = ap.parse_args()

    out = Path(args.data)
    if args.daily_only:
        sys.exit(0 if build_daily(out) else "일별 종가를 다 받지 못했어요.")

    uni_path = out / "universe.json"
    uni = json.loads(uni_path.read_text(encoding="utf-8"))
    items: list[list] = uni["items"]
    if args.limit:
        items = items[: args.limit] + [i for i in items if i[3] == "I"]

    today = pd.Timestamp.today()
    last_month = today.to_period("M")
    since = (last_month - (args.months - 1)).start_time.strftime("%Y-%m-%d")
    print(f"종목 {len(items)}개, {since} 부터 다시 받기")

    by_yahoo = {yahoo_symbol(i): i for i in items}
    symbols = list(by_yahoo) + ["KRW=X"]
    recent = download_monthly(symbols, start=since)
    missing = [s for s in by_yahoo if s not in recent]
    if missing:
        print(f"재시도(작게 나눠서): {len(missing)}개")
        recent.update(download_monthly(missing, chunk_size=10, start=since))

    updated: dict[str, dict] = {}
    ok = refetched = kept = 0
    naver_targets: list[list] = []

    for yahoo, item in by_yahoo.items():
        f = out / "prices" / f"{item[0]}.json"
        if not f.exists():
            continue
        old = json.loads(f.read_text(encoding="utf-8"))
        s = recent.get(yahoo)
        if s is None:
            if item[2] in ("KS", "KQ") and item[3] != "I":
                naver_targets.append(item)
            else:
                kept += 1
            continue
        new = patch(old, s, last_month)
        if new is None:
            full = refetch_full(item, yahoo)
            if full is None:
                kept += 1
                print(f"  급변, 그대로 둠: {item[0]} {item[1]}")
                continue
            new = full
            refetched += 1
        updated[item[0]] = new
        ok += 1

    if naver_targets:
        print(f"네이버로 고치기: {len(naver_targets)}개")
        for n, item in enumerate(naver_targets, 1):
            f = out / "prices" / f"{item[0]}.json"
            old = json.loads(f.read_text(encoding="utf-8"))
            m = download_naver_monthly(item[0], start=since)
            new = patch(old, m, last_month) if m is not None and len(m) else None
            if new is None:
                kept += 1
            else:
                updated[item[0]] = new
                ok += 1
            if n % 50 == 0:
                print(f"  {n}/{len(naver_targets)}")

    total = len(by_yahoo)
    print(f"고침 {ok} (그중 처음부터 다시 받음 {refetched}) / 그대로 둠 {kept} / 전체 {total}")
    if ok < total * MIN_OK_RATIO:
        sys.exit(f"고친 종목이 너무 적어요({ok}/{total}). 아무것도 쓰지 않아요.")

    for id_, d in updated.items():
        (out / "prices" / f"{id_}.json").write_text(json.dumps(d, separators=(",", ":")), encoding="utf-8")

    fx = build_fx(recent.get("KRW=X"))
    (out / "fx.json").write_text(json.dumps(series_payload(fx), separators=(",", ":")), encoding="utf-8")

    rates = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parent / "build_rates.py"), "--out", str(out / "rates.json")],
        check=False,
    )
    if rates.returncode != 0:
        print("미국 기준금리를 못 받아 예전 파일을 그대로 둬요.", file=sys.stderr)

    if not build_daily(out):
        print("일별 종가 일부를 못 받아 예전 파일을 그대로 둬요.", file=sys.stderr)

    uni["asof"] = latest_trading_day()
    uni_path.write_text(json.dumps(uni, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"완료: 기준일 {uni['asof']}")


if __name__ == "__main__":
    main()
