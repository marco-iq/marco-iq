# Marco IQ — Institutional Macro Intelligence

Marco IQ is an FX macro scorecard for USD, EUR, GBP, CHF, JPY, CAD, AUD and NZD.

## Current repository layout
- `index.html`: static dashboard for Netlify.
- `main.py`: FastAPI backend. Uses Supabase PostgreSQL when `DATABASE_URL` is configured; otherwise uses a local SQLite file for development.
- `requirements.txt`: Python dependencies.
- `render.yaml`: Render deployment blueprint.

## Deploy the backend

1. Create a Supabase project.
2. In Supabase, open **Connect** and copy the **Session pooler** PostgreSQL connection string. Use the session pooler for Render's IPv4 network. Replace the password placeholder with the database password you created. Keep this value private.
3. In Render, choose **New → Blueprint**, connect the `marco-iq/marco-iq` GitHub repository, and deploy the Blueprint. Render reads `render.yaml`.
4. When prompted, paste the Supabase connection string into `DATABASE_URL`. Render generates `MARCO_ADMIN_KEY` automatically. Do not put either secret in GitHub or the public website.
5. After deployment, open the Render service URL plus `/health`. It should report `status: ok` and `database: postgresql`.

Render's free web service can spin down after inactivity, so the first request after a quiet period may take a little longer.

## Connect the Netlify dashboard

1. Open the deployed Netlify Marco IQ website.
2. In the header, enter the Render service base URL (for example, `https://your-service.onrender.com`) in **Backend API URL**.
3. Enter the generated `MARCO_ADMIN_KEY` in **Backend admin key**.
4. Press **Connect backend**. Scores and evidence should load from the shared database.

The admin key is kept in the current browser tab's session storage and is sent only to the backend for protected score/evidence writes. Do not share it.

## API endpoints
- `GET /health` — service and database health.
- `GET /scores` — eight currency scores.
- `PUT /scores/{currency}` — save a currency score (requires `X-Admin-Key`).
- `GET /evidence` — evidence register.
- `POST /evidence` — add evidence (requires `X-Admin-Key`).
- `GET /pairs` — 28 relative currency pairs.

## Data integrity
The system currently stores manually researched scores and evidence. It does **not** fetch live prices, an economic calendar, official economic releases, or central-bank data automatically. Do not treat it as an automated live macro feed or as a trade signal. Automatic data ingestion and scheduled/event-driven updates are a later development phase.


## Phase 2: FRED macro observations

The backend now includes a first read-only macro data ingestion provider for USD indicators using the Federal Reserve Bank of St. Louis FRED API. Supported series include headline/core CPI, unemployment, nonfarm payrolls, average hourly earnings, real GDP, retail sales, industrial production and the federal funds rate.

1. Create a FRED API key from the official FRED website.
2. In the Render service environment, add `FRED_API_KEY` as a secret. Do not put the key in GitHub or the browser dashboard.
3. After deployment, check `/data/catalog` to confirm the provider is configured.
4. Use the protected `POST /data/ingest/fred` endpoint with the `X-Admin-Key` header. Optional query parameters are repeated `series_ids` values and `start_date=YYYY-MM-DD`. With no series IDs, all supported series are fetched.
5. Read stored observations from `GET /data/observations`, optionally filtered by `currency` and `indicator`.

FRED ingestion stores source, units, frequency, observation date and fetch timestamp. It does not yet automatically alter currency scores; analyst interpretation and score-change audit remain separate until the next development phase. FRED API access is subject to its terms and rate limits.

## Phase 3: Provisional USD fundamentals scoring

The protected `POST /data/analyze/fred` endpoint calculates a provisional USD fundamentals pillar score from stored FRED observations for payrolls, unemployment, real GDP, retail sales and industrial production. It compares growth rates and labour-market direction using transparent threshold rules, updates the USD fundamentals pillar, preserves the other pillars, and records the previous total score and explanation.

Call it from `/docs` using the `X-Admin-Key` header. It has no request body. Run `POST /data/ingest/fred` first. This is an initial rules-based component, not a full macro model: CPI, Fed policy, yields, market expectations, risk and all non-USD currencies are not yet scored automatically. Review the returned signals and explanation before relying on the score.


## Phase 4: official national-release connector (first rollout)

The first national-statistics connector is Eurostat for the euro-area aggregate. `GET /data/national/catalog` lists the connector and planned official providers. The protected `POST /data/ingest/eurostat` endpoint retrieves monthly HICP inflation, monthly unemployment and quarterly real GDP growth observations from Eurostat and stores them in `macro_observations` with the provider, source URL, reporting period and fetch timestamp. The daily GitHub Actions macro workflow calls this endpoint automatically. The connector uses Eurostat's floating-composition euro-area aggregate so the composition follows the euro area as it changes.

These observations are evidence only: this first connector does not alter the EUR score. Eurostat publishes free machine-readable data and updates its datasets twice daily when new data or structural changes are available. The next rollout is to add equivalent official releases for GBP, CHF, JPY, CAD, AUD and NZD. Until those adapters are deployed, their World Bank observations remain annual structural baselines, not timely national-release coverage.
