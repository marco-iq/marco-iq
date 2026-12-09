# Marco IQ v2 — rebuilt starter

## What is included
- `public/index.html`: responsive static dashboard suitable for Netlify Drop.
- `engine/`: FastAPI + SQLite starter API for persisted score/evidence records.
- `DEPLOYMENT.md`: deployment and data-feed guidance.

## Important data limitation
The dashboard initializes all scores at neutral. It does not contain live prices, a live economic calendar, or current macro ratings. The evidence form is a manual research log. Do not treat it as an automated feed.

## Static dashboard
Upload the contents of `public/` to Netlify Drop, or connect the project repository to Netlify. Browser localStorage keeps edits on the same browser/device only; it is not a shared database.

## API engine
The backend is a separate service. It provides persistence, but does not fetch official economic releases automatically yet. Configure a production database, authentication, HTTPS, backups, provider-specific adapters, and a scheduler before public deployment.
