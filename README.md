# BOAT AI RIDE SIDE

Japanese boat-racing analysis starter app using the RIDE SIDE ticket structure.

## Status

Initial prototype. Live race data and odds are not connected; enter verified race data manually. The scoring heuristic is provisional and not calibrated for betting decisions.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000

## RIDE SIDE

For a selected first-place candidate, the axis is the two boats immediately to its right, wrapping from 6 to 1. The generator creates the 14-ticket structure.

## API

- `GET /api/health`
- `POST /api/analyze`
- `GET /api/rideside/{head}`
- `GET /api/live/{venue}/{race_no}` returns 501 until a verified data provider is configured.

All performance fields and odds are manually entered. Combined odds are calculated only from supplied odds.


## Current race data (experimental)

`GET /api/live/{venue_code}/{race_no}` can fetch the current day's entry sheet and preview fields from the unofficial Boatrace Open API. Use venue codes 1–24 (not Japanese venue names). The feed is not real-time; it may lag by around 10–20 minutes, can be incomplete, and is not guaranteed accurate. The feed also exposes 3連単 odds when available; the app imports them into its odds field. Missing or unpublished odds remain blank. Verify all data against the official BOAT RACE site before relying on it.

Data source: Boatrace Open API (unofficial, not affiliated with BOAT RACE): https://boatraceopenapi.github.io/ . The endpoint is updated periodically and may contain missing or incorrect data. Historical files combine entry-sheet, preview, and result data; do not use result fields as prediction inputs (data leakage).


## Using the live-data button

Enter the venue code (1–24) and race number (1–12), then tap 「当日データ・3連単オッズを取得」. The app fills the six boats, preview exhibition time / start timing, and available trifecta odds. Check the source data and refresh official odds before placing any ticket. The feed's current-day JSON is periodically updated and may be delayed or incomplete.

Venue codes follow the provider's published code table. The app intentionally does not substitute venue-local win rate for lane-specific course win rate; the latter remains neutral until a reliable matching field is available.
