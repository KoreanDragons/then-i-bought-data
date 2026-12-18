# then-i-bought-data

앱인토스 미니앱 '그때 샀다면'이 읽는 주가 데이터다. 국내 주식·ETF와 미국 주요 종목·ETF의 월말 종가(배당 제외, 액면분할 반영), 원/달러 환율, 미국 기준금리를 JSON 파일로 둔다.

- 올리는 곳: `gh-pages` 브랜치의 `data/` (`https://koreandragons.github.io/then-i-bought-data/data/universe.json`)
- 매일: GitHub Actions(`.github/workflows/update.yml`)가 `data-pipeline/update_data.py` 로 최근 3달만 다시 받아 고친다. 이번 달 값은 가장 최근 거래일 종가다.
- 저금통용 일별 종가(`daily/`): 코스피는 네이버(FinanceDataReader) 값을 먼저 쓰고 빈 날만 야후로 채운다(야후에 빠지는 날이 있다). 장이 아직 안 끝난 날(서울 16:00, 뉴욕 16:30 전)은 넣지 않는다.
- 전체 다시 만들기(새로 상장한 종목 넣기): `python data-pipeline/build_data.py --out <폴더>` 를 돌린 뒤 그 폴더를 `gh-pages` 의 `data/` 로 올린다.
- 파일 형식
  - `universe.json`: `{"asof": "YYYY-MM-DD", "items": [[코드, 이름, 시장(KS/KQ/US), 종류(S/E/I), 별칭], ...]}`
  - `prices/<코드>.json`, `fx.json`, `rates.json`: `{"s": "첫 달 YYYY-MM", "p": [그 달부터 한 달씩의 값]}`

## 처음 한 번

1. 이 폴더를 GitHub 저장소 `then-i-bought-data` 의 루트로 올린다.
2. 앱의 `public/data` 를 `gh-pages` 브랜치의 `data/` 로 올린다(`.nojekyll` 도 함께).
3. 저장소 Settings > Pages 에서 `gh-pages` 브랜치를 고른다.
4. Actions 에서 `update` 를 한 번 손으로 돌려 본다.

과거 가격으로 계산한 참고용 데이터이며 투자 권유가 아니다. 시세는 Yahoo Finance 와 네이버 증권(FinanceDataReader)에서 받는다.
