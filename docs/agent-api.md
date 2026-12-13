# Agent API guide

For engineers wiring a script or an LLM agent to Finanzzwerg, and for the agent itself. The OpenAPI document is the reference for every field and parameter; this guide adds what it cannot express. Every statement here is backed by the code under `backend/app` (the file is named where it matters). Agent permissions roll out in milestones: **M2 (current) grants `read` and the five `write:*` scopes**, held to limits and audited; proposals (`propose`) follow with M3.

## 1. Overview

Finanzzwerg is a self-hosted personal finance tracker: CSV imports become transactions, rules categorise them, budgets and dashboards aggregate them. The frontend and any agent use the same REST API.

| What | Where |
|---|---|
| Base path | `/api/v1` |
| OpenAPI 3.1 document | `/api/openapi.json`; every operation carries a summary and an operation id in the form `<resource>_<action>` (`transactions_list`, `tokens_create`), which client generators turn into method names |
| Swagger UI, ReDoc | `/api/docs`, `/api/redoc` |
| Health | `GET /health` → `{"status": "ok", "version": "<app version>"}` |

The document, both UIs, `/health`, register and login need no credential; everything else does. Request and response bodies are JSON in UTF-8; the only non-JSON response is the CSV export. Amounts, dates and ids follow section 4.

Two actors use the API: the **user** (browser, session JWT, may do everything) and an **agent** (API token, held to the token's scopes by a guard on every router but auth). **Milestone M2, the current one, lets an agent token write within its scopes**: `read` and the five `write:*` scopes can be granted (`POST /api/v1/tokens/`), every write is held to the token's limits and leaves an audit row the user can undo (sections 7 to 10). `propose` opens with M3: a token that asks for it is refused with 422 `The propose scope is not available before milestone M3.`

## 2. Authentication

Every request carries the credential in the `Authorization` header as a bearer token. The prefix tells the two credentials apart (`backend/app/api/deps.py`): `fzw_…` is an agent token, anything else is treated as a session JWT.

| | Session JWT | Agent token |
|---|---|---|
| For | browsers, scripts acting as the user | agents |
| Created by | `POST /api/v1/auth/login` with `{"email", "password"}` → `access_token` (`POST /api/v1/auth/register` returns one too) | `POST /api/v1/tokens/`, with a session JWT |
| Lifetime | `ACCESS_TOKEN_EXPIRE_DAYS`, default 30 days | `expires_in_days` 1..3650, or never when omitted |
| Revocation | none per session: stateless HS256. They stop working with a new `SECRET_KEY`, or when the account is deleted or deactivated (401 `User not found or inactive.`) | `DELETE /api/v1/tokens/{token_id}`, at once; repeating it answers 204 |
| Rights | everything | the token's scopes (section 3) |

- Agent tokens — `POST /api/v1/tokens/` body: `name` (1..100 characters after trimming), `scopes` (1..20 entries), optional `expires_in_days` (a JSON integer, 1..3650; `"90"` and `90.0` are refused), `password` (the user's password, asked again). The 201 response is the token listing plus **`token`, the secret**: `fzw_` followed by 40 characters `[A-Za-z0-9_-]`. It is shown exactly this once; only its SHA-256 hash is stored. `GET /api/v1/tokens/` lists `id`, `name`, `prefix` (the first 8 characters), `scopes`, `created_at`, `last_used_at`, `expires_at`, `revoked_at` — never the secret.
- `last_used_at` is refreshed at most once a minute: a hint, not an audit trail.
- A wrong password answers 400 `Wrong password.` (checked before the scopes). Revoking answers 204; of two requests that race only the one that revoked the token writes the audit entry.
- **Passwords** (register, and the change through `PATCH /api/v1/auth/me`): at least 8 characters, at most 72 bytes in UTF-8, no NUL byte; otherwise 422. Signing in is not restricted by this, so an existing account stays reachable.

| Status | Meaning | `detail` you will see |
|---|---|---|
| 401 | credential missing, invalid, expired or revoked | `Not authenticated.` · `Invalid or expired token.` (session JWT) · `Invalid or revoked token.` (agent token unknown, expired, revoked, or with a tampered scopes column) · `User not found or inactive.` |
| 403 | authenticated, but not allowed | `Not allowed with an agent token.` · `Token lacks scope '<scope>'.` |

Authentication is resolved first, so a revoked token on a forbidden path is a 401, not a 403. Agent tokens can never reach `/api/v1/auth/*` (including `GET`, `PATCH` and `DELETE /api/v1/auth/me`; the last deletes the account), `/api/v1/tokens/*` or `/api/v1/audit/*`, whatever their scopes (`NEVER_FOR_AGENTS` in `backend/app/api/scopes.py`). Register and login are public anyway.

## 3. Scopes and the current milestone

| Scope | Allows, once a token holds it |
|---|---|
| `read` | every GET/HEAD/OPTIONS request: transactions, inbox, export, categories, rules, imports, presets, budgets, dashboard, analytics. Mandatory part of every token. |
| `propose` | create proposals (M3) |
| `write:transactions` | categorise, create, edit transactions |
| `write:rules` | create, edit, delete rules |
| `write:categories` | manage categories |
| `write:budgets` | manage budgets |
| `write:imports` | start CSV imports, manage import presets |

How the guard decides (`scope_guard` in `backend/app/api/scopes.py`): a user session passes. For an agent token the never-list comes first (403 `Not allowed with an agent token.`), then **GET/HEAD/OPTIONS need `read`** and **every other method needs the scope of the path prefix**:

| Path prefix under `/api/v1` | Scope for POST, PUT, PATCH, DELETE |
|---|---|
| `transactions` | `write:transactions` |
| `rules` | `write:rules` |
| `categories` | `write:categories` |
| `budgets` | `write:budgets` |
| `imports`, `presets` | `write:imports` |
| `proposals` (not built yet) | `propose` |

**Milestone M2 (current): `read` and every `write:*` scope can be granted.** `propose` stays a reserved name until M3: `POST /api/v1/tokens/` and `PATCH /api/v1/tokens/{token_id}` answer 422 `The propose scope is not available before milestone M3.` for a set that names it. An unknown scope answers `Unknown scopes: <name>.`; a non-empty set without `read` answers `Every token needs the 'read' scope.`; an empty list is a request validation error (the list-shaped 422). A token without the scope of a path's prefix answers 403 `Token lacks scope '…'`.

## 4. Conventions

**Trailing slash.** Collection paths end with `/`; item and action paths do not. A call with the wrong form is answered with `307 Temporary Redirect` and a `Location` header pointing at the right path — issued before authentication, so follow it or fix the URL.

| Collections (with `/`) | Items and actions (without) |
|---|---|
| `/api/v1/transactions/`, `/api/v1/categories/`, `/api/v1/rules/`, `/api/v1/imports/`, `/api/v1/presets/`, `/api/v1/budgets/`, `/api/v1/dashboard/`, `/api/v1/audit/`, `/api/v1/tokens/` | `/api/v1/auth/login`, `/api/v1/auth/register`, `/api/v1/auth/me`, `/api/v1/transactions/{txn_id}`, `/api/v1/transactions/{txn_id}/categorize`, `/api/v1/transactions/bulk-categorize`, `/api/v1/transactions/inbox`, `/api/v1/transactions/inbox/count`, `/api/v1/transactions/export`, `/api/v1/categories/{category_id}`, `/api/v1/rules/{rule_id}`, `/api/v1/rules/apply`, `/api/v1/imports/upload`, `/api/v1/imports/{job_id}`, `/api/v1/presets/{preset_id}`, `/api/v1/presets/{preset_id}/set-default`, `/api/v1/presets/default`, `/api/v1/budgets/{budget_id}`, `/api/v1/analytics/spending`, `/api/v1/analytics/recurring`, `/api/v1/tokens/{token_id}` |

- **Amounts** are decimal strings with two places, `"-12.50"`. Expenses are negative, income positive. Parse them as decimals, never as floats.
- **Dates** are `YYYY-MM-DD`, also in `date_from` and `date_to`. **Timestamps** are ISO 8601 with a timezone (`2026-12-13T05:05:00.123456Z` for UTC).
- **`id`** fields are integers.
- **Transaction listings** (`/api/v1/transactions/` and `/api/v1/transactions/inbox`) return `{"items", "total", "page", "page_size", "pages"}`; `page_size` is at most 200, `pages` is 1 when there is nothing.
- Every other listing is a **bare JSON array without paging**: categories, rules, imports, presets, budgets, tokens and audit entries (the audit log pages with `before_id`, section 10). Their order: rules by `priority` descending, then `created_at` ascending; imports, tokens and audit entries newest first; categories and presets by name, budgets by category name.
- **Status enum** of a transaction (`backend/app/models/transaction.py`):

| `status` | Meaning | Rules |
|---|---|---|
| `uncategorized` | in the inbox: no category yet, or set back by hand (the status is independent of the category, see below) | the `inbox` apply mode processes these |
| `categorized` | has a category (by rule, import or user) | only `all` mode touches them |
| `ignored` | left out of inbox, dashboard, analytics and budgets | never touched, in any mode |

`category_id` and `status` are independent fields: `PATCH` with `"category_id": null` unlinks the category and leaves `status` as it is. Treat `category_id` as the fact and `status` as the workflow flag.

## 5. Rules

A rule has `name` and `pattern` (1..200 characters each — the pattern limit of 200 applies to every match type, 422 above), `match_type`, `category_id`, `is_active` (default `true`) and `priority` (integer ≥ 0, default 0). Endpoints: `GET /api/v1/rules/` (`?active_only=true`), `POST /api/v1/rules/`, `GET /api/v1/rules/{rule_id}`, `PATCH /api/v1/rules/{rule_id}`, `DELETE /api/v1/rules/{rule_id}`, `POST /api/v1/rules/apply`.

| `match_type` | Matches a transaction when its `description` … |
|---|---|
| `substring` (default) | contains the pattern, case-insensitively |
| `exact` | equals the pattern, case-insensitively |
| `regex` | is matched anywhere by the Python `regex` pattern (`search` with `IGNORECASE`); each attempt is bounded to 0.1 s and a timeout counts as no match |

**Regex validation:** on create and update a `regex` pattern is compiled in a spawned, resource-limited child process (a budget of 2 CPU seconds and 128 MB; the CPU and address-space limits are enforced by the kernel, so ordinary machine load does not change the verdict; a child that reports nothing within 20 s is refused as too complex). A syntax error answers 422 `pattern is not a valid regular expression: …`; a pattern too costly to compile answers 422 `Pattern is too complex to compile.`. On update the check runs on the combination about to be stored whenever `pattern` or `match_type` is in the body.

**Apply mode** — the `apply_mode` query parameter of `POST /api/v1/rules/`, `PATCH /api/v1/rules/{rule_id}` and `POST /api/v1/rules/apply`:

| `apply_mode` | What happens after the write |
|---|---|
| `inbox` (default) | the active rules run over the `uncategorized` transactions only; an existing category is never overwritten. Exception: a transaction set back to `uncategorized` while keeping its category (end of section 4) is in the inbox and takes the rule's category |
| `all` | the active rules run over every non-ignored transaction and **overwrite existing categories, including manual ones**. Use deliberately: there is no undo. Transactions without a matching rule keep theirs |

The create and update endpoints discard the count; `POST /api/v1/rules/apply` returns `{"categorized": N}` (with `all`, N is the number of changed transactions).

**Which rule wins:** active rules are ordered by `priority` descending, then by `created_at` ascending; the first matching rule applies. Equal priority means the older rule wins. An inactive rule never matches.

Rules also run unasked: after a CSV import over the new rows only (`inbox` semantics). A rule created through categorize with `create_rule` (section 7) does **not** run until the next import or apply. Deleting a category deletes its rules.

## 6. Reading data efficiently

**`GET /api/v1/transactions/`** — filters: `status`, `category_id`, `search` (at most 200 characters, case-insensitive substring of the description; `%` and `_` in the text act as wildcards), `date_from`, `date_to` (inclusive), `amount_min`, `amount_max` (inclusive), `transaction_type` (`income` = amount > 0, `expense` = amount < 0), `page`, `page_size`.

- `sort`: one of `date`, `amount`, `description`, `id`, optionally with `:asc` or `:desc`. Default `date:desc`; a bare field sorts ascending. `description` sorts case-insensitively; ties are broken by `id` descending. So `sort=amount:asc` lists the biggest expenses first.
- `include_raw=true` adds `raw_data` to every item: the imported CSV row as the parser read it (column → string or null), `null` for manual entries. Without the flag the key is absent.

**`GET /api/v1/transactions/export?format=json|csv`** — the same filters, no paging and no `sort`; the order is always date descending, then id descending. `format` defaults to `csv`.

| `format` | Response |
|---|---|
| `json` | a bare array whose items always carry `raw_data` |
| `csv` | `text/csv; charset=utf-8`, attachment `transactions.csv`, columns `id,date,amount,description,category_id,status,raw_data` (RFC 4180, UTF-8 without BOM; `raw_data` as JSON text, empty when null) |

Cap: 50 000 matching rows. Above it the request is refused with 413 `Export exceeds the limit of 50000 rows. Narrow the filter.` — split by date.

**Inbox and aggregates.** Inbox, dashboard, analytics and budgets leave `ignored` transactions out; the list and the export do not unless you filter by `status`.

| Endpoint (analytics follows below) | Returns |
|---|---|
| `GET /api/v1/transactions/inbox` | the list with `status=uncategorized`; supports `search`, the date and amount filters, `transaction_type`, paging — not `sort` or `include_raw` |
| `GET /api/v1/transactions/inbox/count` | `{"count": N}` |
| `GET /api/v1/dashboard/` (`?year=&month=`, default the current month) | `current_month`; `monthly_history` (12 calendar months, oldest first, only months with rows); `expense_breakdown`, `income_breakdown` (per category a positive `total`, `transaction_count`, `percentage`; `category_name` is `Uncategorized` when the category is null); `uncategorized_count`. `income` and `expenses` are positive, `balance = income − expenses` |
| `GET /api/v1/categories/` | categories with `transaction_count` (all statuses) |
| `GET /api/v1/budgets/` (`?year=&month=`) | per budget `amount`, `spent` (positive), `remaining`, `percentage` |
| `GET /api/v1/imports/`, `GET /api/v1/imports/{job_id}` | import jobs (section 8) |
| `GET /api/v1/presets/` | saved CSV profiles |

**Spending** — `GET /api/v1/analytics/spending` with `group_by=category|month|description` (default `category`), `date_from`, `date_to`, `transaction_type`. Response: an array of `{"key", "label", "total", "count"}`. **`total` is the signed sum** (expenses negative), sorted by `total` ascending — with expenses only, the largest expense group first. Without `transaction_type` income and expenses net out inside a group.

| `group_by` | `key` | `label` |
|---|---|---|
| `category` | the category id as a string, `uncategorized` when null | category name, `Uncategorized` when null |
| `month` | `YYYY-MM` | same as `key` |
| `description` | the trimmed description (case-sensitive) | same as `key` |

**Recurring** — `GET /api/v1/analytics/recurring` with `months` (1..120, default 6; calendar months ending with the current one, up to today) and `min_occurrences` (2..60, default 3). Detection (`analytics_service.py`): transactions are grouped by normalised description (lower-cased, digits removed, whitespace collapsed); the group's median amount is the reference; candidates are the transactions within ±5 % of its absolute value; the longest chain of candidates whose consecutive gaps are 26–34 or 52–70 days (monthly, one skipped month tolerated) is reported when it has at least `min_occurrences` transactions in as many distinct months. Response: `description` (the most frequent spelling in the chain), `normalized_description`, `median_amount`, `occurrences`, `first_date`, `last_date`, `average_interval_days`; sorted by `median_amount`.

## 7. Writing data as the user (session token)

An agent token needs the `write:transactions` scope for everything in this section (section 3); its writes are held to its limits and leave an audit row.

**Manual transaction** — `POST /api/v1/transactions/` with `date`, `amount`, `description` (1..500 characters after trimming) and an optional `category_id` (one of your own categories, otherwise 404 `Category not found.`). The 201 response is the transaction: `status` is `categorized` when a category was given, else `uncategorized`; `import_job_id` and `raw_data` are null. Amount rules — send a decimal string with two places:

| Case | Result |
|---|---|
| `0`, `0.00` | 422 `Amount must not be zero.` |
| more than two decimal places (`-12.505`) | 422 `Decimal input should have no more than 2 decimal places` |
| absolute value 10000000000 or more | 422 `Amount must be below 9999999999.99.` |
| `-12.5`, `-12`, `1E+2`, or a JSON number | accepted and stored with two places |

**Duplicate detection** relies on the SHA-256 hash of `date|amount|description` (description trimmed and lower-cased) over the amount as the CSV parser read it; a later import of the same row skips it as a duplicate. Only the manual create path quantises the amount to two places before hashing. Two limitations: the hash is not checked when you post manually, so posting the same body twice creates two transactions; and a CSV amount with another number of decimals than two (`12.5` instead of `12.50`) hashes differently and is imported as a second transaction. Editing date, amount or description recomputes the hash of a row that was entered by hand (from the stored values), so the edited row is what a later import skips; an imported row keeps its hash whatever is edited, so a re-import of its file still skips it.

**Categorise one** — `POST /api/v1/transactions/{txn_id}/categorize` with `category_id`: sets the category and `status=categorized` (on an `ignored` transaction too). With `"create_rule": true` and `rule_pattern` (1..200 characters) it also creates an active `substring` rule named `Auto: <first 80 characters of the pattern>` with priority 0 — after the transaction was updated, and without running it over other transactions. `rule_pattern` without `create_rule` is ignored; `create_rule` without `rule_pattern` creates nothing.

**Bulk** — `POST /api/v1/transactions/bulk-categorize` with `{"transaction_ids": [...], "category_id": N}` → `{"updated": N}`. 1..1000 ids (422 above). Ids of other users are skipped and not counted; `ignored` transactions are set to `categorized` like any other.

**Edit, delete** — `PATCH /api/v1/transactions/{txn_id}` accepts `date`, `amount`, `description`, `category_id` (null unlinks) and `status`; the amount rules above apply, zero refused like on create. `DELETE /api/v1/transactions/{txn_id}` answers 204. Rules, categories, budgets and presets are written through their collections (sections 3 and 5). There: default categories cannot be deleted (400 `Default categories cannot be deleted.`); deleting a category unlinks its transactions (`categorized` ones go back to the inbox), deletes its rules and its budgets; budgets and presets are updated with `PUT`, not `PATCH`; duplicate names answer 409 (`Category '<name>' already exists.`, `A budget for this category already exists.`, `A preset named '<name>' already exists.`). No write in this section is audited today (section 10).

## 8. Imports (session token)

**`POST /api/v1/imports/upload`** — `multipart/form-data`, the file in the field **`file`**, the filename ending in `.csv` (otherwise 400 `Only .csv files are accepted.`). Query parameters describe the bank format; the defaults (`delimiter=","`, `date_column="date"`, `date_format="%Y-%m-%d"`, `amount_column="amount"`, …) are in the OpenAPI document. Set `debit_column` and `credit_column` together when the bank splits the amount (credit − debit).

**Limit:** `MAX_UPLOAD_SIZE_MB` per file, 25 by default (`backend/app/config.py`). Above it: 413 `File exceeds the 25 MB limit.` — judged by the declared `Content-Length` (plus a 64 KiB envelope allowance) or by the bytes read. Any request body over the limit plus 1 MiB is cut off while it arrives with 413 `Request body exceeds the 25 MB limit.`

**Job polling:** the 202 response is the job in status `pending`; the work runs in the background after the response and `status` goes through `processing` to `completed` or `failed`. Poll `GET /api/v1/imports/{job_id}` until it is one of the last two.

| Field | Meaning |
|---|---|
| `total_rows` | data rows in the file |
| `processed_rows` | inserted transactions |
| `duplicate_rows` | skipped as duplicates (in the file or already in the database) |
| `error_message` | see below; also set on `completed` jobs |

**Duplicates:** a row is skipped when its hash (section 7) occurs earlier in the file or already exists among the user's transactions — from an earlier import or a manual entry with the same date, two-decimal amount and description. The hash is over the amount as the parser normalised it, decimal places kept: `12.5` and `12.50` differ.

**Errors live in `error_message` of the job**, not in the upload response. Rows that fail to parse, whose amount the column cannot hold (`Row N: Amount must be below 9999999999.99.`), or that the transaction schema refuses for another reason such as more than two decimal places (`Row N: Decimal input should have no more than 2 decimal places`), are skipped and reported: if at least one row was imported or skipped, the job completes with `N row(s) skipped: <first 3 errors>`; if no row parsed at all, `status` is `failed` with the first 5 errors joined by `; `. A file in which every row is refused for its amount therefore completes with zero processed rows and the reasons in `error_message`. The job stores the file's name without any path, cut to 255 characters. An unexpected exception gives `failed` with the exception text. All are cut at 1000 characters. The active rules run over the new rows (`inbox` semantics). `DELETE /api/v1/imports/` removes the job history; the transactions stay.

## 9. Errors

| Shape | When |
|---|---|
| `{"detail": "<text>"}` | every domain error: 400, 401, 403, 404, 409, 413 and the 422s raised by the services |
| `{"detail": [{"type", "loc", "msg", "input", "ctx"}]}` | request validation errors (422): FastAPI's list, `loc` such as `["body", "amount"]` or `["query", "sort"]`. `input` is left out where it could betray a secret: for a rejected field named password, token, secret or the like, for such keys inside an echoed body, and for a body that reaches validation as raw bytes or a string (a form post, plain text) |
| `{"detail": "Internal Server Error.", "code": "internal_error", "request_id": "…"}` | unhandled exception (500); the traceback is logged with the request id |

- **`code`** is an optional machine-readable string next to `detail`. Today only the 500 shape carries it: the `ApiError` class exists (`backend/app/api/errors.py`) but no endpoint raises it. Branch on the status code and `detail` for now.
- **`X-Request-ID`** is on every response to a request against the API, 307, 413 and 500 included. Only CORS preflight responses (`OPTIONS` with an `Access-Control-Request-Method` header) are answered before that middleware and carry none. A request id matching `^[A-Za-z0-9_-]{8,64}$` is echoed; anything else is replaced by a generated 32-character hex id. Send one per logical operation and quote it when reporting a 500.
- **413 body limit:** request bodies above `MAX_UPLOAD_SIZE_MB` + 1 MiB are refused while they arrive, for every method (section 8).
- Ids of another user answer 404 (`Transaction not found.`, `Category not found.`, …), never 401 or 403: the API does not leak their existence. A foreign category in a rule, budget or transaction is such a 404 too.

## 10. Audit log

**`GET /api/v1/audit/`** — session JWT only; an agent token gets 403. `limit` is 1..500 (default 100); `before_id` returns only entries with a smaller `id`, so page backwards with the last id of the previous page. Order: newest first.

Fields: `id`, `actor` (`user` or `agent`), `api_token_id`, `action`, `resource_type`, `resource_id` (string or null), `before`, `after`, `request_id`, `created_at`.

| `action` | Recorded on | `before` / `after` |
|---|---|---|
| `token.create` | `POST /api/v1/tokens/` | `null` / `{"name", "scopes", "expires_at"}` |
| `token.revoke` | `DELETE /api/v1/tokens/{token_id}` | `{"name", "scopes", "expires_at"}` / `null` |

Nothing else is audited today: transaction, rule, category, budget and import writes leave no entry. An audit row is committed in the same transaction as the change it describes.

## 11. curl examples

```bash
BASE=http://localhost:8000

# 1. Log in: the session JWT
JWT=$(curl -s -X POST "$BASE/api/v1/auth/login" -H 'Content-Type: application/json' \
  -d '{"email":"you@example.com","password":"your-password"}' | jq -r .access_token)

# 2. Create a read-only agent token; the secret is shown once (field "token")
curl -s -X POST "$BASE/api/v1/tokens/" -H "Authorization: Bearer $JWT" \
  -H 'Content-Type: application/json' \
  -d '{"name":"agent","scopes":["read"],"expires_in_days":90,"password":"your-password"}'
TOKEN='fzw_…'   # paste the secret

# 3. Biggest expenses of 2026, with the imported row
curl -s "$BASE/api/v1/transactions/?date_from=2026-01-01&date_to=2026-12-31&transaction_type=expense&sort=amount:asc&page_size=200&include_raw=true" \
  -H "Authorization: Bearer $TOKEN" -H 'X-Request-ID: run-20261213-01'

# 4. The same filter as CSV (the default format)
curl -s "$BASE/api/v1/transactions/export?date_from=2026-01-01&date_to=2026-12-31&transaction_type=expense" \
  -H "Authorization: Bearer $TOKEN" -o expenses.csv

# 5. Spending by category in 2026, expenses only
curl -s "$BASE/api/v1/analytics/spending?group_by=category&date_from=2026-01-01&date_to=2026-12-31&transaction_type=expense" \
  -H "Authorization: Bearer $TOKEN"

# 6. Revoke the token with its id (session JWT; answers 204, repeating is harmless)
curl -s -o /dev/null -w '%{http_code}\n' -X DELETE "$BASE/api/v1/tokens/1" \
  -H "Authorization: Bearer $JWT"
```
