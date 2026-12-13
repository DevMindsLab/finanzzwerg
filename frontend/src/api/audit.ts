import client from "./client";
import type {
  AuditEntry,
  AuditEntryResponse,
  AuditListParams,
  UndoResult,
} from "@/types";

/** The entry as the page reads it: a server that does not send the undo flags yet leaves both false. */
const withUndoFlags = (entry: AuditEntryResponse): AuditEntry => ({
  ...entry,
  undone: entry.undone === true,
  undoable: entry.undoable === true,
});

/** The audit log, newest first. `before_id` pages backwards from the last id of the previous page. */
export const listAudit = async (params: AuditListParams = {}): Promise<AuditEntry[]> => {
  const { data } = await client.get<AuditEntryResponse[]>("/audit/", { params });
  return data.map(withUndoFlags);
};

/** Undoes the whole agent request the entry belongs to. */
export const undoEntry = async (id: number): Promise<UndoResult> => {
  const { data } = await client.post<UndoResult>(`/audit/${id}/undo`);
  return data;
};

/** Undoes every agent request from that entry on, newest first. */
export const undoSince = async (auditId: number): Promise<UndoResult> => {
  const { data } = await client.post<UndoResult>("/audit/undo-since", { audit_id: auditId });
  return data;
};
