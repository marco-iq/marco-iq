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
