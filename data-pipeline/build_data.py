"""'그때 샀다면' 미니앱용 월별 주가 데이터를 만든다.

출력 (기본: ../then-i-bought/public/data):
  universe.json        종목 목록  {"asof": "YYYY-MM-DD", "items": [[id, name, market, kind, alias], ...]}
  fx.json              원/달러 월말 환율  {"s": "YYYY-MM", "p": [...]}
  prices/<id>.json     종목별 월말 수정주가(배당·분할 반영)  {"s": "YYYY-MM", "p": [...]}

market: KS(코스피) / KQ(코스닥) / US(미국)
kind:   S(주식) / E(ETF) / I(지수, 비교용)

사용법:  python -I build_data.py [--out DIR] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import date
from pathlib import Path

import FinanceDataReader as fdr
import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from us_aliases import US_ALIASES, US_ETFS  # noqa: E402

START = "2000-01-01"
CHUNK = 80

INDEXES = [
    # (id, yahoo symbol, name, market)
    ("IDX-KOSPI", "^KS11", "코스피 지수", "KS"),
    ("IDX-KOSDAQ", "^KQ11", "코스닥 지수", "KQ"),
    ("IDX-SP500", "^GSPC", "S&P 500 지수", "US"),
    ("IDX-NASDAQ", "^IXIC", "나스닥 종합지수", "US"),
]


def build_universe(limit: int | None) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()

    def add(id_: str, yahoo: str, name: str, market: str, kind: str, alias: str = "") -> None:
        if id_ in seen:
            return
        seen.add(id_)
        items.append({"id": id_, "yahoo": yahoo, "name": name, "market": market, "kind": kind, "alias": alias})

    krx = fdr.StockListing("KRX")
    krx = krx[krx["Market"].isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"])]
    for _, r in krx.iterrows():
        code = str(r["Code"]).zfill(6)
        market = "KS" if r["Market"] == "KOSPI" else "KQ"
        add(code, f"{code}.{market}", str(r["Name"]).strip(), market, "S")

    etf = fdr.StockListing("ETF/KR")
    for _, r in etf.iterrows():
        code = str(r["Symbol"]).zfill(6)
        add(code, f"{code}.KS", str(r["Name"]).strip(), "KS", "E")

    sp = fdr.StockListing("S&P500")
    for _, r in sp.iterrows():
        sym = str(r["Symbol"]).strip().upper()
        add(sym, sym.replace(".", "-"), str(r["Name"]).strip(), "US", "S", US_ALIASES.get(sym, ""))

    # S&P500에 없는 유명 미국 종목(나스닥 대형주 등)과 대표 ETF
    for sym, (name, alias, kind) in US_ETFS.items():
        add(sym, sym.replace(".", "-"), name, "US", kind, alias)

    for id_, yahoo, name, market in INDEXES:
        add(id_, yahoo, name, market, "I")

    if limit:
        items = items[:limit] + [i for i in items if i["kind"] == "I"]
    return items


def download_monthly(symbols: list[str], chunk_size: int = CHUNK, start: str = START) -> dict[str, pd.Series]:
    """yahoo 심볼 목록 → {symbol: 월말 종가 Series(index=Period[M])}

    종가는 액면분할만 반영하고 배당은 제외한다(auto_adjust=False의 Close).
    네이버 폴백 데이터·지수와 기준을 맞추기 위해서다.
    """
    out: dict[str, pd.Series] = {}
    for i in range(0, len(symbols), chunk_size):
        chunk = symbols[i : i + chunk_size]
        df = None
        for attempt in range(3):
            try:
                df = yf.download(
                    chunk, start=start, interval="1mo", auto_adjust=False,
                    group_by="column", threads=True, progress=False,
                )
                break
            except Exception as e:  # noqa: BLE001
                print(f"  chunk {i} 실패({attempt + 1}/3): {e!r}", file=sys.stderr)
                time.sleep(5 * (attempt + 1))
        else:
            continue
        if df is None or df.empty:
            continue
        close = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]].rename(columns={"Close": chunk[0]})
        for sym in close.columns:
            s = close[sym].dropna()
            s = s[s > 0]
            if len(s) >= 2:
                s.index = pd.to_datetime(s.index).to_period("M")
                s = s[~s.index.duplicated(keep="last")].sort_index()
                out[sym] = s
        print(f"  {min(i + chunk_size, len(symbols))}/{len(symbols)} 완료 (누적 {len(out)}개)")
        time.sleep(1)
    return out


def download_naver_monthly(code: str, start: str = START) -> pd.Series | None:
    """국내 종목 폴백: 네이버 일봉(FinanceDataReader) → 월말 종가"""
    try:
        df = fdr.DataReader(code, start)
    except Exception:  # noqa: BLE001
        return None
    if df is None or df.empty or "Close" not in df:
        return None
    s = df["Close"].dropna()
    s = s[s > 0]
    if len(s) < (20 if start == START else 1):
        return None
    m = s.groupby(pd.to_datetime(s.index).to_period("M")).last()
    return m.sort_index()


FX_MIN, FX_MAX = 500.0, 3000.0  # 1달러 원화 환율의 정상 범위 (밖이면 데이터 오류)


def clean_fx(s: pd.Series) -> pd.Series:
    """범위 밖 값(야후의 1/10000 오류 등)을 지우고 직전 값으로 채운다."""
    s = s.where((s >= FX_MIN) & (s <= FX_MAX))
    return s.ffill().dropna()


def build_fx(yahoo_fx: pd.Series | None) -> pd.Series:
    """원/달러 월말 환율. 미국 연준(FRED DEXKOUS)을 우선 쓰고, 실패하면 야후 값을 정리해 쓴다."""
    try:
        df = fdr.DataReader("FRED:DEXKOUS", START)
        s = df.iloc[:, 0].dropna()
        s = s.groupby(pd.to_datetime(s.index).to_period("M")).last().sort_index()
        s = clean_fx(s)
        if len(s) > 100:
            # FRED는 며칠 늦게 갱신되므로, 최근 달이 비면 야후 값으로 이어 붙인다
            if yahoo_fx is not None:
                y = clean_fx(yahoo_fx)
                tail = y[y.index > s.index.max()]
                s = pd.concat([s, tail])
            print(f"환율: FRED {s.index.min()} ~ {s.index.max()}")
            return s
    except Exception as e:  # noqa: BLE001
        print(f"FRED 환율 실패, 야후 사용: {e!r}", file=sys.stderr)
    if yahoo_fx is None:
        sys.exit("원/달러 환율을 받지 못했어요. 다시 실행해 주세요.")
    return clean_fx(yahoo_fx)


def round_sig(x: float, sig: int = 6) -> float:
    if x == 0 or not math.isfinite(x):
        return 0.0
    return round(x, sig - int(math.floor(math.log10(abs(x)))) - 1)


def series_payload(s: pd.Series) -> dict:
    full = pd.period_range(s.index.min(), s.index.max(), freq="M")
    s = s.reindex(full).ffill()  # 거래 없는 달은 직전 값으로 채운다
    return {"s": str(s.index[0]), "p": [round_sig(float(v)) for v in s.values]}


JUMP_UP, JUMP_DOWN = 5.0, 0.2  # 한 달에 5배 이상 / 80% 넘게 하락 → 데이터 이상으로 본다
MIN_MONTHS = 13  # 잘라낸 뒤 이보다 짧으면 종목을 뺀다


def last_break(p: list[float]) -> int:
    """마지막 급변 지점 바로 다음 위치. 급변이 없으면 0."""
    cut = 0
    for i in range(1, len(p)):
        if p[i - 1] > 0 and (p[i] / p[i - 1] > JUMP_UP or p[i] / p[i - 1] < JUMP_DOWN):
            cut = i
    return cut


def repair(out: Path) -> None:
    """급변이 있는 시리즈를 고친다: 국내 종목은 네이버 수정주가로 다시 받아 보고,
    그래도 남으면 마지막 급변 이전 구간을 잘라 계산에 쓰이지 않게 한다."""
    uni_path = out / "universe.json"
    uni = json.loads(uni_path.read_text(encoding="utf-8"))
    items = {i[0]: i for i in uni["items"]}
    replaced = truncated = dropped = 0

    for f in sorted((out / "prices").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        if last_break(d["p"]) == 0:
            continue
        item = items.get(f.stem)
        if item and item[2] in ("KS", "KQ") and item[3] != "I":
            m = download_naver_monthly(f.stem)
            if m is not None:
                nd = series_payload(m)
                if last_break(nd["p"]) == 0:
                    f.write_text(json.dumps(nd, separators=(",", ":")), encoding="utf-8")
                    replaced += 1
                    continue
                if len(nd["p"]) - last_break(nd["p"]) > len(d["p"]) - last_break(d["p"]):
                    d = nd  # 네이버 쪽이 깨끗한 구간이 더 길면 그걸 쓴다
        cut = last_break(d["p"])
        rest = d["p"][cut:]
        if len(rest) < MIN_MONTHS:
            f.unlink()
            items.pop(f.stem, None)
            dropped += 1
            continue
        start = pd.Period(d["s"], freq="M") + cut
        f.write_text(json.dumps({"s": str(start), "p": rest}, separators=(",", ":")), encoding="utf-8")
        truncated += 1

    uni["items"] = [i for i in uni["items"] if i[0] in items]
    uni_path.write_text(json.dumps(uni, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"급변 보정: 네이버로 교체 {replaced} / 앞부분 잘라냄 {truncated} / 제외 {dropped}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "then-i-bought" / "public" / "data"))
    ap.add_argument("--limit", type=int, default=None, help="테스트용: 앞에서 N개 종목만")
    ap.add_argument("--repair-only", action="store_true", help="다운로드 없이 기존 데이터의 급변만 보정")
    ap.add_argument("--fx-only", action="store_true", help="환율(fx.json)만 다시 만든다")
    args = ap.parse_args()

    out = Path(args.out)
    (out / "prices").mkdir(parents=True, exist_ok=True)

    if args.repair_only:
        repair(out)
        return

    if args.fx_only:
        y = download_monthly(["KRW=X"]).get("KRW=X")
        fx = build_fx(y)
        (out / "fx.json").write_text(json.dumps(series_payload(fx), separators=(",", ":")), encoding="utf-8")
        return

    print("종목 목록 수집…")
    universe = build_universe(args.limit)
    print(f"  {len(universe)}개")

    print("월말 주가 다운로드…")
    yahoo_syms = [u["yahoo"] for u in universe] + ["KRW=X"]
    data = download_monthly(yahoo_syms)

    missing = [s for s in yahoo_syms if s not in data]
    if missing:
        print(f"재시도(작게 나눠서): {len(missing)}개")
        data.update(download_monthly(missing, chunk_size=10))

    by_yahoo = {u["yahoo"]: u for u in universe}
    still = [s for s in yahoo_syms if s not in data and s in by_yahoo and by_yahoo[s]["market"] in ("KS", "KQ") and by_yahoo[s]["kind"] != "I"]
    if still:
        print(f"네이버 폴백: {len(still)}개")
        for n, s in enumerate(still, 1):
            m = download_naver_monthly(by_yahoo[s]["id"])
            if m is not None:
                data[s] = m
            if n % 50 == 0:
                print(f"  {n}/{len(still)}")

    fx = build_fx(data.get("KRW=X"))
    (out / "fx.json").write_text(json.dumps(series_payload(fx), separators=(",", ":")), encoding="utf-8")

    kept = []
    for u in universe:
        s = data.get(u["yahoo"])
        if s is None:
            continue
        (out / "prices" / f"{u['id']}.json").write_text(
            json.dumps(series_payload(s), separators=(",", ":")), encoding="utf-8"
        )
        kept.append([u["id"], u["name"], u["market"], u["kind"], u["alias"]])

    # 이번 실행에서 빠진 종목의 예전 가격 파일은 지운다
    keep_ids = {k[0] for k in kept}
    for f in (out / "prices").glob("*.json"):
        if f.stem not in keep_ids:
            f.unlink()

    payload = {"asof": date.today().isoformat(), "items": kept}
    (out / "universe.json").write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"다운로드: 종목 {len(kept)}개 / 누락 {len(universe) - len(kept)}개 → {out}")

    repair(out)
    print("완료")


if __name__ == "__main__":
    main()
