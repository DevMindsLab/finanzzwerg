import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import toast from "react-hot-toast";
import { Ban, Lock, Pencil, X } from "lucide-react";
import { apiError } from "@/api/client";
import { pauseToken, resumeToken, updateToken } from "@/api/tokens";
import type { ApiToken } from "@/types";
import { TIERS, tierOf, tokenState, type Tier, type TierId, type TokenState } from "@/lib/agents";
import { cn, formatDate, formatDateTime } from "@/lib/utils";
import Badge from "@/components/ui/Badge";
import Button from "@/components/ui/Button";
import Switch from "@/components/ui/Switch";
import LimitsForm from "./LimitsForm";
import ScopeChips from "./ScopeChips";
import { replaceTokenInCache } from "./tokenCache";

const stateBadge: Record<TokenState, "success" | "default" | "warning" | "info"> = {
  active: "success",
  paused: "info",
  revoked: "default",
  expired: "warning",
};

const textButtonClass =
  "inline-flex items-center gap-1.5 text-xs font-medium text-slate-500 hover:text-rose-600 dark:text-slate-400 dark:hover:text-rose-400 disabled:opacity-50 disabled:cursor-not-allowed transition-colors";

const nameInputClass = cn(
  "w-full max-w-xs rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-base font-semibold text-slate-900",
  "dark:bg-slate-700 dark:border-slate-600 dark:text-white",
  "focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500",
);

/**
 * One agent: its token with state, tier, scopes, limits, pause switch and revoke.
 * Every action sends only its own field; unsaved limits never travel with it.
 */
export default function TokenCard({ token, onRevoke }: { token: ApiToken; onRevoke: (token: ApiToken) => void }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const state = tokenState(token);
  const revoked = state === "revoked";
  // The server's answer to a failed action of this card, shown on the card until the next action.
  // The source tells which control the answer belongs to.
  const [cardError, setCardError] = useState<{ message: string; source: "name" | "tier" | "pause" } | null>(null);
  // Why the tier selector refused an option; read out by the status region below it.
  const [tierNotice, setTierNotice] = useState<string | null>(null);
  const tierGroupRef = useRef<HTMLDivElement>(null);
  const tierOptionRefs = useRef<Partial<Record<TierId, HTMLButtonElement | null>>>({});

  // ── Name ───────────────────────────────────────────────────────────────────
  const [editingName, setEditingName] = useState(false);
  const [nameDraft, setNameDraft] = useState(token.name);
  const nameMutation = useMutation({
    mutationFn: (name: string) => updateToken(token.id, { name }),
    onSuccess: (updated) => {
      replaceTokenInCache(qc, updated);
      setEditingName(false);
      setCardError(null);
      toast.success(t("agents.name_saved"));
    },
    onError: (err) => setCardError({ message: apiError(err).message, source: "name" }),
  });

  const submitName = (e: React.FormEvent) => {
    e.preventDefault();
    const name = nameDraft.trim();
    if (name === "" || name === token.name) {
      setEditingName(false);
      return;
    }
    nameMutation.mutate(name);
  };

  // ── Tier ───────────────────────────────────────────────────────────────────
  const tier = tierOf(token.scopes);
  const tierMutation = useMutation({
    mutationFn: (scopes: string[]) => updateToken(token.id, { scopes }),
    onSuccess: (updated) => {
      replaceTokenInCache(qc, updated);
      setCardError(null);
      toast.success(t("agents.tier_saved", { tier: t(tierOf(updated.scopes)?.labelKey ?? "agents.level_custom") }));
    },
    // The server's own text, e.g. that it cannot grant the scopes yet.
    onError: (err) => setCardError({ message: apiError(err).message, source: "tier" }),
  });

  // ── Pause ──────────────────────────────────────────────────────────────────
  const paused = token.paused_at !== null;
  const pauseMutation = useMutation({
    mutationFn: () => (paused ? resumeToken(token.id) : pauseToken(token.id)),
    onSuccess: (updated) => {
      replaceTokenInCache(qc, updated);
      setCardError(null);
      toast.success(updated.paused_at ? t("agents.paused") : t("agents.resumed"));
    },
    onError: (err) => setCardError({ message: apiError(err).message, source: "pause" }),
  });

  const busy = nameMutation.isPending || tierMutation.isPending || pauseMutation.isPending;
  const tierLocked = revoked || tierMutation.isPending;
  const tierFailed = cardError?.source === "tier";
  // The option a Tab reaches: the one being written while a write runs, else the active one, else the
  // first when the scopes match no tier. The focus is only ever on this option, never on one with tabindex -1.
  const tabStopId: TierId = (tierMutation.isPending ? tierOf(tierMutation.variables ?? [])?.id : undefined) ?? tier?.id ?? TIERS[0].id;
  const descId = `tier-desc-${token.id}`;
  const errorId = `card-error-${token.id}`;

  // After a failed write the option that was not chosen still has the focus: back onto the tab stop.
  const tierFailures = tierMutation.failureCount;
  useEffect(() => {
    if (tierFailures === 0) return;
    const stop = tierOptionRefs.current[tabStopId];
    if (stop && tierGroupRef.current?.contains(document.activeElement)) stop.focus();
  }, [tierFailures, tabStopId]);

  /** Why an option cannot be chosen, or null when there is nothing to say (a write is running, or it is the active option). */
  const tierRefusal = (candidate: Tier): string | null => {
    if (revoked) return t("agents.tier_revoked_notice");
    if (!candidate.unlocked) return t("agents.tier_locked_notice", { tier: t(candidate.labelKey) });
    return null;
  };

  /**
   * Changing the tier is a write; the active option and the ones the server cannot grant are left alone.
   * Returns whether a write started. A refused option is announced, and a click on it must not leave
   * the focus on an option that is not the tab stop.
   */
  const chooseTier = (candidate: Tier): boolean => {
    if (!tierLocked && candidate.unlocked && candidate.id !== tier?.id) {
      setTierNotice(null);
      tierMutation.mutate(candidate.scopes);
      return true;
    }
    const reason = tierRefusal(candidate);
    if (reason) setTierNotice(reason);
    const stop = tierOptionRefs.current[tabStopId];
    if (stop && tierGroupRef.current?.contains(document.activeElement) && document.activeElement !== stop) stop.focus();
    return false;
  };

  /** The keys of a radio group: the arrows move to the neighbouring option (wrapping around) and select it. */
  const onTierKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>, index: number) => {
    let target: number;
    switch (event.key) {
      case "ArrowRight":
      case "ArrowDown":
        target = (index + 1) % TIERS.length;
        break;
      case "ArrowLeft":
      case "ArrowUp":
        target = (index - 1 + TIERS.length) % TIERS.length;
        break;
      case "Home":
        target = 0;
        break;
      case "End":
        target = TIERS.length - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    const option = TIERS[target];
    // The focus follows only an option that is really chosen.
    if (chooseTier(option)) tierOptionRefs.current[option.id]?.focus();
  };

  return (
    <article className="card p-5 space-y-5">
      {/* Header: name, prefix, dates, state, pause, revoke. The name block keeps its minimum width; the controls wrap below it otherwise. */}
      <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="min-w-56 flex-1">
          {editingName ? (
            <form onSubmit={submitName} className="flex flex-wrap items-center gap-2">
              <input
                value={nameDraft}
                onChange={(e) => setNameDraft(e.target.value)}
                maxLength={100}
                autoFocus
                required
                aria-label={t("agents.label_name")}
                className={nameInputClass}
              />
              <Button type="submit" size="sm" variant="secondary" loading={nameMutation.isPending} disabled={nameDraft.trim() === ""}>
                {t("common.save")}
              </Button>
              <Button type="button" size="sm" variant="ghost" onClick={() => { setNameDraft(token.name); setEditingName(false); }} disabled={nameMutation.isPending}>
                {t("common.cancel")}
              </Button>
            </form>
          ) : (
            <div className="flex items-center gap-1.5">
              <h3 title={token.name} className="text-base font-semibold text-slate-900 dark:text-white truncate">{token.name}</h3>
              {!revoked && (
                <button
                  type="button"
                  onClick={() => { setNameDraft(token.name); setEditingName(true); }}
                  title={t("agents.rename")}
                  aria-label={t("agents.rename")}
                  className="p-1 rounded-md text-slate-500 hover:text-brand-600 dark:text-slate-400 dark:hover:text-brand-200 hover:bg-slate-100 dark:hover:bg-slate-700 transition-colors"
                >
                  <Pencil className="w-3.5 h-3.5" aria-hidden="true" />
                </button>
              )}
            </div>
          )}
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500 dark:text-slate-400">
            <code className="bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-300 px-1.5 py-0.5 rounded">{token.prefix}</code>
            <span>
              {t("agents.created")}: {formatDate(token.created_at)}
            </span>
            <span>
              {t("agents.last_active")}: {token.last_used_at ? formatDateTime(token.last_used_at) : t("agents.never")}
            </span>
            <span>
              {t("agents.expires")}: {token.expires_at ? formatDate(token.expires_at) : t("agents.never")}
            </span>
          </div>
        </div>

        <div className="ml-auto flex flex-wrap items-center gap-x-4 gap-y-2">
          <Badge variant={stateBadge[state]}>{t(`agents.status_${state}`)}</Badge>
          <div className="flex items-center gap-2">
            <Switch
              checked={paused}
              onChange={() => pauseMutation.mutate()}
              disabled={revoked || pauseMutation.isPending}
              label={t("agents.pause_label")}
            />
            <span className="text-sm text-slate-600 dark:text-slate-300">{t("agents.pause_label")}</span>
          </div>
          {!revoked && (
            <button type="button" onClick={() => onRevoke(token)} disabled={busy} className={textButtonClass}>
              <Ban className="w-3.5 h-3.5" />
              {t("agents.revoke")}
            </button>
          )}
        </div>
      </div>

      {/* Tier + scopes: a radio group with roving tabindex, so exactly one option is a tab stop and the arrows move between them. */}
      <div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-sm font-medium text-slate-700 dark:text-slate-300">{t("agents.label_level")}</span>
          {tier === null && <Badge variant="warning">{t("agents.level_custom")}</Badge>}
        </div>
        <div
          ref={tierGroupRef}
          role="radiogroup"
          aria-label={t("agents.label_level")}
          aria-describedby={tierFailed ? `${descId} ${errorId}` : descId}
          aria-invalid={tierFailed || undefined}
          className="mt-2 grid grid-cols-3 overflow-hidden rounded-lg border border-slate-300 dark:border-slate-600 divide-x divide-slate-300 dark:divide-slate-600 bg-white dark:bg-slate-800"
        >
          {TIERS.map((candidate, index) => {
            const active = tier?.id === candidate.id;
            // Not the disabled attribute: the active option must stay focusable, and a request in flight must not drop the focus.
            const unavailable = !candidate.unlocked || tierLocked;
            return (
              <button
                key={candidate.id}
                ref={(element) => { tierOptionRefs.current[candidate.id] = element; }}
                type="button"
                role="radio"
                aria-checked={active}
                aria-disabled={unavailable || undefined}
                tabIndex={candidate.id === tabStopId ? 0 : -1}
                onClick={() => chooseTier(candidate)}
                onKeyDown={(event) => onTierKeyDown(event, index)}
                title={!candidate.unlocked ? t("agents.level_locked") : undefined}
                className={cn(
                  "min-w-0 px-3 py-2 text-left text-sm transition-colors aria-disabled:cursor-not-allowed",
                  active
                    ? "bg-brand-50 dark:bg-brand-900/40 text-brand-700 dark:text-brand-200"
                    : // Not dimmed: a locked option keeps its contrast, the lock, the not-allowed cursor and aria-disabled say that it is locked.
                      "text-slate-700 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-700/50 aria-disabled:hover:bg-transparent dark:aria-disabled:hover:bg-transparent",
                )}
              >
                <span className="block font-medium">{t(candidate.labelKey)}</span>
                {!candidate.unlocked && (
                  <span className="flex items-center gap-1 text-xs font-normal text-amber-700 dark:text-amber-400">
                    <Lock className="w-3 h-3 shrink-0" aria-hidden="true" />
                    {t("agents.level_locked")}
                  </span>
                )}
              </button>
            );
          })}
        </div>
        {/* Custom scopes get a neutral text: the description of a level would promise the wrong thing. */}
        <p id={descId} className="mt-1.5 text-xs text-slate-500 dark:text-slate-400">
          {t(tier === null ? "agents.level_custom_desc" : `${tier.labelKey}_desc`)}
        </p>
        {/* Says why an option was refused. The option itself shows the reason to those who see it. */}
        <p role="status" className="sr-only">{tierNotice}</p>
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
          <span>{t("agents.label_scopes")}:</span>
          <ScopeChips scopes={token.scopes} />
        </div>
      </div>

      {/* Limits */}
      <LimitsForm token={token} disabled={revoked || tierMutation.isPending} />

      {cardError && (
        <div
          id={errorId}
          role="alert"
          className="flex items-start justify-between gap-3 text-sm text-rose-700 dark:text-rose-400 bg-rose-50 dark:bg-rose-950 border border-rose-200 dark:border-rose-800 rounded-lg px-3 py-2"
        >
          <p className="min-w-0">{cardError.message}</p>
          <button type="button" onClick={() => setCardError(null)} aria-label={t("common.close")} className="shrink-0 p-0.5 rounded hover:bg-rose-100 dark:hover:bg-rose-900 transition-colors">
            <X className="w-4 h-4" aria-hidden="true" />
          </button>
        </div>
      )}
    </article>
  );
}
