# Freight Tracker

A self-hosted web app that runs the daily work of a small trucking company: it reads rate confirmations (PDFs) with an
AI model, tracks every load from pickup to delivery, collects the paperwork, sends invoices to the factoring company and
works out each driver's weekly pay.

This is a cleaned copy of a private project. **Names, loads, amounts and screenshots are made up**, and the original
commit history is left out because it contained real business data.

![Today](docs/screenshots/today.png)

## What it does

- **Reads rate confirmations.** Watches Google Drive folders, pulls the stops, times and rate out of each PDF, then checks
  the answer against the PDF's own text. Anything that doesn't add up goes to a review page instead of being trusted.
- **Dispatch.** Today board, week by driver, preloaded trailers, truck and trailer assignments, live truck map.
- **Driver app.** A phone web app with Face ID sign-in, push notifications and a document scanner that finds the page
  edges on the phone itself. Drivers never see rates or other drivers' loads.
- **Paperwork.** Delivery documents arrive from the driver app, Telegram, email or Drive and are matched to their load.
- **Factoring.** Sends the invoice and documents to the factoring company's API and checks whether a broker is approved.
- **Driver pay.** Weekly settlements with fuel card import, deductions and escrow, as PDF and Excel.
- **Security.** Two-factor sign-in, roles and permissions per page, sign-in log, lockout, encrypted API keys and nightly
  encrypted backups.

| Settlements | Factoring |
|---|---|
| ![Settlements](docs/screenshots/settlements.png) | ![Factoring](docs/screenshots/factoring.png) |
| **Reports** | **Loads** |
| ![Reports](docs/screenshots/reports.png) | ![Loads](docs/screenshots/loads.png) |

![Load page](docs/screenshots/load.png)

<p>
  <img src="docs/screenshots/driver-app.png" width="260" alt="Driver app: today">
  <img src="docs/screenshots/driver-loads.png" width="260" alt="Driver app: loads">
</p>

## How it is built

Python 3.12 · FastAPI · PostgreSQL 16 · Jinja2 + vanilla JavaScript · Docker Compose · Caddy

```
Google Drive ─┐                               ┌─ office (browser)
Truck GPS  ───┼─► collector ─┐                │
              │              ├─► PostgreSQL ◄─ web ◄─ Caddy (HTTPS)
Telegram  ────┼─► messenger ─┘                │
Email  ───────┘                               └─ drivers (phone app)
```

| Part | Job |
|---|---|
| `collector` | Reads new PDFs, polls truck locations, sends notifications, makes the nightly backup |
| `messenger` | Telegram bot and email inbox |
| `web` | All pages for the office and the drivers |
| `db` | PostgreSQL. It also tells open pages when something changed, so they update themselves |

Some parts worth reading:

- [`app/apptimes.py`](app/apptimes.py) – checks the AI model's dates and times against what the PDF really says
- [`app/money.py`](app/money.py) – pay weeks, settlements and escrow
- [`app/auth.py`](app/auth.py) – sign-in, roles, two-factor. A new page that nobody gave a permission to is locked by default
- [`app/otrsend.py`](app/otrsend.py) – sending to the factoring API safely: retries never create a second invoice
- [`app/static/scan.js`](app/static/scan.js) – the document scanner that runs on the phone

## Try it with made-up data

You need Docker and Python 3.12.

```bash
docker run -d --name ft-testdb -e POSTGRES_USER=freight -e POSTGRES_PASSWORD=freight -p 5433:5432 postgres:16-alpine
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
```

Once Postgres is up (a few seconds), make the demo database and start the app:

```bash
docker exec ft-testdb createdb -U freight freight_demo
export DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/freight_demo
export SECRET_KEY=demo ADMIN_PASSWORD=choose-one BOL_DIR=/tmp/ft-demo/bols
python -m scripts.demo_seed
uvicorn app.web:app --port 8000
```

Open <http://localhost:8000> and sign in as `admin` with the password you chose. The first sign-in asks for an email and
sets up an authenticator app. No outside accounts are needed for the demo.

## Tests

```bash
scripts/run_tests.sh
```

66 suites, each in its own fresh database, with every outside service replaced by a stand-in. The backup tests also need the
PostgreSQL 16 client tools (`pg_dump`, `pg_restore`).

## Running it for real

Copy `.env.example` to `.env`, fill it in, put the Google service account file in `secrets/`, then:

```bash
docker compose up -d --build
```
