// ── Auth ──────────────────────────────────────────────────────────────────────

export interface User {
  id: number;
  email: string;
  is_active: boolean;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  user: User;
}

// ── Categories ────────────────────────────────────────────────────────────────

export interface Category {
  id: number;
  name: string;
  color: string;
  icon: string | null;
  is_income: boolean;
  is_default: boolean;
  created_at: string;
  transaction_count: number;
}

export interface CategoryCreate {
  name: string;
  color: string;
  icon?: string;
  is_income: boolean;
}

export interface CategoryUpdate {
  name?: string;
  color?: string;
  icon?: string;
  is_income?: boolean;
}

// ── Transactions ──────────────────────────────────────────────────────────────

export type TransactionStatus = "uncategorized" | "categorized" | "ignored";

export interface Transaction {
  id: number;
  date: string;
  amount: string; // Decimal serialised as string
  description: string;
  category_id: number | null;
  category: Category | null;
  import_job_id: number | null;
  status: TransactionStatus;
  created_at: string;
  updated_at: string;
}

// ── API tokens ────────────────────────────────────────────────────────────────

export interface ApiToken {
  id: number;
  name: string;
  prefix: string;
  scopes: string[];
  created_at: string;
  last_used_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
  /** Set while the token is paused: it gets no access until it is resumed. */
  paused_at: string | null;
  /** The stored overrides of the default limits: null or a missing key means the default. */
  limits: TokenLimits | null;
  /** The limits in force: the overrides merged with the defaults. null means no limit; allow_delete false refuses deletes. */
  effective_limits: EffectiveTokenLimits;
}

/** The limits a token may override, as the API names them. */
export type TokenLimitKey =
  | "max_bulk"
  | "budget_max_change_pct"
  | "budget_max_change_abs"
  | "daily_writes"
  | "allow_delete";

/** Overrides of the default limits. Every key is optional; a stored null removes that limit. */
export interface TokenLimits {
  max_bulk?: number | null;
  budget_max_change_pct?: number | null;
  /** A plain decimal string with two places, e.g. "200.00" */
  budget_max_change_abs?: string | null;
  daily_writes?: number | null;
  allow_delete?: boolean | null;
}

/** The limits in force: all five keys, resolved. */
export interface EffectiveTokenLimits {
  max_bulk: number | null;
  budget_max_change_pct: number | null;
  budget_max_change_abs: string | null;
  daily_writes: number | null;
  allow_delete: boolean | null;
}

export interface ApiTokenCreate {
  name: string;
  scopes: string[];
  expires_in_days: number | null;
  /** Omitted: the defaults apply. */
  limits?: TokenLimits | null;
  password: string;
}

/** Body of PATCH /tokens/:id: only what was sent changes. `limits: null` resets every limit to the default; an object replaces the stored overrides as a whole. */
export interface ApiTokenUpdate {
  name?: string;
  scopes?: string[];
  limits?: TokenLimits | null;
}

/** Response of POST /tokens/ — carries the secret exactly once. Never persist it. */
export interface ApiTokenCreated extends ApiToken {
  token: string;
}

// ── Audit log ────────────────────────────────────────────────────────────────

export type AuditActor = "user" | "agent";

/** An entry as the server sends it. `undone` and `undoable` are not sent by every version of the server. */
export interface AuditEntryResponse {
  id: number;
  actor: AuditActor;
  api_token_id: number | null;
  /** e.g. "transaction.categorize", "rule.create", "token.create" */
  action: string;
  resource_type: string;
  resource_id: string | null;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  /** The entries of one request share their request id and their created_at. */
  request_id: string | null;
  created_at: string;
  undone?: boolean;
  undoable?: boolean;
}

/** An entry as the page reads it: a missing undo flag counts as false. */
export interface AuditEntry extends Omit<AuditEntryResponse, "undone" | "undoable"> {
  undone: boolean;
  undoable: boolean;
}

export interface AuditListParams {
  /** 1 to 500, the server's default is 100 */
  limit?: number;
  /** Only entries older than this entry id */
  before_id?: number;
  actor?: AuditActor;
  api_token_id?: number;
}

/** Answer of the two undo routes: how many entries were undone and how many were skipped. */
export interface UndoResult {
  undone: number;
  skipped: number;
}

export interface TransactionCreate {
  date: string; // YYYY-MM-DD
  amount: string; // dot decimal separator, expenses negative
  description: string;
  category_id: number | null;
}

export interface TransactionListResponse {
  items: Transaction[];
  total: number;
  page: number;
  page_size: number;
  pages: number;
}

export interface TransactionCategorize {
  category_id: number;
  create_rule?: boolean;
  rule_pattern?: string;
}

export interface BulkCategorize {
  transaction_ids: number[];
  category_id: number;
}

export interface TransactionFilters {
  page?: number;
  page_size?: number;
  status?: TransactionStatus;
  category_id?: number;
  search?: string;
  date_from?: string;
  date_to?: string;
  amount_min?: number;
  amount_max?: number;
  transaction_type?: "income" | "expense";
}

// ── Rules ─────────────────────────────────────────────────────────────────────

export type MatchType = "substring" | "exact" | "regex";

/** Which transactions a rule application touches: uncategorized only (backend default) or all but ignored. */
export type RuleApplyMode = "inbox" | "all";

export interface Rule {
  id: number;
  name: string;
  pattern: string;
  match_type: MatchType;
  category_id: number;
  category: Category;
  is_active: boolean;
  priority: number;
  created_at: string;
  updated_at: string;
}

export interface RuleCreate {
  name: string;
  pattern: string;
  match_type: MatchType;
  category_id: number;
  is_active: boolean;
  priority: number;
}

export interface RuleUpdate {
  name?: string;
  pattern?: string;
  match_type?: MatchType;
  category_id?: number;
  is_active?: boolean;
  priority?: number;
}

// ── Budgets ───────────────────────────────────────────────────────────────────

export interface Budget {
  id: number;
  category_id: number;
  category: Category;
  amount: string;       // Decimal serialised as string
  spent: string;
  remaining: string;
  percentage: number;
  created_at: string;
  updated_at: string;
}

export interface BudgetCreate {
  category_id: number;
  amount: number;
}

export interface BudgetUpdate {
  amount: number;
}

// ── CSV Presets ───────────────────────────────────────────────────────────────

export interface ImportPreset {
  id: number;
  name: string;
  /** Profile with description_columns already joined to a comma-separated string */
  profile: Record<string, unknown>;
  is_default: boolean;
  created_at: string;
  updated_at: string;
}

// ── Import Jobs ───────────────────────────────────────────────────────────────

export type ImportJobStatus = "pending" | "processing" | "completed" | "failed";

export interface ImportJob {
  id: number;
  filename: string;
  status: ImportJobStatus;
  total_rows: number | null;
  processed_rows: number;
  duplicate_rows: number;
  error_message: string | null;
  csv_profile: Record<string, unknown> | null;
  created_at: string;
  completed_at: string | null;
}

// ── Dashboard ─────────────────────────────────────────────────────────────────

export interface MonthlyStats {
  year: number;
  month: number;
  income: string;
  expenses: string;
  balance: string;
  transaction_count: number;
}

export interface CategoryBreakdown {
  category_id: number | null;
  category_name: string;
  category_color: string;
  total: string;
  transaction_count: number;
  percentage: number;
}

export interface DashboardResponse {
  current_month: MonthlyStats;
  monthly_history: MonthlyStats[];
  expense_breakdown: CategoryBreakdown[];
  income_breakdown: CategoryBreakdown[];
  uncategorized_count: number;
}
