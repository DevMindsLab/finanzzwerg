import { useMemo, useRef, useState } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import toast from "react-hot-toast";
import type { TFunction } from "i18next";
import { Activity, AlertCircle, Undo2 } from "lucide-react";
import { apiError } from "@/api/client";
import { listAudit, undoEntry, undoSince } from "@/api/audit";
import { categoriesApi } from "@/api/categories";
import type { ApiToken, AuditEntry } from "@/types";
import { IMPORTANT_FIELDS, countActions, fieldChanges, groupAuditEntries, type AuditGroup } from "@/lib/audit";
import { cn, formatCurrency, formatDateTime } from "@/lib/utils";
import Badge from "@/components/ui/Badge";
import Button from "@/components/ui/Button";
import Modal from "@/components/ui/Modal";
import Select from "@/components/ui/Select";

const PAGE_SIZE = 100;
/** At most this many less important fields are listed next to the important ones. */
const MAX_OTHER_FIELDS = 2;

/** What the open dialog is about: one entry (which undoes its whole request) or everything from a group on. */
type UndoDialog =
  | { kind: "entry"; group: AuditGroup; entry: AuditEntry }
  | {
      kind: "since";
      group: AuditGroup;
      /** Changes loaded down to this group; only meaningful while no agent filter narrows the list. */
      count: number;
      more: boolean;
      /** The list was filtered by agent when the dialog opened: the undo still covers every agent, so the count of the filtered list is not shown. */
      filtered: boolean;
    };

/** The undo errors by code; anything else shows the server's detail. A coded error is final for this dialog: retrying cannot change the answer. */
function undoError(t: TFunction, code: string | undefined, message: string): { text: string; detail?: string; final: boolean } {
  switch (code) {
    case "not_undoable":
      return { text: t("agents.activity.undo_error_not_undoable"), final: true };
    case "already_undone":
      return { text: t("agents.activity.undo_error_already_undone"), final: true };
    case "undo_conflict":
      // The server's detail names the entry that is in the way.
      return { text: t("agents.activity.undo_error_conflict"), detail: message, final: true };
    default:
      return { text: message, final: false };
  }
}

const actionKey = (action: string) => `agents.activity.action_${action.replace(".", "_")}`;
const fieldKey = (field: string) => `agents.activity.field_${field}`;

/** The resource of a row: "#42", with its type in front when the action does not name it already. */
function resourceLabel(t: TFunction, entry: AuditEntry): string {
  const id = entry.resource_id === null ? "" : `#${entry.resource_id}`;
  if (entry.action.startsWith(`${entry.resource_type}.`)) return id;
  const type = t(`agents.activity.resource_${entry.resource_type}`, { defaultValue: entry.resource_type });
  return id === "" ? type : `${type} ${id}`;
}

export default function ActivityLog({ tokens }: { tokens: ApiToken[] }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  // "" means every agent; otherwise the token id.
  const [filter, setFilter] = useState("");

  const query = useInfiniteQuery({
    queryKey: ["audit", "agent", filter],
    queryFn: ({ pageParam }) =>
      listAudit({
        actor: "agent",
        limit: PAGE_SIZE,
        api_token_id: filter === "" ? undefined : Number(filter),
        before_id: pageParam ?? undefined,
      }),
    initialPageParam: null as number | null,
    // The next page starts below the oldest entry of this one; a short page was the last.
    getNextPageParam: (lastPage) => (lastPage.length === PAGE_SIZE ? lastPage[lastPage.length - 1].id : null),
  });

  const entries: AuditEntry[] = useMemo(() => (query.data ? query.data.pages.flat() : []), [query.data]);
  // Pages are consecutive, so the groups of a request that spans two pages are joined here too.
  const groups = useMemo(() => groupAuditEntries(entries), [entries]);

  // Names of categories and agents for the summaries; a deleted category shows as its number.
  const { data: categories = [] } = useQuery({ queryKey: ["categories"], queryFn: categoriesApi.list });
  const categoryNames = useMemo(() => new Map(categories.map((c) => [c.id, c.name])), [categories]);
  const tokenNames = useMemo(() => new Map(tokens.map((token) => [token.id, token])), [tokens]);

  const [dialog, setDialog] = useState<UndoDialog | null>(null);
  const [dialogError, setDialogError] = useState<{ text: string; detail?: string; final: boolean } | null>(null);
  // Whether the last undo went through: the dialog then returns the focus to the heading of the log
  // instead of to the undo button, which the undone entry no longer has.
  const [undoDone, setUndoDone] = useState(false);
  const headingRef = useRef<HTMLHeadingElement>(null);

  const undoMutation = useMutation({
    // Undoing any entry of a group undoes the whole group; everything-from-here goes with the newest entry's id.
    mutationFn: (target: UndoDialog) =>
      target.kind === "entry" ? undoEntry(target.entry.id) : undoSince(target.group.newestId),
    onSuccess: (result) => {
      qc.invalidateQueries({ queryKey: ["audit"] });
      qc.invalidateQueries({ queryKey: ["tokens"] });
      toast.success(t("agents.activity.undo_done", { undone: result.undone, skipped: result.skipped }));
      setUndoDone(true);
      setDialog(null);
      setDialogError(null);
    },
    onError: (err) => {
      const { code, message } = apiError(err);
      // The flags of the log are stale when the server says so: the refetch shows what is undone now.
      if (code === "already_undone" || code === "undo_conflict") qc.invalidateQueries({ queryKey: ["audit"] });
      setDialogError(undoError(t, code, message));
    },
  });

  const openDialog = (target: UndoDialog) => {
    setDialogError(null);
    setUndoDone(false);
    setDialog(target);
  };
  const closeDialog = () => {
    if (undoMutation.isPending) return;
    setDialog(null);
    setDialogError(null);
  };

  const formatValue = (field: string, value: unknown): string => {
    if (value === null || value === undefined) return "–";
    if (field === "category_id") return typeof value === "number" ? (categoryNames.get(value) ?? `#${value}`) : String(value);
    if (field === "status") return t(`transactions.status_${String(value)}`, { defaultValue: String(value) });
    if (field === "match_type") return t(`rules.match_${String(value)}`, { defaultValue: String(value) });
    if (field === "amount") return formatCurrency(String(value));
    if (typeof value === "boolean") return value ? t("agents.activity.value_yes") : t("agents.activity.value_no");
    if (Array.isArray(value)) return value.map(String).join(", ");
    if (typeof value === "object") {
      const json = JSON.stringify(value);
      return json.length > 60 ? `${json.slice(0, 57)}…` : json;
    }
    return String(value);
  };

  /** The change of one row in short: the important fields, then up to two more. The action label says whether it was created or removed. */
  const changeParts = (entry: AuditEntry): string[] => {
    const changes = fieldChanges(entry);
    const important = changes.filter((c) => (IMPORTANT_FIELDS as readonly string[]).includes(c.field));
    const others = changes.filter((c) => !(IMPORTANT_FIELDS as readonly string[]).includes(c.field)).slice(0, MAX_OTHER_FIELDS);
    const parts: string[] = [];
    for (const change of [...important, ...others]) {
      const label = t(fieldKey(change.field), { defaultValue: change.field });
      if (entry.before === null) parts.push(`${label}: ${formatValue(change.field, change.after)}`);
      else if (entry.after === null) parts.push(`${label}: ${formatValue(change.field, change.before)}`);
      else parts.push(`${label}: ${formatValue(change.field, change.before)} → ${formatValue(change.field, change.after)}`);
    }
    return parts;
  };

  const agentName = (group: AuditGroup): string => {
    const id = group.entries[0].api_token_id;
    const token = id === null ? undefined : tokenNames.get(id);
    return token?.name ?? t("agents.activity.unknown_agent");
  };

  /** The newest entry of a group decides whether undoing from here can start. */
  const canUndoFrom = (group: AuditGroup): boolean => {
    const newest = group.entries[0];
    return newest.undoable && !newest.undone;
  };

  const isUndone = (entry: AuditEntry) => entry.undone;

  const filterOptions = [
    { value: "", label: t("agents.activity.filter_all") },
    ...tokens.map((token) => ({ value: String(token.id), label: token.name })),
  ];

  return (
    <section className="space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          {/* tabIndex -1: the focus lands here after an undo, when the button that opened the dialog is gone. */}
          <h2 ref={headingRef} tabIndex={-1} className="w-fit rounded-md text-lg font-semibold text-slate-900 dark:text-white">{t("agents.activity.title")}</h2>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-0.5">{t("agents.activity.intro")}</p>
        </div>
        <div className="w-full sm:w-64">
          <Select
            label={t("agents.activity.filter_agent")}
            options={filterOptions}
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
        </div>
      </div>

      <div className="card overflow-hidden">
        {query.isLoading ? (
          <div className="flex items-center justify-center h-40">
            <div aria-hidden="true" className="animate-spin w-7 h-7 border-2 border-brand-600 border-t-transparent rounded-full" />
            <span role="status" className="sr-only">{t("agents.loading")}</span>
          </div>
        ) : query.isError ? (
          <div className="flex flex-col items-center justify-center gap-3 h-40 text-rose-600 dark:text-rose-400 p-6">
            <div className="flex items-center gap-3">
              <AlertCircle className="w-5 h-5 shrink-0" />
              <p role="alert">{t("agents.activity.load_error")}</p>
            </div>
            <Button variant="secondary" size="sm" onClick={() => query.refetch()}>
              {t("agents.activity.retry")}
            </Button>
          </div>
        ) : groups.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-40 gap-2">
            <Activity className="w-10 h-10 text-slate-400 opacity-40" aria-hidden="true" />
            <p className="text-sm text-slate-500 dark:text-slate-400">{filter === "" ? t("agents.activity.empty") : t("agents.activity.empty_filtered", { name: tokenNames.get(Number(filter))?.name ?? "" })}</p>
            <p className="text-xs text-slate-500 dark:text-slate-400">{t("agents.activity.empty_hint")}</p>
          </div>
        ) : (
          <ul className="divide-y divide-slate-100 dark:divide-slate-700/60">
            {groups.map((group) => {
              const allUndone = group.entries.every(isUndone);
              const counts = countActions(group.entries);
              return (
                <li key={group.newestId} className="px-4 py-4 sm:px-6">
                  {/* Header: what happened and the undo button. The badges wrap inside the left block, so the button stays on the right at every length. */}
                  <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
                    <div className="flex min-w-[16rem] flex-1 flex-wrap items-center gap-x-3 gap-y-1.5 text-sm">
                      <span className="font-medium text-slate-800 dark:text-slate-100">{formatDateTime(group.createdAt)}</span>
                      <span className="text-slate-500 dark:text-slate-400">{agentName(group)}</span>
                      <span className="text-slate-500 dark:text-slate-400">
                        · {t("agents.activity.changes", { count: group.entries.length })}
                      </span>
                      {counts.map(({ action, count }) => (
                        <Badge key={action} variant="info">
                          {t(actionKey(action), { defaultValue: action })}
                          {count > 1 ? ` × ${count}` : ""}
                        </Badge>
                      ))}
                      {allUndone && <Badge variant="default">{t("agents.activity.undone_badge")}</Badge>}
                    </div>
                    <Button
                      size="sm"
                      variant="secondary"
                      className="ml-auto shrink-0"
                      icon={<Undo2 className="w-3.5 h-3.5" />}
                      disabled={!canUndoFrom(group) || undoMutation.isPending}
                      title={
                        canUndoFrom(group)
                          ? undefined
                          : group.entries[0].undone
                            ? t("agents.activity.undo_error_already_undone")
                            : t("agents.activity.undo_disabled_hint")
                      }
                      onClick={() =>
                        openDialog({
                          kind: "since",
                          group,
                          count: entries.filter((entry) => entry.id <= group.newestId).length,
                          more: Boolean(query.hasNextPage),
                          filtered: filter !== "",
                        })
                      }
                    >
                      {t("agents.activity.undo_all")}
                    </Button>
                  </div>

                  <ul className="mt-3 space-y-1">
                    {group.entries.map((entry) => {
                      const parts = changeParts(entry);
                      // An undone row is not dimmed: its texts keep full contrast; the badge and the strike-through say that it is undone.
                      return (
                        <li
                          key={entry.id}
                          className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-lg px-3 py-2 bg-slate-50 dark:bg-slate-900/40"
                        >
                          <div className="min-w-0 flex-1 text-sm">
                            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                              <span className={cn("font-medium text-slate-700 dark:text-slate-200", entry.undone && "line-through")}>
                                {t(actionKey(entry.action), { defaultValue: entry.action })}
                              </span>
                              <span className={cn("font-mono text-xs text-slate-500 dark:text-slate-400", entry.undone && "line-through")}>{resourceLabel(t, entry)}</span>
                              {entry.undone && (
                                <Badge variant="default">
                                  <Undo2 className="w-3 h-3" />
                                  {t("agents.activity.undone_badge")}
                                </Badge>
                              )}
                            </div>
                            {parts.length > 0 && (
                              <div className="mt-0.5 flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-slate-500 dark:text-slate-400">
                                {parts.map((part, index) => (
                                  <span key={index}>{part}</span>
                                ))}
                              </div>
                            )}
                          </div>
                          {entry.undone ? null : (
                            <Button
                              size="sm"
                              variant="ghost"
                              icon={<Undo2 className="w-3.5 h-3.5" />}
                              disabled={!entry.undoable || undoMutation.isPending}
                              title={entry.undoable ? t("agents.activity.undo_hint") : t("agents.activity.undo_disabled_hint")}
                              onClick={() => openDialog({ kind: "entry", group, entry })}
                            >
                              {t("agents.activity.undo")}
                            </Button>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </li>
              );
            })}
          </ul>
        )}
        {query.hasNextPage && (
          <div className="flex justify-center border-t border-slate-100 dark:border-slate-700/60 px-4 py-3 sm:px-6">
            <Button variant="secondary" size="sm" loading={query.isFetchingNextPage} onClick={() => query.fetchNextPage()}>
              {t("agents.activity.load_more")}
            </Button>
          </div>
        )}
      </div>

      <Modal
        isOpen={dialog !== null}
        onClose={closeDialog}
        title={dialog?.kind === "since" ? t("agents.activity.undo_all_title") : t("agents.activity.undo_title")}
        size="sm"
        returnFocusRef={undoDone ? headingRef : undefined}
        footer={
          <>
            <Button variant="secondary" onClick={closeDialog} disabled={undoMutation.isPending}>
              {t("common.cancel")}
            </Button>
            <Button
              variant="danger"
              icon={<Undo2 className="w-4 h-4" />}
              loading={undoMutation.isPending}
              disabled={dialogError?.final === true}
              onClick={() => { if (dialog) undoMutation.mutate(dialog); }}
            >
              {t("agents.activity.undo_confirm")}
            </Button>
          </>
        }
      >
        {dialog && (
          <div className="space-y-3 text-sm">
            {dialog.kind === "entry" ? (
              <p className="text-slate-600 dark:text-slate-400">
                {t("agents.activity.undo_intro", { count: dialog.group.entries.length, time: formatDateTime(dialog.group.createdAt), agent: agentName(dialog.group) })}
              </p>
            ) : (
              <>
                <p className="text-slate-600 dark:text-slate-400">
                  {dialog.filtered
                    ? t("agents.activity.undo_all_intro_filtered", { time: formatDateTime(dialog.group.createdAt), agent: agentName(dialog.group) })
                    : t("agents.activity.undo_all_intro", { count: dialog.count, time: formatDateTime(dialog.group.createdAt), agent: agentName(dialog.group) })}
                </p>
                {dialog.more && (
                  <div className="flex items-start gap-2 text-amber-700 dark:text-amber-400 bg-amber-50 dark:bg-amber-950 border border-amber-200 dark:border-amber-800 rounded-lg px-3 py-2">
                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                    <p>{t("agents.activity.undo_all_more")}</p>
                  </div>
                )}
              </>
            )}
            <p className="text-xs text-slate-500 dark:text-slate-400">{t("agents.activity.undo_note")}</p>
            {dialogError && (
              <div role="alert" className="flex items-start gap-2 text-rose-700 dark:text-rose-400 bg-rose-50 dark:bg-rose-950 border border-rose-200 dark:border-rose-800 rounded-lg px-3 py-2">
                <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                <div className="min-w-0">
                  <p>{dialogError.text}</p>
                  {dialogError.detail && <p className="mt-0.5 text-xs">{dialogError.detail}</p>}
                </div>
              </div>
            )}
          </div>
        )}
      </Modal>
    </section>
  );
}
