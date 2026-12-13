import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Lock } from "lucide-react";
import type { ApiTokenCreate } from "@/types";
import { TIERS, type TierId } from "@/lib/agents";
import Button from "@/components/ui/Button";
import Input from "@/components/ui/Input";
import ScopeChips from "./ScopeChips";

interface CreateFormState {
  name: string;
  tier: TierId;
  lifetime: string;
  password: string;
}

/** Parses the optional lifetime: empty → null, otherwise an integer 1..3650 or null if invalid. */
function parseLifetime(raw: string): { days: number | null; invalid: boolean } {
  const trimmed = raw.trim();
  if (trimmed === "") return { days: null, invalid: false };
  const days = Number(trimmed);
  const invalid = !Number.isInteger(days) || days < 1 || days > 3650;
  return { days: invalid ? null : days, invalid };
}

export default function TokenCreateForm({
  loading,
  error,
  onSubmit,
}: {
  loading: boolean;
  error: string | null;
  onSubmit: (payload: ApiTokenCreate) => void;
}) {
  const { t } = useTranslation();
  const [form, setForm] = useState<CreateFormState>({ name: "", tier: "read", lifetime: "", password: "" });

  const selected = TIERS.find((tier) => tier.id === form.tier) ?? TIERS[0];
  const lifetime = parseLifetime(form.lifetime);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (lifetime.invalid || form.password === "") return;
    onSubmit({
      name: form.name.trim(),
      scopes: selected.scopes,
      expires_in_days: lifetime.days,
      password: form.password,
    });
    // The password is handed over once and leaves the form state immediately; on a
    // server-side error it has to be typed again instead of lingering in the field.
    setForm((f) => ({ ...f, password: "" }));
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-4">
      <Input
        label={t("agents.label_name")}
        value={form.name}
        onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
        placeholder={t("agents.name_hint")}
        maxLength={100}
        required
        autoFocus
      />

      <fieldset className="space-y-2">
        <legend className="text-sm font-medium text-slate-700 dark:text-slate-300">{t("agents.label_level")}</legend>
        {TIERS.map((tier) => {
          const checked = form.tier === tier.id;
          return (
            // Not dimmed: a locked level keeps its contrast; the lock, the not-allowed cursor and the disabled radio say that it is locked.
            <label
              key={tier.id}
              className={`flex items-start gap-3 rounded-lg border px-3 py-2.5 transition-colors ${
                checked
                  ? "border-brand-500 bg-brand-50 dark:bg-brand-900/40"
                  : "border-slate-300 bg-white dark:border-slate-600 dark:bg-slate-800"
              } ${tier.unlocked ? "cursor-pointer" : "cursor-not-allowed"}`}
            >
              <input
                type="radio"
                name="token-tier"
                value={tier.id}
                checked={checked}
                disabled={!tier.unlocked}
                onChange={() => setForm((f) => ({ ...f, tier: tier.id }))}
                className="mt-0.5 text-brand-600 focus:ring-brand-500"
              />
              <span className="flex-1 min-w-0">
                <span className="flex flex-wrap items-center gap-2 text-sm font-medium text-slate-800 dark:text-slate-200">
                  {t(tier.labelKey)}
                  {!tier.unlocked && (
                    <span className="inline-flex items-center gap-1 text-xs font-normal text-amber-700 dark:text-amber-400">
                      <Lock className="w-3 h-3 shrink-0" aria-hidden="true" />
                      {t("agents.level_locked")}
                    </span>
                  )}
                </span>
                <span className="block text-xs text-slate-500 dark:text-slate-400">{t(`${tier.labelKey}_desc`)}</span>
              </span>
            </label>
          );
        })}
      </fieldset>

      <div className="flex flex-col gap-1">
        <span className="text-sm font-medium text-slate-700 dark:text-slate-300">{t("agents.label_scopes")}</span>
        <div className="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 px-3 py-2">
          <ScopeChips scopes={selected.scopes} />
        </div>
        <p className="text-xs text-slate-500 dark:text-slate-400">{t("agents.scopes_hint")}</p>
      </div>

      <Input
        label={t("agents.label_lifetime")}
        type="number"
        min={1}
        max={3650}
        step={1}
        value={form.lifetime}
        onChange={(e) => setForm((f) => ({ ...f, lifetime: e.target.value }))}
        hint={t("agents.lifetime_hint")}
        error={lifetime.invalid ? t("agents.lifetime_invalid") : undefined}
      />

      <Input
        label={t("agents.label_password")}
        type="password"
        value={form.password}
        onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))}
        autoComplete="current-password"
        hint={t("agents.password_hint")}
        required
      />

      {error && (
        <p role="alert" className="text-sm text-rose-700 dark:text-rose-400 bg-rose-50 dark:bg-rose-950 border border-rose-200 dark:border-rose-800 rounded-lg px-3 py-2">
          {error}
        </p>
      )}

      <div className="flex justify-end pt-2">
        <Button type="submit" loading={loading} disabled={lifetime.invalid}>
          {t("agents.create")}
        </Button>
      </div>
    </form>
  );
}
