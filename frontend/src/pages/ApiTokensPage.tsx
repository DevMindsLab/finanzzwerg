import { useRef, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import toast from "react-hot-toast";
import { AlertCircle, AlertTriangle, Ban, Copy, KeyRound, Plus } from "lucide-react";
import { listTokens, createToken, revokeToken } from "@/api/tokens";
import type { ApiToken, ApiTokenCreate, ApiTokenCreated } from "@/types";
import { formatDate } from "@/lib/utils";
import Button from "@/components/ui/Button";
import Modal from "@/components/ui/Modal";
import Input from "@/components/ui/Input";
import Badge from "@/components/ui/Badge";

// Autonomy presets → scopes. Only "read" is accepted by the backend in this
// release; the other two are shown disabled until the backend unlocks them.
type PresetId = "read" | "propose" | "act";

interface Preset {
  id: PresetId;
  labelKey: string;
  scopes: string[];
  enabled: boolean;
}

const PRESETS: Preset[] = [
  { id: "read",    labelKey: "apiTokens.level_read",    scopes: ["read"], enabled: true },
  { id: "propose", labelKey: "apiTokens.level_propose", scopes: ["read", "propose"], enabled: false },
  {
    id: "act",
    labelKey: "apiTokens.level_act",
    scopes: ["read", "write:transactions", "write:rules", "write:categories", "write:budgets", "write:imports"],
    enabled: false,
  },
];

const scopeKey = (scopes: string[]) => [...scopes].sort().join(" ");

/** Exact match of a preset's scope set → its label key, otherwise null. */
function presetLabelKey(scopes: string[]): string | null {
  const key = scopeKey(scopes);
  return PRESETS.find((p) => scopeKey(p.scopes) === key)?.labelKey ?? null;
}

type TokenStatus = "active" | "revoked" | "expired";

function tokenStatus(token: ApiToken): TokenStatus {
  if (token.revoked_at) return "revoked";
  if (token.expires_at && new Date(token.expires_at).getTime() < Date.now()) return "expired";
  return "active";
}

function ScopeChips({ scopes }: { scopes: string[] }) {
  return (
    <span className="inline-flex flex-wrap gap-1">
      {scopes.map((scope) => (
        <code
          key={scope}
          className="bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-300 px-1.5 py-0.5 rounded text-xs"
        >
          {scope}
        </code>
      ))}
    </span>
  );
}

// ── Create form ───────────────────────────────────────────────────────────────

interface CreateFormState {
  name: string;
  preset: PresetId;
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

function TokenCreateForm({
  loading,
  error,
  onSubmit,
}: {
  loading: boolean;
  error: string | null;
  onSubmit: (payload: ApiTokenCreate) => void;
}) {
  const { t } = useTranslation();
  const [form, setForm] = useState<CreateFormState>({ name: "", preset: "read", lifetime: "", password: "" });

  const selected = PRESETS.find((p) => p.id === form.preset) ?? PRESETS[0];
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
        label={t("apiTokens.label_name")}
        value={form.name}
        onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
        placeholder={t("apiTokens.name_hint")}
        maxLength={100}
        required
        autoFocus
      />

      <fieldset className="space-y-2">
        <legend className="text-sm font-medium text-slate-700 dark:text-slate-300">{t("apiTokens.label_level")}</legend>
        {PRESETS.map((preset) => {
          const checked = form.preset === preset.id;
          return (
            <label
              key={preset.id}
              className={`flex items-start gap-3 rounded-lg border px-3 py-2.5 transition-colors ${
                checked
                  ? "border-brand-500 bg-brand-50 dark:bg-brand-950/40"
                  : "border-slate-300 bg-white dark:border-slate-600 dark:bg-slate-800"
              } ${preset.enabled ? "cursor-pointer" : "cursor-not-allowed opacity-60"}`}
            >
              <input
                type="radio"
                name="token-preset"
                value={preset.id}
                checked={checked}
                disabled={!preset.enabled}
                onChange={() => setForm((f) => ({ ...f, preset: preset.id }))}
                className="mt-0.5 text-brand-600 focus:ring-brand-500"
              />
              <span className="flex-1 min-w-0">
                <span className="flex flex-wrap items-center gap-2 text-sm font-medium text-slate-800 dark:text-slate-200">
                  {t(preset.labelKey)}
                  {!preset.enabled && (
                    <span className="text-xs font-normal text-amber-600 dark:text-amber-400">
                      {t("apiTokens.level_locked")}
                    </span>
                  )}
                </span>
                <span className="block text-xs text-slate-500 dark:text-slate-400">{t(`${preset.labelKey}_desc`)}</span>
                {!preset.enabled && (
                  <span className="mt-1.5 block">
                    <ScopeChips scopes={preset.scopes} />
                  </span>
                )}
              </span>
            </label>
          );
        })}
      </fieldset>

      <div className="flex flex-col gap-1">
        <span className="text-sm font-medium text-slate-700 dark:text-slate-300">{t("apiTokens.label_scopes")}</span>
        <div className="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 px-3 py-2">
          <ScopeChips scopes={selected.scopes} />
        </div>
        <p className="text-xs text-slate-500 dark:text-slate-400">{t("apiTokens.scopes_hint")}</p>
      </div>

      <Input
        label={t("apiTokens.label_lifetime")}
        type="number"
        min={1}
        max={3650}
        step={1}
        value={form.lifetime}
        onChange={(e) => setForm((f) => ({ ...f, lifetime: e.target.value }))}
        hint={t("apiTokens.lifetime_hint")}
        error={lifetime.invalid ? t("apiTokens.lifetime_invalid") : undefined}
      />

      <Input
        label={t("apiTokens.label_password")}
        type="password"
        value={form.password}
        onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))}
        autoComplete="current-password"
        hint={t("apiTokens.password_hint")}
        required
      />

      {error && (
        <p className="text-sm text-rose-600 dark:text-rose-400 bg-rose-50 dark:bg-rose-950 border border-rose-200 dark:border-rose-800 rounded-lg px-3 py-2">
          {error}
        </p>
      )}

      <div className="flex justify-end pt-2">
        <Button type="submit" loading={loading} disabled={lifetime.invalid}>
          {t("apiTokens.create")}
        </Button>
      </div>
    </form>
  );
}

// ── Reveal modal ──────────────────────────────────────────────────────────────

function TokenRevealModal({ created, onClose }: { created: ApiTokenCreated; onClose: () => void }) {
  const { t } = useTranslation();

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(created.token);
      toast.success(t("apiTokens.copied"));
    } catch {
      toast.error(t("apiTokens.copy_failed"));
    }
  };

  return (
    <Modal
      isOpen
      onClose={onClose}
      title={t("apiTokens.created_title")}
      footer={
        <>
          <Button variant="secondary" icon={<Copy className="w-4 h-4" />} onClick={copy}>
            {t("apiTokens.copy")}
          </Button>
          <Button onClick={onClose}>{t("common.close")}</Button>
        </>
      }
    >
      <div className="space-y-4">
        <p className="text-sm text-slate-600 dark:text-slate-400">
          {t("apiTokens.created_intro", { name: created.name })}
        </p>
        <code className="block font-mono text-sm bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-3 py-3 text-slate-800 dark:text-slate-200 break-all select-all">
          {created.token}
        </code>
        <div className="flex items-start gap-2 text-sm text-amber-700 dark:text-amber-400 bg-amber-50 dark:bg-amber-950 border border-amber-200 dark:border-amber-800 rounded-lg px-3 py-2">
          <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
          <p>{t("apiTokens.secret_warning")}</p>
        </div>
      </div>
    </Modal>
  );
}

// ── Page ──────────────────────────────────────────────────────────────────────

export default function ApiTokensPage() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [showCreate, setShowCreate] = useState(false);
  // The secret lives only in this component state and is dropped when the reveal modal closes.
  const [created, setCreated] = useState<ApiTokenCreated | null>(null);
  // The token the revoke dialog is about; null while it is closed.
  const [revokeTarget, setRevokeTarget] = useState<ApiToken | null>(null);

  const { data: tokens = [], isLoading, error } = useQuery({
    queryKey: ["tokens"],
    queryFn: listTokens,
  });

  // Token creation deliberately bypasses useMutation: TanStack keeps a finished
  // mutation (including its variables, i.e. the password) in the mutation cache
  // until it is garbage-collected. A plain async handler holds the password only in
  // the request closure, which is gone as soon as the request has returned; pending
  // and error live in local state that is reset with the dialog.
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  // Whether the dialog is open, readable from inside the async handler: its
  // closures would otherwise see the open state from submit time.
  const createDialogOpenRef = useRef(false);
  // Request-in-flight flag for the submit guard. Unlike the "creating" state it is
  // set synchronously, so the guard holds even if a second submit is dispatched
  // before the component has re-rendered with the disabled buttons.
  const createInFlightRef = useRef(false);

  const openCreate = () => {
    // A fresh form never starts with the error of an earlier attempt.
    setCreateError(null);
    createDialogOpenRef.current = true;
    setShowCreate(true);
  };

  const closeCreate = () => {
    setShowCreate(false);
    setCreateError(null);
    createDialogOpenRef.current = false;
  };

  const handleCreate = async (payload: ApiTokenCreate) => {
    if (createInFlightRef.current) return;
    createInFlightRef.current = true;
    setCreating(true);
    setCreateError(null);
    try {
      const data = await createToken(payload);
      qc.invalidateQueries({ queryKey: ["tokens"] });
      closeCreate();
      setCreated(data);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      // The dialog may have been closed while the request was running. Its error
      // would never be seen and would linger until the next open, so it is
      // reported as a toast instead.
      if (createDialogOpenRef.current) setCreateError(message);
      else toast.error(t("apiTokens.create_failed", { message }));
    } finally {
      createInFlightRef.current = false;
      setCreating(false);
    }
  };

  const revokeMutation = useMutation({
    mutationFn: revokeToken,
    // The dialog closes once the revoke went through; after an error the token is
    // still listed, and the dialog stays so the user can retry or cancel.
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["tokens"] }); toast.success(t("apiTokens.revoked")); setRevokeTarget(null); },
    onError: (err: Error) => toast.error(err.message),
  });

  // Drop the secret.
  const closeReveal = () => setCreated(null);

  const statusLabels: Record<TokenStatus, string> = {
    active:  t("apiTokens.status_active"),
    revoked: t("apiTokens.status_revoked"),
    expired: t("apiTokens.status_expired"),
  };

  const statusBadgeVariant: Record<TokenStatus, "success" | "default" | "warning"> = {
    active:  "success",
    revoked: "default",
    expired: "warning",
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-slate-900 dark:text-white">{t("apiTokens.title")}</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-0.5">
            {t("apiTokens.subtitle", { count: tokens.length })}
          </p>
        </div>
        <Button icon={<Plus className="w-4 h-4" />} onClick={openCreate} disabled={creating}>
          {t("apiTokens.new_token")}
        </Button>
      </div>

      <p className="text-sm text-slate-500 dark:text-slate-400">{t("apiTokens.intro")}</p>

      <div className="card overflow-hidden">
        {isLoading ? (
          <div className="flex items-center justify-center h-40">
            <div className="animate-spin w-7 h-7 border-2 border-brand-600 border-t-transparent rounded-full" />
          </div>
        ) : error ? (
          <div className="flex items-center gap-3 text-rose-600 p-6">
            <AlertCircle className="w-5 h-5 shrink-0" />
            <p>{t("apiTokens.load_error")}</p>
          </div>
        ) : tokens.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-40 gap-2 text-slate-400">
            <KeyRound className="w-10 h-10 opacity-40" />
            <p className="text-sm">{t("apiTokens.no_tokens")}</p>
            <p className="text-xs">{t("apiTokens.no_tokens_hint")}</p>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="border-b border-slate-100 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/50">
                <tr>
                  <th className="text-left px-6 py-3 text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide">{t("apiTokens.col_name")}</th>
                  <th className="text-left px-6 py-3 text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide">{t("apiTokens.col_prefix")}</th>
                  <th className="text-left px-6 py-3 text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide">{t("apiTokens.col_level")}</th>
                  <th className="text-left px-6 py-3 text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide">{t("apiTokens.col_created")}</th>
                  <th className="text-left px-6 py-3 text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide">{t("apiTokens.col_last_used")}</th>
                  <th className="text-left px-6 py-3 text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide">{t("apiTokens.col_expires")}</th>
                  <th className="text-left px-6 py-3 text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide">{t("apiTokens.col_status")}</th>
                  <th className="px-6 py-3" />
                </tr>
              </thead>
              <tbody>
                {tokens.map((token) => {
                  const status = tokenStatus(token);
                  const presetKey = presetLabelKey(token.scopes);
                  return (
                    <tr key={token.id} className="border-b border-slate-50 dark:border-slate-700/50 last:border-0 hover:bg-slate-50 dark:hover:bg-slate-700/50 transition-colors">
                      <td className="px-6 py-3 font-medium text-slate-800 dark:text-slate-200">{token.name}</td>
                      <td className="px-6 py-3">
                        <code className="bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-300 px-2 py-0.5 rounded text-xs">
                          {token.prefix}
                        </code>
                      </td>
                      <td className="px-6 py-3 text-slate-600 dark:text-slate-400">
                        {presetKey ? t(presetKey) : <ScopeChips scopes={token.scopes} />}
                      </td>
                      <td className="px-6 py-3 text-slate-600 dark:text-slate-400 whitespace-nowrap">{formatDate(token.created_at)}</td>
                      <td className="px-6 py-3 text-slate-600 dark:text-slate-400 whitespace-nowrap">
                        {token.last_used_at ? formatDate(token.last_used_at) : t("apiTokens.never")}
                      </td>
                      <td className="px-6 py-3 text-slate-600 dark:text-slate-400 whitespace-nowrap">
                        {token.expires_at ? formatDate(token.expires_at) : "--"}
                      </td>
                      <td className="px-6 py-3">
                        <Badge variant={statusBadgeVariant[status]}>{statusLabels[status]}</Badge>
                      </td>
                      <td className="px-6 py-3">
                        {status !== "revoked" && (
                          <div className="flex justify-end">
                            <button
                              onClick={() => setRevokeTarget(token)}
                              disabled={revokeMutation.isPending}
                              className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-500 hover:text-rose-600 dark:text-slate-400 dark:hover:text-rose-400 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                            >
                              <Ban className="w-3.5 h-3.5" />
                              {t("apiTokens.revoke")}
                            </button>
                          </div>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <Modal
        isOpen={showCreate}
        onClose={closeCreate}
        title={t("apiTokens.create_title")}
        size="lg"
      >
        {showCreate && (
          <TokenCreateForm
            loading={creating}
            error={createError}
            onSubmit={(payload) => { void handleCreate(payload); }}
          />
        )}
      </Modal>

      {created && <TokenRevealModal created={created} onClose={closeReveal} />}

      <Modal
        isOpen={revokeTarget !== null}
        onClose={() => { if (!revokeMutation.isPending) setRevokeTarget(null); }}
        title={t("apiTokens.revoke_confirm_title")}
        size="sm"
        footer={
          <>
            <Button variant="secondary" onClick={() => setRevokeTarget(null)} disabled={revokeMutation.isPending}>
              {t("common.cancel")}
            </Button>
            <Button
              variant="danger"
              icon={<Ban className="w-4 h-4" />}
              loading={revokeMutation.isPending}
              onClick={() => { if (revokeTarget) revokeMutation.mutate(revokeTarget.id); }}
            >
              {t("apiTokens.revoke")}
            </Button>
          </>
        }
      >
        <p className="text-sm text-slate-600 dark:text-slate-400">
          {revokeTarget ? t("apiTokens.revoke_confirm", { name: revokeTarget.name }) : ""}
        </p>
      </Modal>
    </div>
  );
}
