# Finanzzwerg

> Self-hosted, privacy-first personal finance management.

---

## Why Finanzzwerg?

* No bank API required — works with simple CSV exports
* Fully self-hosted — your data stays yours
* Smart rule engine — categorize once, automate forever
* Simple setup — one command and you're done

---

## Who is this for?

Finanzzwerg is designed for people who:

* want a **simple self-hosted finance tracker**
* don’t want to deal with complex cloud tools like AWS or banking APIs
* prefer **control and simplicity over automation magic**
* just want their finances organized — without friction

> ⚠️ Finanzzwerg does not connect directly to your bank.
> You import transactions via CSV exports.

---

## Features

| Feature                                      | Status     |
| -------------------------------------------- | ---------- |
| CSV import (configurable per bank)           | ✅ MVP      |
| Transaction inbox                            | ✅ MVP      |
| Rule-based auto-categorization               | ✅ MVP      |
| Rule learning (suggest on manual categorize) | ✅ MVP      |
| Monthly dashboard with charts                | ✅ MVP      |
| Category management                          | ✅ MVP      |
| Import deduplication (SHA-256 hash)          | ✅ MVP      |
| Bulk categorization                          | ✅ MVP      |
| Filter by income / expenses                  | ✅ MVP      |
| EN / DE language support (auto-detect)       | ✅ MVP      |
| Budgeting (monthly limits per category)      | ✅ MVP      |
| Multi-user auth (each user owns their data)  | ✅ MVP      |
| ML-based categorization                      | 🔲 Planned |
| Bank API integration                         | 🔲 Planned |

---

## Screenshots

*(add screenshots here — dashboard, import, inbox)*

---

## Installation

### Requirements

* Linux server (Ubuntu, Debian, Fedora, RHEL, Arch, openSUSE)
* Internet access

### Tested on

| Distribution | Status |
| ------------ | ------ |
| Debian 12    | ✅ Tested |
| Ubuntu 24.04 | ✅ Tested |
| Fedora 43    | ✅ Tested |
| RHEL / Arch / openSUSE | supported, not yet tested |

### One-command setup

Download the script and run it — everything else (git, Docker, the repo itself) is handled automatically:

```bash
# with curl
curl -fsSL https://raw.githubusercontent.com/DevMindsLab/finanzzwerg/main/finanzzwerg.sh -o finanzzwerg.sh
bash finanzzwerg.sh

# with wget
wget -q https://raw.githubusercontent.com/DevMindsLab/finanzzwerg/main/finanzzwerg.sh
bash finanzzwerg.sh
```

The script will:

* install `git` (if missing)
* clone the repository to `~/finanzzwerg` (or a path you choose)
* install Docker (if missing)
* generate a secure `.env`
* build and start all services
* wait until everything is ready

Open:

```
http://your-server-ip
```

---

## Management

```bash
bash finanzzwerg.sh start
bash finanzzwerg.sh stop
bash finanzzwerg.sh update
bash finanzzwerg.sh uninstall
```

---

## Ports

| Service     | Port |
| ----------- | ---- |
| Frontend    | 80   |
| Backend API | 8000 |
| PostgreSQL  | 5432 |

API docs:
http://your-server-ip:8000/api/docs

---

## Agent API

Scripts and agents use the same REST API as the frontend. See
[docs/agent-api.md](docs/agent-api.md) for agent tokens, scopes and the
conventions the OpenAPI document does not show.

---

## Architecture

```
finanzzwerg/
├── finanzzwerg.sh
├── docker-compose.yml
│
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── config.py
│   │   ├── database.py
│   │   ├── models/
│   │   ├── schemas/
│   │   ├── services/
│   │   ├── api/v1/
│   │   └── core/
│   │       ├── csv_parser.py
│   │       └── seeder.py
│   └── alembic/
│
└── frontend/
    └── src/
        ├── api/
        ├── components/
        ├── pages/
        ├── i18n.ts
        ├── types/
        └── lib/
```

---

## Tech Stack

| Layer            | Technology              |
| ---------------- | ----------------------- |
| Backend          | Python 3.12, FastAPI    |
| Database         | PostgreSQL 16           |
| Frontend         | React, TypeScript, Vite |
| Styling          | Tailwind CSS            |
| Data fetching    | TanStack Query          |
| Charts           | Recharts                |
| i18n             | react-i18next           |
| Containerization | Docker                  |

---

## CSV Import

Supports any bank CSV via configurable profiles.

| Field                 | Description        | Default       |
| --------------------- | ------------------ | ------------- |
| `date_column`         | Date column        | `date`        |
| `date_format`         | Format string      | `%Y-%m-%d`    |
| `amount_column`       | Amount column      | `amount`      |
| `decimal_separator`   | `.` or `,`         | `.`           |
| `description_columns` | Combined fields    | `description` |
| `skip_rows`           | Skip before header | `0`           |

Built-in presets:

* Deutsche Bank
* ING
* Generic CSV

---

## Deduplication

Each transaction is hashed (SHA-256):

```
date + amount + description
```

Re-importing the same file is safe — duplicates are skipped.

---

## Rule Engine

Rules are applied automatically on import.

* Substring (default)
* Exact match
* Regex

Priority-based — first match wins.

---

## Rule Learning

When you categorize manually:

→ Finanzzwerg suggests creating a rule
→ You can accept, modify, or ignore

---

## Environment

`.env` is auto-generated during install.

| Variable                 | Description     |
| ------------------------ | --------------- |
| POSTGRES_USER            | DB user         |
| POSTGRES_PASSWORD        | DB password     |
| POSTGRES_DB              | DB name         |
| SECRET_KEY               | App secret      |
| CORS_ORIGINS             | Allowed origins |
| VITE_API_URL             | Backend URL     |
| ACCESS_TOKEN_EXPIRE_DAYS | JWT lifetime    |

---

## Philosophy

Finanzzwerg focuses on:

* simplicity over complexity
* control over automation
* self-hosting over cloud lock-in

No unnecessary features.
No over-engineering.
Just a tool that works.

---

## Development

### Backend tests

The tests run the real API against a disposable PostgreSQL database whose name
must end in `_test` (create it with UTF8, the default of the official image):

```sql
CREATE DATABASE finanzzwerg_test ENCODING 'UTF8' LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8' TEMPLATE template0;
```

```bash
cd backend
source .venv/bin/activate        # or: pip install into the environment of your choice
pip install -r requirements-dev.txt
python -m pytest
```

Run pytest from `backend/`, so `pytest.ini` and `backend/.env` are found. The
database URL is `TEST_DATABASE_URL` if set, otherwise `DATABASE_URL` from
`backend/.env` with `_test` appended. The harness refuses any other name: it
drops and re-creates the `public` schema of that database, applies the real
Alembic migrations and truncates all tables after every test.

### Frontend

```bash
cd frontend
npm ci
npm run dev
```

---

## License

MIT