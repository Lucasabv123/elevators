# elevators

Streamlit-based invoice generator for elevator components.

## Layout

- `core.py`: the rules, database and Word export. No Streamlit in it.
- `invoice_app.py`: the Streamlit screens, built on `core.py`.
- `etl.py`: loads `Elevators.xlsx` into the database.
- `webapp/`: the new website (FastAPI + plain HTML pages) that will replace the
  Streamlit screens. It has the same three sections (Generar factura, Archivo,
  Admin). It is not served yet; the Docker image still starts Streamlit.

## New website

```bash
SITE_PASSWORD=algo uvicorn webapp.main:app --reload    # http://localhost:8000
```

- `SITE_PASSWORD`: asked before any page is shown. Falls back to `APP_PASSWORD`.
  With neither set the site stays closed.
- `ALLOW_NO_LOGIN=1`: no password at all, whatever else is set. Anyone with the
  link can then see and delete invoices. `APP_PASSWORD` still protects Admin.
- `APP_PASSWORD`: if set and different from `SITE_PASSWORD`, the Admin page asks for it.
- `SECRET_KEY` (optional): signs the login cookie. Derived from the password if unset.
- To run it on Render next to the Streamlit site, create a second web service
  from this repo and set its Docker command to
  `uvicorn webapp.main:app --host 0.0.0.0 --port $PORT`, with the same
  `DATABASE_URL` as the first service.

## Running locally

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Load the parts database from the Excel sheet:
   ```bash
   python etl.py
   ```
3. Start the app:
   ```bash
   streamlit run invoice_app.py
   ```

Set `DATABASE_URL` to point at a PostgreSQL instance to share a single
database across multiple users. If unset, the application falls back to a
local SQLite file.

## Docker

Build and run the container:

```bash
docker build -t elevators-app .
docker run -p 8501:8501 -e DATABASE_URL=postgresql://user:pass@db:5432/elevators elevators-app
```

The service will be available at http://localhost:8501.

## CI/CD

GitHub Actions workflow (`.github/workflows/ci.yml`) checks the code with
`py_compile`, builds the Docker image on each push to `main` and triggers the
Render deploy hook.

## Tests

```bash
pip install pytest httpx
pytest -q
```

The tests run the app headlessly against a temporary SQLite database.
`tests/test_core.py` also pins 1,008 quotes (totals, motor, capacity) computed
from a frozen copy of the parts table, so a code change cannot move a price by
accident. After a deliberate change to the rules, rebuild them with
`python tests/quote_cases.py`.

## Hosting notes

- Set `DATABASE_URL` (PostgreSQL) on the host. Without it the app uses the
  SQLite file inside the container, and saved invoices/images are lost every
  time the service restarts or redeploys.
- On a brand-new database the parts table is loaded from `Elevators.xlsx`
  automatically on first start.
- Uploaded photos are resized to at most 1600 px before they are stored.
- Render's free plan puts the service to sleep after ~15 minutes without
  visits; the first visit afterwards takes up to a minute while it wakes up.
  That delay comes from the plan, not from the app.