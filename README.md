# Marco IQ — Institutional Macro Intelligence

Marco IQ is an institutional-style macro FX dashboard covering the eight major currencies and all 28 major FX pairs.

## Live services

- Dashboard: https://marco-iq.github.io/marco-iq/
- FastAPI backend: https://marco-iq.onrender.com
- Health: https://marco-iq.onrender.com/health
- Data status: https://marco-iq.onrender.com/data/status
- National provider catalog: https://marco-iq.onrender.com/data/national/catalog
- Automation runs: https://github.com/marco-iq/marco-iq/actions

The frontend is a static GitHub Pages site. The backend runs on Render and stores observations, scores, evidence and score history in PostgreSQL.

## Automated official data coverage

The macro-data workflow checks official providers daily. It imports new releases when they become available; it does not stream live market prices.

| Currency | Official source | Automatically imported inputs |
|---|---|---|
| USD | FRED | CPI/core CPI, labour, GDP, retail sales, industrial production, policy rate, yields and risk indicators |
| EUR | Eurostat | Euro-area HICP, unemployment and quarterly GDP |
| GBP | UK Office for National Statistics | CPI and unemployment |
| CAD | Statistics Canada | CPI and unemployment |
| CHF | Swiss Federal Statistical Office | Monthly CPI and quarterly seasonally adjusted ILO unemployment |
| AUD | Australian Bureau of Statistics | All Groups CPI and seasonally adjusted unemployment |
| JPY | Statistics Bureau of Japan / Statistics Dashboard | Monthly all-items CPI and seasonally adjusted unemployment |
| NZD | Stats NZ | Quarterly all-groups CPI and seasonally adjusted unemployment |

World Bank annual GDP is refreshed weekly and provides a delayed structural baseline for non-USD currencies where higher-frequency national GDP is not connected. Some national analyzers therefore combine monthly or quarterly CPI/labour data with annual GDP.

Official central-bank RSS/Atom feeds are checked every 30 minutes. Automatic central-bank score changes are deliberately restricted to clear, recent, high-confidence official rate hikes/cuts with verified full-text extraction. Speeches, guidance, voting details and ambiguous announcements remain in the evidence/review workflow rather than being blindly scored.

## Scoring framework

The weighted currency score uses five pillars:

- Economic fundamentals: 30%
- Central-bank policy: 25%
- Interest rates and yields: 20%
- Inflation and employment momentum: 15%
- Geopolitics and risk sentiment: 10%

Scores use a -5 to +5 pillar scale. The national statistical analyzers currently update fundamentals and inflation pillars. Central-bank automation applies only the narrowly gated policy-rate actions described above. USD has broader FRED-based scoring, including yields and risk indicators.

The 28-pair tab calculates the relative macro score as base-currency score minus quote-currency score. The simpler cross matrix focuses on the 21 non-USD crosses. Neither is an entry signal, probability forecast or expected-pips estimate.

## Automation workflows

- `.github/workflows/macro-data-automation.yml`: daily official data refresh, weekly World Bank baseline, currency analysis and score-history snapshots.
- `.github/workflows/central-bank-automation.yml`: official central-bank feed ingestion, extraction, classification and guarded rate-action scoring every 30 minutes.
- `.github/workflows/backend-validation.yml`: Python syntax/compile validation.
- `.github/workflows/deploy-pages.yml`: deploys the static dashboard when website files change.

Macro scoring jobs are serialized to avoid concurrent writes to the shared Render database. The workflow waits for the expected provider catalog and a healthy live backend before refreshing data. It fails a provider job if its required series or score analysis is missing.

## Important limitations

- Coverage is still partial. Some national GDP inputs are annual World Bank observations, and CHF/NZD labour-market inputs are quarterly.
- EUR data is the floating-composition euro-area aggregate, not a separate national model for every euro-area member.
- Non-USD yield curves, market-implied policy expectations and all central-bank forward-guidance effects are not yet fully modeled.
- COT positioning, live price structure, volatility confirmation and execution rules are not fully connected. No GREEN trade signal is authorized until those layers are validated.
- Official release calendars and market prices are not streamed tick by tick. Scheduled checks retrieve new published observations.
- Macro scores are provisional analytical inputs. Verify source data, revisions, market pricing and risk before making trading decisions.

## Backend API

Public read endpoints:
- `GET /health`
- `GET /scores`
- `GET /pairs`
- `GET /evidence`
- `GET /data/status`
- `GET /data/catalog`
- `GET /data/national/catalog`
- `GET /data/observations`
- `GET /scores/history?days=30`

Protected admin endpoints use the `X-Admin-Key` header:
- `POST /data/ingest/fred`, `POST /data/analyze/fred`
- `POST /data/ingest/eurostat`, `POST /data/analyze/eurostat`
- `POST /data/ingest/ons`, `POST /data/analyze/ons`
- `POST /data/ingest/statcan`, `POST /data/analyze/statcan`
- `POST /data/ingest/fso-ch`, `POST /data/analyze/fso-ch`
- `POST /data/ingest/abs`, `POST /data/analyze/abs`
- `POST /data/ingest/estat-jp`, `POST /data/analyze/estat-jp`
- `POST /data/ingest/statsnz`, `POST /data/analyze/statsnz`
- `POST /data/ingest/worldbank`, `POST /data/analyze/worldbank`
- `POST /scores/snapshot`

## Deployment and secrets

- Frontend: GitHub Pages, deployed from `index.html` and `institutional-review.json`.
- Backend: Render FastAPI service.
- Database: PostgreSQL.
- Render environment: `DATABASE_URL`, `MARCO_ADMIN_KEY`, and `FRED_API_KEY`.
- GitHub Actions repository secret: `MARCO_ADMIN_KEY`.

Keep all secrets in the hosting provider or GitHub Actions secrets. Never commit them to the repository, embed them in the static website or share them publicly. Render's free service may spin down after inactivity, so its first request after a quiet period can take longer.
