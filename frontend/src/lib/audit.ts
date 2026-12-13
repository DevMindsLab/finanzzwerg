import type { AuditEntry } from "@/types";

// ── Groups: the entries of one agent request ─────────────────────────────────

export interface AuditGroup {
  /** The id of the newest entry, the first one in the list. Undo-everything-from-here is sent with it. */
  newestId: number;
  requestId: string | null;
  createdAt: string;
  /** Newest first, as the list came. */
  entries: AuditEntry[];
}

/**
 * Groups consecutive entries (the list is newest first) that share their request
 * id and their created_at. An entry without a request id is its own group.
 */
export function groupAuditEntries(entries: AuditEntry[]): AuditGroup[] {
  const groups: AuditGroup[] = [];
  for (const entry of entries) {
    const last = groups[groups.length - 1];
    if (last && entry.request_id !== null && last.requestId === entry.request_id && last.createdAt === entry.created_at) {
      last.entries.push(entry);
    } else {
      groups.push({ newestId: entry.id, requestId: entry.request_id, createdAt: entry.created_at, entries: [entry] });
    }
  }
  return groups;
}

export interface ActionCount {
  action: string;
  count: number;
}

/** What happened in a group: every action once, with how many entries carry it, in order of first appearance. */
export function countActions(entries: AuditEntry[]): ActionCount[] {
  const counts: ActionCount[] = [];
  for (const entry of entries) {
    const existing = counts.find((c) => c.action === entry.action);
    if (existing) existing.count += 1;
    else counts.push({ action: entry.action, count: 1 });
  }
  return counts;
}

// ── Rows: what one entry changed ────────────────────────────────────────────

/** The fields a change is summarised by, in the order they are shown. */
export const IMPORTANT_FIELDS = ["category_id", "status", "amount", "name"] as const;

/** Restoration internals the summary leaves out. */
export const HIDDEN_FIELDS: ReadonlySet<string> = new Set(["hash", "import_job_id"]);

export interface FieldChange {
  field: string;
  before: unknown;
  after: unknown;
}

/** The fields whose value differs between before and after, the important ones first; a created row lists its new fields, a removed one its old. */
export function fieldChanges(entry: AuditEntry): FieldChange[] {
  const before = entry.before ?? {};
  const after = entry.after ?? {};
  const keys = Array.from(new Set([...Object.keys(before), ...Object.keys(after)])).filter((key) => !HIDDEN_FIELDS.has(key));
  const changed = keys.filter((key) => JSON.stringify(before[key]) !== JSON.stringify(after[key]));
  const rank = (key: string) => {
    const index = (IMPORTANT_FIELDS as readonly string[]).indexOf(key);
    return index === -1 ? IMPORTANT_FIELDS.length : index;
  };
  changed.sort((a, b) => rank(a) - rank(b));
  return changed.map((field) => ({ field, before: before[field] ?? null, after: after[field] ?? null }));
}
