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
