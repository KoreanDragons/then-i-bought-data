"""'그때 샀다면' 미니앱용 미국 기준금리 월별 데이터를 만든다.

출력 (기본: ../then-i-bought/public/data/rates.json):
  {"s": "YYYY-MM", "p": [...]}   미국 실효 연방기금금리 월평균(%), 미 연준 FRED FEDFUNDS

FRED는 한두 달 늦게 갱신된다. 주가 데이터의 마지막 달까지는 앱에서 마지막 값으로 이어 쓴다.

사용법:  python -I build_rates.py [--out FILE]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import FinanceDataReader as fdr
import pandas as pd

START = "2000-01-01"
RATE_MIN, RATE_MAX = 0.0, 25.0  # 정상 범위 밖이면 데이터 오류로 본다


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parent.parent / "then-i-bought" / "public" / "data" / "rates.json"),
    )
    args = ap.parse_args()

    df = fdr.DataReader("FRED:FEDFUNDS", START)
    s = df.iloc[:, 0].dropna()
    s = s[(s >= RATE_MIN) & (s <= RATE_MAX)]
    s.index = pd.to_datetime(s.index).to_period("M")
    s = s[~s.index.duplicated(keep="last")].sort_index()
    if len(s) < 100:
        sys.exit("미국 기준금리를 받지 못했어요. 다시 실행해 주세요.")

    full = pd.period_range(s.index.min(), s.index.max(), freq="M")
    s = s.reindex(full).ffill()
    payload = {"s": str(s.index[0]), "p": [round(float(v), 2) for v in s.values]}
    Path(args.out).write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    print(f"미국 기준금리: {s.index.min()} ~ {s.index.max()} ({len(s)}개월), 마지막 {payload['p'][-1]}%")


if __name__ == "__main__":
    main()
