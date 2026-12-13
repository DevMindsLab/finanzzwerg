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

Two actors use the API: the **user** (browser, session JWT, may do everything) and an **agent** (API token, held to the token's scopes by a guard on every router but auth). **Milestone M2, the current one, lets an agent token write within its scopes**: `read` and the five `write:*` scopes can be granted (`POST /api/v1/tokens/`), every write is held to the token's limits, rate-limited and leaves audit rows the user can undo, and a write may carry an `Idempotency-Key` (sections 7 to 13). `propose` opens with M3: a token that asks for it is refused with 422 `The propose scope is not available before milestone M3.`

## 2. Authentication

Every request carries the credential in the `Authorization` header as a bearer token. The prefix tells the two credentials apart (`backend/app/api/deps.py`): `fzw_…` is an agent token, anything else is treated as a session JWT.

| | Session JWT | Agent token |
|---|---|---|
| For | browsers, scripts acting as the user | agents |
| Created by | `POST /api/v1/auth/login` with `{"email", "password"}` → `access_token` (`POST /api/v1/auth/register` returns one too) | `POST /api/v1/tokens/`, with a session JWT |
| Lifetime | `ACCESS_TOKEN_EXPIRE_DAYS`, default 30 days | `expires_in_days` 1..3650, or never when omitted |
| Revocation | none per session: stateless HS256. They stop working with a new `SECRET_KEY`, or when the account is deleted or deactivated (401 `User not found or inactive.`) | `DELETE /api/v1/tokens/{token_id}`, at once; repeating it answers 204 |
| Pausing | — | `POST /api/v1/tokens/{token_id}/pause` and `POST /api/v1/tokens/{token_id}/resume`, with a session JWT; while paused every request of the token answers 401 `Token is paused.`, the secret itself stays valid |
| Rights | everything | the token's scopes (section 3), within its limits (section 11) |

- Agent tokens — `POST /api/v1/tokens/` body: `name` (1..100 characters after trimming), `scopes` (1..20 entries: `read` and the `write:*` scopes, section 3), optional `expires_in_days` (a JSON integer, 1..3650; `"90"` and `90.0` are refused), optional `limits` (see below), `password` (the user's password, asked again). The 201 response is the token as listed plus **`token`, the secret**: `fzw_` followed by 40 characters `[A-Za-z0-9_-]`. It is shown exactly this once; only its SHA-256 hash is stored. `GET /api/v1/tokens/` lists the user's tokens, newest first: `id`, `name`, `prefix` (the first 8 characters), `scopes`, `created_at`, `last_used_at`, `expires_at`, `revoked_at`, `paused_at`, `limits`, `effective_limits` — never the secret (`TokenResponse`, `backend/app/schemas/token.py`).
- `last_used_at` is refreshed at most once a minute: a hint, not an audit trail.
- **Change a token** — `PATCH /api/v1/tokens/{token_id}` with any of `name`, `scopes`, `limits`, with a session JWT (`backend/app/api/v1/tokens.py`). Only what was sent changes: an omitted field keeps its value, `limits: null` puts every limit back to its default, and `scopes` is judged as on create. The 200 response is the token as listed; the secret is not shown again and stays valid — with the new scopes from the next request on, since the guard reads the stored row per request. An empty body is the list-shaped 422 (`Send at least one of name, scopes and limits.`); a null `name` or `scopes` is a 422 too. The change and its audit row are one transaction; a body that changes nothing answers 200 and writes no row. Another user's token id, or an unknown one, answers 404 `Token not found.`
- **Pause and resume** — `POST /api/v1/tokens/{token_id}/pause` answers 200 with the token, `paused_at` set; from then on every request of the secret answers 401 `Token is paused.` and nothing else about the token changes. `POST /api/v1/tokens/{token_id}/resume` answers 200 with `paused_at` null. Each writes its audit row only when it changed something: a repeated pause or resume answers 200 and writes nothing, and a revoked token is final — it is never paused (200, nothing written). Both answer 404 for another user's or an unknown token. A write of the token that was in flight when the pause landed is refused under the lock with the same 401 and writes nothing (section 11).
- A wrong password answers 400 `Wrong password.` (checked before the scopes and the limits). Revoking answers 204; of two requests that race only the one that revoked the token writes the audit entry.
- **Passwords** (register, and the change through `PATCH /api/v1/auth/me`): at least 8 characters, at most 72 bytes in UTF-8, no NUL byte; otherwise 422. Signing in is not restricted by this, so an existing account stays reachable.

**Token limits** — `limits` in the create body and in the PATCH body: an object with any of the five keys below, or `null` (the defaults in `AGENT_LIMITS`, `backend/app/config.py`). A key that is left out keeps its default; `"key": null` removes that limit — "no cap" is always an explicit decision of the user. Judged by `validate_limits` in `backend/app/services/limits_service.py`; its message is the 422, a plain string like the scope refusals.

| Key | Default | Accepts | Stored and listed as |
|---|---|---|---|
| `max_bulk` | 500 | a JSON integer ≥ 1 | the integer |
| `budget_max_change_pct` | 20 | a number or a plain decimal string, 0 to 1000000 (`PCT_CAP`) | an integer when whole, else a float |
| `budget_max_change_abs` | `"200.00"` | a number or a plain decimal string, 0 or more | a decimal string with two places |
| `daily_writes` | 2000 | a JSON integer ≥ 0 | the integer |
| `allow_delete` | `false` | `true` or `false` | the boolean |

A number or a plain decimal string: digits with an optional fraction — no exponent notation (`1e30`), sign, spaces, underscores or digits outside ASCII (`１２`); a JSON number counts as its decimal value. A count must be a JSON integer: `"5"`, `5.0` and `true` are refused. The messages: `Unknown limit: <key>.`, `Limit <key> must be a whole number or null.`, `Limit <key> must be at least <minimum>.` (1 for `max_bulk`, 0 for the rest), `Limit <key> must be an amount.`, `Limit <key> must be at most 1000000.`, `Limit allow_delete must be true or false (or null).` A `limits` that is neither an object nor `null` (a list, a string, a number) never reaches the service: the body field is a dict or null (`TokenLimitsBody`, `backend/app/schemas/token.py`), so on create and on update request validation refuses it with the list-shaped 422 (`Input should be a valid dictionary`, `loc` `["body", "limits"]`). `Limits must be a dict with the named limits as keys.` is what `validate_limits` raises for a caller that hands it such a value — not an answer of the API.

The listing shows `limits` (the stored overrides: `null`, or a key missing from the object, means the default) and `effective_limits` (the overrides merged with the defaults — the values the write paths judge, section 11; computed, never stored).

**Rate limit** — every request that authenticates as an agent token counts against that token's budget of `AGENT_RATE_LIMIT_PER_MINUTE` requests per minute, 120 by default (`backend/app/config.py`; `backend/app/services/rate_limit_service.py`, checked in `get_auth_context`, `backend/app/api/deps.py`). Reads and writes count alike, whatever they answer — a 403 of the guard, a 404 or a 422 included. Nothing that fails authentication counts (an unknown, revoked, expired or paused secret; an inactive user), a user session never counts, and a refused request does not extend the window. The window is fixed and per token: it starts with the token's first request and lasts 60 seconds; the next request after it starts a new one. The store is the memory of the one app process, so a restart forgets every window. Above the limit the request answers 429 `{"detail": "Rate limit exceeded.", "code": "rate_limited", "request_id": "…"}` with a `Retry-After` header (whole seconds until the window ends, 1 to 60): back off for that long.

| Status | Meaning | `detail` you will see |
|---|---|---|
| 401 | credential missing, invalid, expired, revoked — or paused | `Not authenticated.` · `Invalid or expired token.` (session JWT) · `Invalid or revoked token.` (agent token unknown, expired, revoked, or with a tampered scopes column) · `Token is paused.` (agent token) · `User not found or inactive.` |
| 403 | authenticated, but not allowed | `Not allowed with an agent token.` · `Token lacks scope '<scope>'.` |

Authentication is resolved first, so a revoked or paused token on a forbidden path is a 401, not a 403. Agent tokens can never reach `/api/v1/auth/*` (including `GET`, `PATCH` and `DELETE /api/v1/auth/me`; the last deletes the account), `/api/v1/tokens/*` or `/api/v1/audit/*`, whatever their scopes (`NEVER_FOR_AGENTS` in `backend/app/api/scopes.py`); section 3 names the routes that are closed to them for writes only. Register and login are public anyway.

## 3. Scopes and the current milestone

| Scope | Allows, once a token holds it |
|---|---|
| `read` | every GET/HEAD/OPTIONS request: transactions, inbox, export, categories, rules, imports, presets, budgets, dashboard, analytics. Mandatory part of every token. |
| `propose` | create proposals (M3) |
| `write:transactions` | categorise one transaction, categorise in bulk (`POST /api/v1/transactions/bulk-categorize`), create, edit and delete transactions — a `DELETE` is held to the limit `allow_delete` too (section 11) |
| `write:rules` | create, edit, delete rules, and run them over the transactions (`POST /api/v1/rules/apply`) |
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

**Milestone M2 (current): `read` and every `write:*` scope can be granted.** `propose` stays a reserved name until M3: `POST /api/v1/tokens/` and `PATCH /api/v1/tokens/{token_id}` answer 422 `The propose scope is not available before milestone M3.` for a set that names it. Unknown scopes answer `Unknown scopes: <name>.` with every unknown name of the set, sorted and joined by a comma (`Unknown scopes: aaa, zzz.` for two); a non-empty set without `read` answers `Every token needs the 'read' scope.`; an empty list is a request validation error (the list-shaped 422). A token without the scope of a path's prefix answers 403 `Token lacks scope '…'`.

**Closed to agents for writes, whatever the scopes** (`NEVER_FOR_AGENTS_BY_METHOD`, same file; reading stays a read):

| Route | What it does | So an agent with `write:imports` |
|---|---|---|
| `DELETE /api/v1/imports/` | clears the import history | uploads and reads jobs, never clears the history |
| `POST /api/v1/presets/{preset_id}/set-default`, `DELETE /api/v1/presets/default` | makes or removes the default preset | manages presets, never the default one |

All answer 403 `Not allowed with an agent token.`

## 4. Conventions

**Trailing slash.** Collection paths end with `/`; item and action paths do not. A call with the wrong form is answered with `307 Temporary Redirect` and a `Location` header pointing at the right path — issued before authentication, so follow it or fix the URL.

| Collections (with `/`) | Items and actions (without) |
|---|---|
| `/api/v1/transactions/`, `/api/v1/categories/`, `/api/v1/rules/`, `/api/v1/imports/`, `/api/v1/presets/`, `/api/v1/budgets/`, `/api/v1/dashboard/`, `/api/v1/audit/`, `/api/v1/tokens/` | `/api/v1/auth/login`, `/api/v1/auth/register`, `/api/v1/auth/me`, `/api/v1/transactions/{txn_id}`, `/api/v1/transactions/{txn_id}/categorize`, `/api/v1/transactions/bulk-categorize`, `/api/v1/transactions/inbox`, `/api/v1/transactions/inbox/count`, `/api/v1/transactions/export`, `/api/v1/categories/{category_id}`, `/api/v1/rules/{rule_id}`, `/api/v1/rules/apply`, `/api/v1/imports/upload`, `/api/v1/imports/{job_id}`, `/api/v1/presets/{preset_id}`, `/api/v1/presets/{preset_id}/set-default`, `/api/v1/presets/default`, `/api/v1/budgets/{budget_id}`, `/api/v1/analytics/spending`, `/api/v1/analytics/recurring`, `/api/v1/tokens/{token_id}`, `/api/v1/tokens/{token_id}/pause`, `/api/v1/tokens/{token_id}/resume`, `/api/v1/audit/{entry_id}/undo`, `/api/v1/audit/undo-since` |

- **Amounts** are decimal strings with two places, `"-12.50"`. Expenses are negative, income positive. Parse them as decimals, never as floats.
- **Dates** are `YYYY-MM-DD`, also in `date_from` and `date_to`. **Timestamps** are ISO 8601 with a timezone (`2026-12-13T05:05:00.123456Z` for UTC).
- **`id`** fields are integers.
- **What a column holds bounds the input, and the bound is a 422**: a category's `name` (100 characters) and `icon` (50), a rule's `name` and `pattern` (200) and `priority` (integer 0..2147483647), a preset's or token's `name` (100), a transaction's `description` (500), and every amount (a budget's like a transaction's: below 10000000000, section 7). A `category_id` that is no id of yours answers 404 `Category not found.`, whatever its size.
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

A rule has `name` and `pattern` (1..200 characters each — the pattern limit of 200 applies to every match type, 422 above), `match_type`, `category_id`, `is_active` (default `true`) and `priority` (integer 0..2147483647, default 0). Endpoints: `GET /api/v1/rules/` (`?active_only=true`), `POST /api/v1/rules/`, `GET /api/v1/rules/{rule_id}`, `PATCH /api/v1/rules/{rule_id}`, `DELETE /api/v1/rules/{rule_id}`, `POST /api/v1/rules/apply`.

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
| `all` | the active rules run over every non-ignored transaction and **overwrite existing categories, including manual ones**. Use deliberately: a user's own apply has no undo (an agent's has, section 12). Transactions without a matching rule keep theirs |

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

## 7. Writing data (session token, or an agent with `write:transactions`)

The endpoints are the same for both actors and answer the same. What differs for an agent token (the agent branches in `backend/app/api/v1/transactions.py`):

- it needs `write:transactions` (section 3);
- each request is one transaction that holds the change and its audit rows together (section 10): a failed write changes nothing;
- before anything is written the request is held to the token's limits (section 11) — the lookup of the id (404) comes first, then the limits (422 `limit_exceeded`), then the write; a `DELETE` needs `allow_delete`;
- a request that carries an `Idempotency-Key` is made once per key (section 13);
- the writes of one token run one after another (section 11).

**Manual transaction** — `POST /api/v1/transactions/` with `date`, `amount`, `description` (1..500 characters after trimming) and an optional `category_id` (one of your own categories, otherwise 404 `Category not found.`). The 201 response is the transaction: `status` is `categorized` when a category was given, else `uncategorized`, and `import_job_id` is null. It has no `raw_data` key at all (`TransactionResponse`): the listings show `raw_data` — null for a manual entry — only with `include_raw=true` (section 6). Amount rules — send a decimal string with two places:

| Case | Result |
|---|---|
| `0`, `0.00` | 422 `Amount must not be zero.` |
| more than two decimal places (`-12.505`) | 422 `Decimal input should have no more than 2 decimal places` |
| absolute value 10000000000 or more | 422 `Amount must be below 9999999999.99.` |
| `-12.5`, `-12`, `1E+2`, or a JSON number | accepted and stored with two places |

**Duplicate detection** relies on the SHA-256 hash of `date|amount|description` (description trimmed and lower-cased) over the amount as the CSV parser read it; a later import of the same row skips it as a duplicate. Only the manual create path quantises the amount to two places before hashing. Two limitations: the hash is not checked when you post manually, so posting the same body twice creates two transactions; and a CSV amount with another number of decimals than two (`12.5` instead of `12.50`) hashes differently and is imported as a second transaction. Editing date, amount or description recomputes the hash of a row that was entered by hand (from the stored values), so the edited row is what a later import skips; an imported row keeps its hash whatever is edited, so a re-import of its file still skips it.

**Categorise one** — `POST /api/v1/transactions/{txn_id}/categorize` with `category_id`: sets the category and `status=categorized` (on an `ignored` transaction too). With `"create_rule": true` and `rule_pattern` (1..200 characters) it also creates an active `substring` rule named `Auto: <first 80 characters of the pattern>` with priority 0 — after the transaction was updated, and without running it over other transactions. `rule_pattern` without `create_rule` is ignored; `create_rule` without `rule_pattern` creates nothing.

**Bulk** — `POST /api/v1/transactions/bulk-categorize` with `{"transaction_ids": [...], "category_id": N}` → `{"updated": N}`. 1..1000 ids (422 above). Ids of other users are skipped and not counted; `ignored` transactions are set to `categorized` like any other.

**Edit, delete** — `PATCH /api/v1/transactions/{txn_id}` accepts `date`, `amount`, `description`, `category_id` (null unlinks) and `status`; the amount rules above apply, zero refused like on create. `DELETE /api/v1/transactions/{txn_id}` answers 204. Rules, categories, budgets and presets are written through their collections (sections 3 and 5). There: default categories cannot be deleted (400 `Default categories cannot be deleted.`); deleting a category unlinks its transactions (`categorized` ones go back to the inbox), deletes its rules and its budgets; budgets and presets are updated with `PUT`, not `PATCH`; duplicate names answer 409 (`Category '<name>' already exists.`, `A budget for this category already exists.`, `A preset named '<name>' already exists.`). The user's own writes in this section leave no audit row; an agent's do, one per changed row (section 10).

## 8. Imports (session token, or an agent with `write:imports`)

**`POST /api/v1/imports/upload`** — `multipart/form-data`, the file in the field **`file`**, the filename ending in `.csv` (otherwise 400 `Only .csv files are accepted.`). Query parameters describe the bank format; the defaults (`delimiter=","`, `date_column="date"`, `date_format="%Y-%m-%d"`, `amount_column="amount"`, …) are in the OpenAPI document. Set `debit_column` and `credit_column` together when the bank splits the amount (credit − debit).

**Limit:** `MAX_UPLOAD_SIZE_MB` per file, 25 by default (`backend/app/config.py`). Above it: 413 `File exceeds the 25 MB limit.` — judged by the declared `Content-Length` (plus a 64 KiB envelope allowance) or by the bytes read. Any request body over the limit plus 1 MiB is cut off while it arrives with 413 `Request body exceeds the 25 MB limit.`

**Job polling:** the 202 response is the job in status `pending`; the work runs in the background after the response and `status` goes through `processing` to `completed` or `failed`. Poll `GET /api/v1/imports/{job_id}` until it is one of the last two.

| Field | Meaning |
|---|---|
| `total_rows` | data rows in the file |
| `processed_rows` | inserted transactions |
| `duplicate_rows` | skipped as duplicates (in the file or already in the database) |
| `error_message` | see below; also set on `completed` jobs |

**Duplicates:** a description longer than 500 characters is cut to that length before the hash is computed, and the row imports with the shorter text. A row is skipped when its hash (section 7) occurs earlier in the file or already exists among the user's transactions — from an earlier import or a manual entry with the same date, two-decimal amount and description. The hash is over the amount as the parser normalised it, decimal places kept: `12.5` and `12.50` differ.

**Errors live in `error_message` of the job**, not in the upload response. Rows that fail to parse, whose amount the column cannot hold (`Row N: Amount must be below 9999999999.99.`), or that the transaction schema refuses for another reason such as more than two decimal places (`Row N: Decimal input should have no more than 2 decimal places`), are skipped and reported: if at least one row was imported or skipped, the job completes with `N row(s) skipped: <first 3 errors>`; if no row parsed at all, `status` is `failed` with the first 5 errors joined by `; `. A file in which every row is refused for its amount therefore completes with zero processed rows and the reasons in `error_message`. The job stores the file's name without any path, cut to 255 characters. An unexpected exception gives `failed` with the exception text. All are cut at 1000 characters. The active rules run over the new rows (`inbox` semantics). `DELETE /api/v1/imports/` removes the job history; the transactions stay.

**As an agent** (`backend/app/api/v1/imports.py`): an agent token with `write:imports` uploads the same way. Only the start is its write — one audit row `import.start` with `after` = `{"filename": "<name>"}`, counted against `daily_writes` (section 11); the job then runs in the background as for the user, and the transactions it inserts leave no audit row. `import.start` has no inverse: the user cannot undo it (section 12). `DELETE /api/v1/imports/` is closed to agents (section 3). An upload with an `Idempotency-Key` starts one import per key (section 13).

## 9. Errors

| Shape | When |
|---|---|
| `{"detail": "<text>"}` | every domain error raised as a plain `HTTPException`: 400, 401, 403, 404, 409, 413 and the 422s of the services and of the scopes and limits of a token |
| `{"detail": "<text>", "code": "<code>", "request_id": "…"}` | every `ApiError` answer (`backend/app/api/errors.py`): the machine-readable answers of M2 in the table below, and the 500. `request_id` is the id the `X-Request-ID` header carries |
| `{"detail": [{"type", "loc", "msg", "input", "ctx"}]}` | request validation errors (422): FastAPI's list, `loc` such as `["body", "amount"]` or `["query", "sort"]`. `input` is left out where it could betray a secret: for a rejected field named password, token, secret or the like, for such keys inside an echoed body, and for a body that reaches validation as raw bytes or a string (a form post, plain text) |
| `{"detail": "Internal Server Error.", "code": "internal_error", "request_id": "…"}` | unhandled exception (500); the traceback is logged with the request id |

- **`code`** is a machine-readable string next to `detail`, for branching without parsing text. It is on every answer raised as an `ApiError`; the other errors (401, 403, the 404 of a lookup, the 409 of a taken name, 413, and the 422s of scopes, of the limits of a token and of request validation) carry `detail` only — there, branch on the status and the text.

| `code` | Status | Raised when | Section, module |
|---|---|---|---|
| `rate_limited` | 429 | the token's per-minute budget is used up; `Retry-After` says for how long | 2, `backend/app/api/deps.py` |
| `limit_exceeded` | 422 | the write would break a limit of the token; `detail` names every limit it breaks, `Limit 'max_bulk'.` | 11, `backend/app/services/limits_service.py` |
| `invalid_idempotency_key` | 422 | the `Idempotency-Key` is not 1 to 128 printable ASCII characters | 13, `backend/app/services/idempotency_service.py` |
| `idempotency_conflict` | 422 | the key was used for another request: another method, path, query string or body | 13, same module |
| `idempotency_in_progress` | 409 | the key's first request is still running, or died without an answer less than 24 hours ago | 13, same module |
| `not_found` | 404 | the undo routes: no audit entry of the caller's with that id | 12, `backend/app/services/undo_service.py` |
| `not_undoable` | 422 | the undo routes: the entry cannot be undone in principle (a user's row, an import start, an undo's own row) | 12, same module |
| `already_undone` | 409 | the undo routes: the unit of the entry was undone before | 12, same module |
| `undo_conflict` | 409 | the undo routes: a row of the unit is no longer in the state the action left it in; `detail` names the entry and the reason | 12, same module |
| `internal_error` | 500 | unhandled exception | `backend/app/api/errors.py` |

- **`X-Request-ID`** is on every response to a request against the API, 307, 413 and 500 included. Only CORS preflight responses (`OPTIONS` with an `Access-Control-Request-Method` header) are answered before that middleware and carry none. A request id matching `^[A-Za-z0-9_-]{8,64}$` is echoed; anything else is replaced by a generated 32-character hex id. Send one per logical operation — an agent's audit rows are grouped by it into one unit (section 12) — and quote it when reporting a 500.
- **413 body limit:** request bodies above `MAX_UPLOAD_SIZE_MB` + 1 MiB are refused while they arrive, for every method (section 8).
- Ids of another user answer 404 (`Transaction not found.`, `Category not found.`, …), never 401 or 403: the API does not leak their existence. A foreign category in a rule, budget or transaction is such a 404 too.

## 10. Audit log

**`GET /api/v1/audit/`** — session JWT only; an agent token gets 403 (`backend/app/api/v1/audit.py`, `audit_service.list`). Filters: `limit` is 1..500 (default 100); `before_id` returns only entries with a smaller `id`, so page backwards with the last id of the previous page; `actor` (`user` or `agent`, anything else is the list-shaped 422); `api_token_id` (only the entries written through that token — another user's token id answers an empty list, like an unknown one); `include_raw=true` adds `raw_data` — the imported CSV row a transaction's state carries — to every `before` and `after` that has it. Without the flag the key is left out of the listing (the stored rows keep it, so an undo restores a deleted imported row exactly). Order: newest first.

Fields: `id`, `actor` (`user` or `agent`), `api_token_id` (null for a user's rows), `action`, `resource_type`, `resource_id` (string or null), `before`, `after`, `request_id`, `created_at`, `undone`, `undoable`. `undoable`: an agent's row of an action that has an inverse — true also after the unit was undone; `undone`: the unit was undone (section 12). Both are judged from the loaded row alone (`backend/app/schemas/audit.py`).

**What is recorded** (`audit_service.record`, `backend/app/services/audit_service.py`; an agent's rows through `audit_rows` in `backend/app/services/agent_writes.py`). Timestamps inside `before` and `after` are ISO strings or null.

| `actor` | `action` | Recorded on | `before` / `after` |
|---|---|---|---|
| user | `token.create` | `POST /api/v1/tokens/` | `null` / `{"name", "scopes", "expires_at", "limits"}` |
| user | `token.update` | `PATCH /api/v1/tokens/{token_id}` | `{"name", "scopes", "limits"}` / the same three after the change |
| user | `token.pause`, `token.resume` | `POST /api/v1/tokens/{token_id}/pause`, `POST /api/v1/tokens/{token_id}/resume` | `{"name", "scopes", "paused_at"}` / the same with `paused_at` set, or null |
| user | `token.revoke` | `DELETE /api/v1/tokens/{token_id}` | `{"name", "scopes", "expires_at"}` / `null` |
| user | `audit.undo` | the undo routes (section 12) | `null` / `{"undone_entry_ids": [...]}` |
| agent | `transaction.create`, `transaction.update`, `transaction.categorize`, `transaction.delete` | the transaction routes (section 7) | the capture of the row / the capture after the change, `null` for a delete |
| agent | `rule.create`, `rule.update`, `rule.delete` | the rule routes (section 5), and a categorize with `create_rule` | `capture_rule` / after, `null` for a delete |
| agent | `category.create`, `category.update`, `category.delete` | the category routes | `capture_category` / after, `null` for a delete |
| agent | `budget.create`, `budget.update`, `budget.delete` | the budget routes | `capture_budget` / after, `null` for a delete |
| agent | `preset.create`, `preset.update`, `preset.delete` | the preset routes | `capture_preset` / after, `null` for a delete |
| agent | `import.start` | `POST /api/v1/imports/upload` (section 8) | `null` / `{"filename": "<name>"}` |

- **One row per changed row**, all with the request's `X-Request-ID`, committed in the same transaction as the change. A bulk categorize writes one `transaction.categorize` row per transaction that changed; a category delete writes the category's `category.delete`, one `transaction.update` per unlinked transaction, one `rule.delete` per deleted rule and one `budget.delete`; a rule create, update or apply writes `transaction.categorize` rows for every transaction the apply changed, next to the rule's own row when the rule changed.
- **An update that changes nothing writes no row** — a categorize to the state the transaction already has, an unchanged budget amount, an unchanged rule — and so adds nothing to the day's count (section 11). The transactions a rule's re-apply changes still get theirs.
- **The capture** (`capture_*` in `backend/app/services/agent_writes.py`). A transaction: `date` (ISO), `amount` (a decimal string with two places), `description`, `category_id`, `status`, and three fields no request can set but a restore needs — `hash`, `import_job_id` and `raw_data`, the imported CSV row as the parser read it (column → string or null; null for a manual entry). A rule: `name`, `pattern`, `match_type`, `category_id`, `is_active`, `priority`. A category: `name`, `color`, `icon`, `is_income`, `is_default`. A budget: `amount`, `category_id`. A preset: `name`, `profile`, `is_default`.
- **The user's own writes** — transactions, rules, categories, budgets, presets, imports — leave no row. Only the token routes and the undo routes audit the user.

## 11. Limits on an agent's writes

The five limits of section 2 are judged on an agent's write path, inside the write's transaction and before anything is written (`check_bulk`, `check_delete`, `check_budget_change`, `check_daily_writes` in `backend/app/services/limits_service.py`, called from the routers after their lookup, under the token's lock). A refused write changes nothing, writes no audit row, counts nothing, and leaves an `Idempotency-Key` free (section 13). All of them answer the same 422: `{"detail": "Limit 'max_bulk'.", "code": "limit_exceeded", "request_id": "…"}` — one `Limit '<key>'.` per limit the write would break, separated by a space (a budget change can break two: `Limit 'budget_max_change_pct'. Limit 'budget_max_change_abs'.`).

| Limit | Judged on | Refused when |
|---|---|---|
| `max_bulk` | `POST /api/v1/transactions/bulk-categorize` | the request names more ids than the limit — the ids sent, before the user's own are picked out |
| `allow_delete` | every `DELETE`: a transaction, a category, a rule, a budget, a preset | the limit is `false`; a stored `null` means not limited |
| `budget_max_change_pct`, `budget_max_change_abs` | `POST /api/v1/budgets/`, `PUT /api/v1/budgets/{budget_id}` | the amount moves by more than the percentage of the old amount **and** by more than the absolute amount — either limit alone is enough. A new budget has no old amount: only the absolute limit applies to its amount. An unchanged amount is always allowed |
| `daily_writes` | every write of the token | the audit rows this token wrote since the start of the current UTC day (actor `agent`, this token, action not `token.*`) plus the rows the write is about to write exceed the limit |

`daily_writes` counts rows, not requests (section 10): a bulk categorize one per owned id, conservatively, before it is known which ones change; a category delete the category, each unlinked transaction, each deleted rule and the budget; a rule create, update or apply the rule (when it changed) plus each transaction the apply changes — counted after the apply ran, still before the commit; a categorize with `create_rule` two; an import upload one. An undone action's rows stay in the log, so they keep counting (section 12).

**Order.** For a write that names an id the lookup comes first: an unknown or foreign id answers 404 (`Transaction not found.`, `Rule not found.`, …), whatever the limits say. For a create the route's own refusals come first — the 409 of a taken name (`Category '<name>' already exists.`, …), the 404 of a category that is not the user's — then the limits, then the write.

**One write at a time.** The writes of one token run one after another (`agent_transaction` and `lock_token` in `backend/app/services/agent_writes.py`): each write locks the token's row first and holds the lock until it commits or rolls back, so a second write of the same token waits, then counts the rows the first one committed and reads the rows as committed at that moment — the budget amount, the category, the limits. A token that was revoked, expired, paused or deleted while its write waited answers 401 (`Invalid or revoked token.` or `Token is paused.`), and nothing is written or counted. A failed write rolls back whole: no change, no audit row, nothing counted. The user's undo takes the same lock first, so a write that waited for an undo reads the restored rows (section 12). A write that reaches rows of several tables — a rule with its apply, a category delete — locks them in one order, that of the undo (`backend/app/services/lock_order.py`), so none of these writes and no undo can wait for a row another of them holds.

## 12. Undo (user only)

Undo is for the user: both routes are under `/api/v1/audit/`, a prefix no agent token reaches whatever its scopes — the scope guard answers 403 `Not allowed with an agent token.` before the undo service is called (`NEVER_FOR_AGENTS` and `scope_guard` in `backend/app/api/scopes.py`).

**The unit is one agent request**: the audit rows of one token with one `request_id` and one `created_at`. A request writes its rows in one transaction and `now()` is that transaction's time, so they share it to the microsecond; a client that reuses an `X-Request-ID` for two requests gets two units. A unit is undone as a whole, in one transaction, or not at all.

| Route | Body | Answer |
|---|---|---|
| `POST /api/v1/audit/{entry_id}/undo` | none | `{"undone": 1, "skipped": 0}` — the unit the entry belongs to |
| `POST /api/v1/audit/undo-since` | `{"audit_id": N}` — a JSON integer ≥ 1; `"5"`, `5.0` and `true` are refused | `{"undone": U, "skipped": S}` — every agent unit of the caller with a row of that id or a higher one, newest unit first |

**What an undo does** to each row of the unit, every check before the first write. An update row: the row must still look like `after`; every field of `before` is written back. A create row: the row must still look like `after`; it is deleted — a created category must have lost every reference again. A delete row: no row with that id may exist, its unique key must be free (for a transaction its hash, since a line the user has again would come back as a visible duplicate) and its parents must exist; the row is inserted again with its old id — an imported transaction with its hash, its import job and its raw line. `undo-since` runs the units newest first, so each is judged against the state its own action left; a unit counts as a whole even when `audit_id` points into its middle, and the anchor may be one of the user's own entries — the agent units above it are what counts.

**Errors** (the shape of section 9):

| Status | `code` | `detail` | When |
|---|---|---|---|
| 404 | `not_found` | `Entry not found.` | no entry of the caller's with that id — `audit_id` included |
| 422 | `not_undoable` | `This entry cannot be undone.` | the entry is a user's row, or the unit's action has no inverse: `import.start` (the job ran on its own), and an `audit.undo` row itself |
| 409 | `already_undone` | `This entry was already undone.` | the unit was undone before — also for a second undo that waited for the first |
| 409 | `undo_conflict` | `Entry <id> cannot be undone: <reason>.` | a row of the unit is no longer in the state the action left it in; everything is rolled back, nothing changes |

The reasons: `the row changed since` (the row differs from its `after`, or a unique key was taken between the check and the write), `the row is gone`, `a row with that id exists`, `a category of that name exists`, `a budget for that category exists`, `a preset of that name exists`, `a transaction with that hash exists`, `its category is gone`, `its import job is gone`, `a transaction, rule or budget references it` (a created category), `its recorded state is missing` (only after a direct database write). In `undo-since` a conflict anywhere rolls back everything and names the entry; `skipped` counts the units that were already undone or have no inverse — an `import.start` inside the range is skipped, not an error.

**What an undo leaves.** One `audit.undo` row (actor `user`, `resource_id` the unit's oldest row, `after` = `{"undone_entry_ids": [the unit's rows, ascending]}`, the request id of the undo request), and on every row of the unit the markers `undone_at` (one timestamp for the unit) and `undone_by_entry_id` (that row) — the listing shows the former as `undone`. The original rows stay in the log, so the day's count keeps them (section 11). An undone unit cannot be undone again (409 `already_undone`); an `audit.undo` row cannot be undone (422 `not_undoable`).

## 13. Idempotency-Key

An agent's write that carries an `Idempotency-Key` header is made once per token and key (`backend/app/services/idempotency_service.py`; `IdempotencyMiddleware` in `backend/app/main.py`; the key is judged in `get_auth_context`, `backend/app/api/deps.py`). It is for POST, PUT, PATCH and DELETE — a read ignores the header. A user session's header is ignored entirely: not even judged, so two identical POSTs create two rows.

**The key** is 1 to 128 printable ASCII characters (33 to 126 — no space, no control character, nothing else). Anything else answers 422 `invalid_idempotency_key` (`Idempotency-Key must be 1 to 128 printable ASCII characters (33 to 126).`) before anything is written; the request was counted by the rate limit like any other.

**The key is bound to one request.** The stored hash is the SHA-256 of the method, the path with its query string, and the body bytes; a `multipart/form-data` body is hashed by its parts — the name, the file name and the content of each, in their order — never by the boundary, so two identical uploads are one request whatever boundary the client chose. Another body, path, query string or method is another request.

**The decision** is taken inside the write's transaction, under the token's lock — two requests with one key wait for each other:

| The token's row for the key | This request | Answer |
|---|---|---|
| none | — | the row is written with the write; the request runs |
| holds an answer | the same hash | the stored status and JSON body, with `Idempotent-Replayed: true`; nothing is written, no audit row |
| holds an answer | another hash | 422 `idempotency_conflict` (`Idempotency-Key was already used for another request.`) |
| no answer, under 24 hours old | the same hash | 409 `idempotency_in_progress` (`A request with this Idempotency-Key is still in progress.`) |
| no answer, under 24 hours old | another hash | 422 `idempotency_conflict` |
| no answer, 24 hours old or more | any | the request takes the row over and runs again, whatever the hash |

**What is stored, and when.** Only a 2xx is stored — the status and the JSON body (a 204 as the status alone) — once the last byte of the answer was sent, in a session of its own. So a replayed create answers the stored 201 and a replayed rename (`PATCH /api/v1/categories/{category_id}` with a `name`) the stored 200 (not the 409 of the name the first run took), and a replayed upload the stored 202, stored before the import ran: a retry during a long import replays it, a crash in the import strands nothing. A 4xx leaves the key free — raised inside the transaction it rolls the key row back, answered after it the row is released: nothing was written, and the same key can be retried, a 404 included. Anything else (a 5xx, a timeout) leaves the row as it is.

**A failed request leaves the key free.** The key row is written in the write's own transaction: a write that fails inside it rolls back with its row — the limits, a taken name, a failing change, and on `POST /api/v1/budgets/` a category that is not the user's (that route checks the category's ownership inside the block, after the key was claimed, so the rollback takes the key row with it) — and a request refused before the transaction (request validation, a missing scope, the rate limit, a category that is not the user's on every other route that names one) never reaches the key. Either way the key works afterwards.

**The replay** is a request like any other: it is rate-limited, a paused or revoked token is refused as usual (401), and its answer carries the replaying request's own `X-Request-ID`, next to `Idempotent-Replayed: true`. The first answer carries no such header.

**What a 5xx does not promise:** that nothing was written. A write whose transaction committed and whose answer never got stored — the request died after the commit, the storing failed, the answer was not JSON — leaves its row without an answer: the key answers 409 until the row is 24 hours old, and from then on the take-over runs the write **again**. So after a 5xx or a timeout, read the resource first (a listing, a lookup by name) before reusing the key or sending the write anew; only a retry that answers the stored answer (`Idempotent-Replayed: true`) proves that the write happened exactly once.

## 14. curl examples

```bash
BASE=http://localhost:8000

# 1. Log in: the session JWT
JWT=$(curl -s -X POST "$BASE/api/v1/auth/login" -H 'Content-Type: application/json' \
  -d '{"email":"you@example.com","password":"your-password"}' | jq -r .access_token)

# 2. Create an agent token that may write transactions and rules, with a limit; the secret is shown once (field "token")
curl -s -X POST "$BASE/api/v1/tokens/" -H "Authorization: Bearer $JWT" \
  -H 'Content-Type: application/json' \
  -d '{"name":"agent","scopes":["read","write:transactions","write:rules"],"expires_in_days":90,"limits":{"daily_writes":100},"password":"your-password"}'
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

# 6. A write under an Idempotency-Key: a retry with the same key and the same body
#    answers the same 201, with the header Idempotent-Replayed: true, and writes nothing again
curl -s -X POST "$BASE/api/v1/transactions/" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -H 'X-Request-ID: run-20261213-02' -H 'Idempotency-Key: run-20261213-02' \
  -d '{"date":"2026-12-13","amount":"-12.50","description":"Coffee"}'

# 7. Pause the token (session JWT; answers 200 with paused_at set; the secret answers 401 from now on)
curl -s -X POST "$BASE/api/v1/tokens/1/pause" -H "Authorization: Bearer $JWT"

# 8. What the agent did, newest first; undo one of its requests as a whole (session JWT; answers {"undone": 1, "skipped": 0})
curl -s "$BASE/api/v1/audit/?actor=agent&api_token_id=1" -H "Authorization: Bearer $JWT"
curl -s -X POST "$BASE/api/v1/audit/42/undo" -H "Authorization: Bearer $JWT"

# 9. Revoke the token with its id (session JWT; answers 204, repeating is harmless)
curl -s -o /dev/null -w '%{http_code}\n' -X DELETE "$BASE/api/v1/tokens/1" \
  -H "Authorization: Bearer $JWT"
```
