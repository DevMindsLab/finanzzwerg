import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import toast from "react-hot-toast";
import { apiError } from "@/api/client";
import { updateToken } from "@/api/tokens";
import type { ApiToken, TokenLimitKey, TokenLimits } from "@/types";
import {
  NUMERIC_LIMIT_KEYS,
  draftError,
  isLimitsDirty,
  limitsDraftFrom,
  overridesOf,
  parseLimitValue,
  type LimitMode,
  type LimitsDraft,
  type NumericLimitKey,
} from "@/lib/agents";
import { cn, formatCurrency } from "@/lib/utils";
import Button from "@/components/ui/Button";
import Switch from "@/components/ui/Switch";
import { replaceTokenInCache } from "./tokenCache";

const MODES: LimitMode[] = ["default", "none", "custom"];

const radioClass = "text-brand-600 focus:ring-brand-500 disabled:cursor-not-allowed";
const inputClass = cn(
  "w-28 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-sm text-slate-900",
  "dark:bg-slate-700 dark:border-slate-600 dark:text-slate-100",
  "placeholder:text-slate-400 dark:placeholder:text-slate-500",
  "focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500",
  "disabled:bg-slate-50 disabled:text-slate-500 disabled:cursor-not-allowed dark:disabled:bg-slate-800",
);

/**
 * The limits of one token. Every numeric limit is default (not stored), no
 * limit (stored null) or a custom value; deletes are allowed or not. Save sends
 * the complete overrides object, so the server never keeps a stale key.
 */
export default function LimitsForm({ token, disabled }: { token: ApiToken; disabled: boolean }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [draft, setDraft] = useState<LimitsDraft>(() => limitsDraftFrom(token.limits));
  const [error, setError] = useState<string | null>(null);

  // Limits that come back from the server (after a save, or from another
  // session) reset the form; the same limits leave unsaved input alone.
  const storedKey = JSON.stringify(token.limits ?? null);
  useEffect(() => {
    setDraft(limitsDraftFrom(JSON.parse(storedKey)));
    setError(null);
  }, [storedKey]);

  const problem = draftError(draft);
  const dirty = isLimitsDirty(draft, token.limits);

  const saveMutation = useMutation({
    // Never sends anything but the limits: the other actions of the card go through their own requests.
    mutationFn: (limits: TokenLimits | null) => updateToken(token.id, { limits }),
    onSuccess: (updated) => {
      replaceTokenInCache(qc, updated);
      setError(null);
      toast.success(t("agents.limits_saved"));
    },
    onError: (err) => setError(apiError(err).message),
  });
  const saving = saveMutation.isPending;
  const locked = disabled || saving;

  const handleSave = () => {
    if (!dirty || problem !== null || locked) return;
    setError(null);
    saveMutation.mutate(overridesOf(draft));
  };

  const reset = () => {
    setDraft(limitsDraftFrom(token.limits));
    setError(null);
  };

  const setMode = (key: NumericLimitKey, mode: LimitMode) => {
    setError(null);
    setDraft((d) => ({ ...d, [key]: { mode, value: mode === "custom" && d[key].mode !== "custom" ? "" : d[key].value } }));
  };

  const setValue = (key: NumericLimitKey, value: string) => {
    setError(null);
    setDraft((d) => ({ ...d, [key]: { ...d[key], value } }));
  };

  /** A limit value as text: the in-force value of the server or the one a draft would store. */
  const limitText = (key: TokenLimitKey, value: unknown): string => {
    if (key === "allow_delete") return value === false ? t("agents.limit_deletes_refused") : t("agents.limit_deletes_allowed");
    if (value === null || value === undefined) return t("agents.limit_none");
    if (key === "budget_max_change_abs") {
      const num = Number(value);
      return Number.isNaN(num) ? String(value) : formatCurrency(String(value));
    }
    if (key === "budget_max_change_pct") return t("agents.limit_pct", { value: String(value) });
    return String(value);
  };

  /** What the field will be in force with once the draft is saved. */
  const afterSaveText = (key: NumericLimitKey): string => {
    const field = draft[key];
    if (field.mode === "default") return t("agents.mode_default");
    if (field.mode === "none") return t("agents.limit_none");
    const parsed = parseLimitValue(key, field.value);
    return parsed.ok ? limitText(key, parsed.value) : "–";
  };

  /** Whether this field's draft would store something else than what is stored. */
  const fieldChanged = (key: NumericLimitKey): boolean => {
    const stored = token.limits?.[key];
    const field = draft[key];
    if (field.mode === "default") return stored !== undefined;
    if (field.mode === "none") return stored !== null;
    const parsed = parseLimitValue(key, field.value);
    return !parsed.ok || String(parsed.value) !== String(stored);
  };

  return (
    <div className="rounded-lg border border-slate-200 dark:border-slate-700 p-4 space-y-4">
      <div>
        <h4 className="text-sm font-semibold text-slate-800 dark:text-slate-100">{t("agents.limits_title")}</h4>
        <p className="text-xs text-slate-500 dark:text-slate-400">{t("agents.limits_intro")}</p>
      </div>

      <div className="divide-y divide-slate-100 dark:divide-slate-700/60">
        {NUMERIC_LIMIT_KEYS.map((key) => {
          const field = draft[key];
          const parsed = field.mode === "custom" ? parseLimitValue(key, field.value) : null;
          // The texts that belong to this field's controls: what is in force (and will be after saving), and the error of its custom value.
          const noteId = `limit-${key}-${token.id}-note`;
          const errorId = `limit-${key}-${token.id}-error`;
          const invalid = parsed !== null && !parsed.ok;
          return (
            <div key={key} className="py-3 first:pt-0 last:pb-0">
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
                <span className="text-sm font-medium text-slate-700 dark:text-slate-200">{t(`agents.limit_${key}`)}</span>
                <span id={noteId} className="text-xs text-slate-500 dark:text-slate-400">
                  {t("agents.in_force")}: {limitText(key, token.effective_limits?.[key] ?? null)}
                  {fieldChanged(key) && (
                    <>
                      {" "}
                      <span className="text-brand-600 dark:text-brand-200">→ {t("agents.after_save")}: {afterSaveText(key)}</span>
                    </>
                  )}
                </span>
              </div>
              <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1.5">
                {MODES.map((mode) => (
                  <label key={mode} className={cn("inline-flex items-center gap-1.5 text-sm text-slate-600 dark:text-slate-300", locked ? "cursor-not-allowed opacity-60" : "cursor-pointer")}>
                    <input
                      type="radio"
                      name={`limit-${key}-${token.id}`}
                      checked={field.mode === mode}
                      onChange={() => setMode(key, mode)}
                      disabled={locked}
                      aria-describedby={noteId}
                      className={radioClass}
                    />
                    {t(`agents.mode_${mode}`)}
                  </label>
                ))}
                {field.mode === "custom" && (
                  <input
                    type="text"
                    value={field.value}
                    onChange={(e) => setValue(key, e.target.value)}
                    disabled={locked}
                    inputMode={key === "max_bulk" || key === "daily_writes" ? "numeric" : "decimal"}
                    placeholder={t(`agents.limit_${key}_placeholder`)}
                    aria-label={t(`agents.limit_${key}`)}
                    aria-invalid={invalid}
                    aria-describedby={invalid ? `${noteId} ${errorId}` : noteId}
                    className={cn(inputClass, invalid && "border-rose-400 focus:border-rose-400 focus:ring-rose-400")}
                  />
                )}
              </div>
              {invalid && (
                <p id={errorId} className="mt-1 text-xs text-rose-600 dark:text-rose-400">{t(parsed.errorKey)}</p>
              )}
            </div>
          );
        })}

        <div className="flex flex-wrap items-center justify-between gap-3 pt-3">
          <div>
            <span className="text-sm font-medium text-slate-700 dark:text-slate-200">{t("agents.limit_allow_delete")}</span>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              {t("agents.in_force")}: {limitText("allow_delete", token.effective_limits?.allow_delete ?? null)}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Switch
              checked={draft.allow_delete}
              onChange={(allowed) => {
                setError(null);
                setDraft((d) => ({ ...d, allow_delete: allowed }));
              }}
              disabled={locked}
              label={t("agents.limit_allow_delete")}
            />
            <span className="text-sm text-slate-600 dark:text-slate-300">
              {draft.allow_delete ? t("agents.limit_allow_delete_yes") : t("agents.limit_allow_delete_no")}
            </span>
          </div>
        </div>
      </div>

      {error && (
        <p role="alert" className="text-sm text-rose-700 dark:text-rose-400 bg-rose-50 dark:bg-rose-950 border border-rose-200 dark:border-rose-800 rounded-lg px-3 py-2">
          {error}
        </p>
      )}

      {(dirty || saving) && (
        <div className="flex items-center justify-between gap-2">
          <p role="status" className="text-xs text-slate-500 dark:text-slate-400">{t("agents.limits_unsaved")}</p>
          <div className="flex gap-2">
            <Button variant="ghost" size="sm" onClick={reset} disabled={locked}>
              {t("agents.limits_reset")}
            </Button>
            <Button size="sm" onClick={handleSave} loading={saving} disabled={!dirty || problem !== null}>
              {t("agents.limits_save")}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
