# Pakistan JobScope

Research tooling for collecting and analyzing public job advertisements from
Rozee.pk, with category-aware deduplication, Supabase storage, a Flask API, and
a React dashboard.

> **Code only, no data.** This repository contains source code for a research
> tool. It does not contain any scraped job ads, database exports, credentials,
> or dashboard accounts, and none should ever be committed.
>
> If you run it, you are responsible for respecting rozee.pk's terms of service
> and robots rules and applicable law, and for not redistributing collected
> data. Collected data may include personal and employer information; handle it
> under your institution's research-ethics requirements.

## Setup on a new machine

You need Python 3.11, 3.12 or 3.13, Google Chrome, and git.

1. Clone the repository and open a terminal in the project folder.
2. Run the setup script. It creates `venv`, installs the pinned packages, creates
   `.env` from `.env.example`, and checks everything:
   - Windows: double-click `setup.bat` (or run `setup.bat` in a terminal).
   - Mac/Linux: `./setup.sh`
3. Put `DATABASE_URL` in `.env` (Supabase -> Connect). On a laptop or home
   network, use the **Session pooler** connection string: the direct
   `db.<ref>.supabase.co` host is IPv6-only and fails on IPv4-only networks.
4. Re-check at any time; every problem comes with the fix:

```powershell
venv\Scripts\python scripts\check_setup.py --browser   # Windows
venv/bin/python scripts/check_setup.py --browser        # Mac/Linux
```

5. Start scraping:

```powershell
venv\Scripts\python -m scraper.orchestrator
```

For a brand-new database, run `migrations/001_jobs_schema.sql` in the Supabase
SQL editor first. Category progress (`data/industry_progress.json`) is per
machine; if every category is already marked completed, `python reset_progress.py`
starts a new pass. Two machines can write to the same database safely (jobs are
deduplicated by URL), but each will walk the full category list.

The public Rozee listing card is the baseline record. Detail enrichment is
optional (`source.detail_api.enabled` in `config.yaml`) and automatically
falls back to listing-only mode after repeated failures. Writes are batched, and a URL enters the durable seen set
only after its database transaction succeeds.

## Dashboard

```powershell
python dashboard/app.py
npm install --prefix frontend
npm run dev --prefix frontend
```

Create the first dashboard administrator (the password is prompted securely):

```powershell
python scripts/create_dashboard_user.py --username admin --name "Your Name" --role admin
```

Create researcher accounts with `--role viewer`. Viewers can search,
filter, inspect, and export data but cannot start scrapes or change schedules.
Account hashes are stored in the ignored `data/dashboard_users.json` file. Set a
long random `DASHBOARD_SESSION_SECRET`; enable `DASHBOARD_COOKIE_SECURE=true`
when the dashboard is served over HTTPS. Cloud deployments can supply the same
account object through `DASHBOARD_USERS_JSON` instead of a local file.

Mutation endpoints are limited to localhost unless `DASHBOARD_CONTROL_TOKEN` is
configured. See `.env.example` for the environment variables.

## Validation

```powershell
python -m unittest discover -s tests -v
npm run build --prefix frontend
```

