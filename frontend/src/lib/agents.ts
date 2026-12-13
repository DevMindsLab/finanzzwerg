import type { ApiToken, TokenLimits } from "@/types";
import { normalizeAmount } from "@/lib/amount";

// ── Autonomy tiers ───────────────────────────────────────────────────────────

export type TierId = "read" | "propose" | "act";

export interface Tier {
  id: TierId;
  labelKey: string;
  scopes: string[];
  /** Selectable. A server that cannot grant the scopes yet answers 422 with its own message, which the page shows. */
  unlocked: boolean;
}

export const TIERS: Tier[] = [
  { id: "read", labelKey: "agents.level_read", scopes: ["read"], unlocked: true },
  // There is no propose scope on the server yet: the tier is shown as not unlocked.
  { id: "propose", labelKey: "agents.level_propose", scopes: ["read", "propose"], unlocked: false },
  {
    id: "act",
    labelKey: "agents.level_act",
    scopes: ["read", "write:transactions", "write:rules", "write:categories", "write:budgets", "write:imports"],
    unlocked: true,
  },
];

const scopeKey = (scopes: string[]) => [...scopes].sort().join(" ");

/** The tier whose scope set matches exactly; null for any other set of scopes. */
export function tierOf(scopes: string[]): Tier | null {
  const key = scopeKey(scopes);
  return TIERS.find((tier) => scopeKey(tier.scopes) === key) ?? null;
}

// ── State ────────────────────────────────────────────────────────────────────

export type TokenState = "active" | "paused" | "revoked" | "expired";

/** Revoked beats paused, paused beats expired: a paused token stays paused after it ran out. */
export function tokenState(token: ApiToken, now: number = Date.now()): TokenState {
  if (token.revoked_at) return "revoked";
  if (token.paused_at) return "paused";
  if (token.expires_at && new Date(token.expires_at).getTime() < now) return "expired";
  return "active";
}

// ── Limits ───────────────────────────────────────────────────────────────────

export const NUMERIC_LIMIT_KEYS = [
  "max_bulk",
  "budget_max_change_pct",
  "budget_max_change_abs",
  "daily_writes",
] as const;
export type NumericLimitKey = (typeof NUMERIC_LIMIT_KEYS)[number];

/** default: not stored · none: stored null · custom: a stored value */
export type LimitMode = "default" | "none" | "custom";

export interface NumericLimitDraft {
  mode: LimitMode;
  /** The custom value as typed. */
  value: string;
}

export interface LimitsDraft {
  max_bulk: NumericLimitDraft;
  budget_max_change_pct: NumericLimitDraft;
  budget_max_change_abs: NumericLimitDraft;
  daily_writes: NumericLimitDraft;
  /** Whether deletes are allowed. The default is no. */
  allow_delete: boolean;
}

/** A custom value in the form the API takes: an integer for the counts, a number for the percentage, a decimal string with two places for the amount. */
export type LimitValue = number | string;

/** The most the server accepts for the percentage. */
export const PCT_CAP = 1_000_000;

export type ParsedLimit = { ok: true; value: LimitValue } | { ok: false; errorKey: string };

const numericDraft = (stored: TokenLimits | null, key: NumericLimitKey): NumericLimitDraft => {
  const value = stored?.[key];
  if (value === undefined) return { mode: "default", value: "" };
  if (value === null) return { mode: "none", value: "" };
  return { mode: "custom", value: String(value) };
};

/** The form state that shows the stored overrides as they are. */
export function limitsDraftFrom(stored: TokenLimits | null): LimitsDraft {
  return {
    max_bulk: numericDraft(stored, "max_bulk"),
    budget_max_change_pct: numericDraft(stored, "budget_max_change_pct"),
    budget_max_change_abs: numericDraft(stored, "budget_max_change_abs"),
    daily_writes: numericDraft(stored, "daily_writes"),
    // A stored null removes the limit, so deletes are allowed there as well.
    allow_delete: stored?.allow_delete === true || stored?.allow_delete === null,
  };
}

export function parseLimitValue(key: NumericLimitKey, raw: string): ParsedLimit {
  const trimmed = raw.trim();
  if (key === "max_bulk" || key === "daily_writes") {
    if (!/^\d+$/.test(trimmed)) return { ok: false, errorKey: "agents.limit_invalid_count" };
    const value = Number(trimmed);
    if (!Number.isSafeInteger(value)) return { ok: false, errorKey: "agents.limit_invalid_count" };
    if (key === "max_bulk" && value < 1) return { ok: false, errorKey: "agents.limit_min_one" };
    return { ok: true, value };
  }
  // The amount fields take the same input as the transaction amount: comma or dot.
  if (trimmed.startsWith("-")) return { ok: false, errorKey: "agents.limit_negative" };
  const normalised = normalizeAmount(trimmed);
  if (normalised === null) return { ok: false, errorKey: "agents.limit_invalid_amount" };
  if (key === "budget_max_change_pct") {
    const value = Number(normalised);
    if (value > PCT_CAP) return { ok: false, errorKey: "agents.limit_max_pct" };
    return { ok: true, value };
  }
  // Two places from the digits themselves: through a float, a very large amount would lose them.
  const [whole, fraction = ""] = normalised.split(".");
  return { ok: true, value: `${whole.replace(/^0+(?=\d)/, "")}.${fraction.padEnd(2, "0")}` };
}

/** The first problem of the custom values, as a message key; null when every custom value is sound. */
export function draftError(draft: LimitsDraft): string | null {
  for (const key of NUMERIC_LIMIT_KEYS) {
    const field = draft[key];
    if (field.mode !== "custom") continue;
    const parsed = parseLimitValue(key, field.value);
    if (!parsed.ok) return parsed.errorKey;
  }
  return null;
}

/**
 * The complete overrides object for PATCH /tokens/:id, as the contract wants it:
 * default keys omitted, null for no limit, the value for custom; null when
 * nothing is overridden, which resets every limit to the default. A custom
 * value that does not parse is left out (the form refuses to save such a draft).
 */
export function overridesOf(draft: LimitsDraft): TokenLimits | null {
  const out: TokenLimits = {};
  for (const key of NUMERIC_LIMIT_KEYS) {
    const field = draft[key];
    if (field.mode === "none") out[key] = null;
    if (field.mode === "custom") {
      const parsed = parseLimitValue(key, field.value);
      if (parsed.ok) {
        if (key === "budget_max_change_abs") out.budget_max_change_abs = String(parsed.value);
        else if (key === "budget_max_change_pct") out.budget_max_change_pct = Number(parsed.value);
        else out[key] = Number(parsed.value);
      }
    }
  }
  if (draft.allow_delete) out.allow_delete = true;
  return Object.keys(out).length > 0 ? out : null;
}

/**
 * The stored overrides in the form's own terms, so both sides compare equal
 * when they mean the same: a stored allow_delete of null removes the limit
 * (deletes allowed, which the form shows as on) and false is the default,
 * which the form never sends.
 */
function storedOverrides(stored: TokenLimits | null): TokenLimits {
  const out: TokenLimits = {};
  if (!stored) return out;
  for (const key of Object.keys(stored) as (keyof TokenLimits)[]) {
    if (stored[key] !== undefined) (out as Record<string, unknown>)[key] = stored[key];
  }
  if (out.allow_delete === null) out.allow_delete = true;
  if (out.allow_delete === false) delete out.allow_delete;
  return out;
}

const stable = (value: TokenLimits | null): string =>
  JSON.stringify(value, Object.keys(value ?? {}).sort());

/** Whether saving would change the stored overrides; an unparsable custom value counts as a change. */
export function isLimitsDirty(draft: LimitsDraft, stored: TokenLimits | null): boolean {
  if (draftError(draft) !== null) return true;
  // No stored override and no drafted one are the same state, whatever their shape.
  const storedSide = storedOverrides(stored);
  const normalised = Object.keys(storedSide).length === 0 ? null : storedSide;
  return stable(overridesOf(draft)) !== stable(normalised);
}
