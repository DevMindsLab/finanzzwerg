import { useRef, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import toast from "react-hot-toast";
import { AlertCircle, Ban, Bot, Plus } from "lucide-react";
import { listTokens, createToken, revokeToken } from "@/api/tokens";
import { apiError } from "@/api/client";
import type { ApiToken, ApiTokenCreate, ApiTokenCreated } from "@/types";
import Button from "@/components/ui/Button";
import Modal from "@/components/ui/Modal";
import TokenCard from "@/components/agents/TokenCard";
import TokenCreateForm from "@/components/agents/TokenCreateForm";
import TokenRevealModal from "@/components/agents/TokenRevealModal";
import ActivityLog from "@/components/agents/ActivityLog";

export default function AgentsPage() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [showCreate, setShowCreate] = useState(false);
  // The secret lives only in this component state and is dropped when the reveal modal closes.
  const [created, setCreated] = useState<ApiTokenCreated | null>(null);
  // The token the revoke dialog is about; null while it is closed.
  const [revokeTarget, setRevokeTarget] = useState<ApiToken | null>(null);
  // Whether the last revoke went through: the dialog then returns the focus to the heading of the
  // list instead of to the revoke button, which the revoked card no longer has.
  const [revokeDone, setRevokeDone] = useState(false);
  const agentsHeadingRef = useRef<HTMLHeadingElement>(null);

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
      const { message } = apiError(err);
      // The dialog may have been closed while the request was running. Its error
      // would never be seen and would linger until the next open, so it is
      // reported as a toast instead.
      if (createDialogOpenRef.current) setCreateError(message);
      else toast.error(t("agents.create_failed", { message }));
    } finally {
      createInFlightRef.current = false;
      setCreating(false);
    }
  };

  const revokeMutation = useMutation({
    mutationFn: revokeToken,
    // The dialog closes once the revoke went through; after an error the token is
    // still listed, and the dialog stays so the user can retry or cancel.
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["tokens"] }); toast.success(t("agents.revoked")); setRevokeDone(true); setRevokeTarget(null); },
    onError: (err: Error) => toast.error(err.message),
  });

  const openRevoke = (token: ApiToken) => {
    setRevokeDone(false);
    setRevokeTarget(token);
  };

  // Drop the secret.
  const closeReveal = () => setCreated(null);

  return (
    <div className="space-y-8">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-slate-900 dark:text-white">{t("agents.title")}</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-0.5">{t("agents.subtitle")}</p>
        </div>
        <Button icon={<Plus className="w-4 h-4" />} onClick={openCreate} disabled={creating}>
          {t("agents.new_agent")}
        </Button>
      </div>

      <p className="text-sm text-slate-500 dark:text-slate-400">{t("agents.intro")}</p>

      <section className="space-y-3">
        {/* tabIndex -1: the focus lands here after a revoke, when the button that opened the dialog is gone. */}
        <h2 ref={agentsHeadingRef} tabIndex={-1} className="w-fit rounded-md text-lg font-semibold text-slate-900 dark:text-white">
          {t("agents.agents_title")}
        </h2>
        {isLoading ? (
          <div className="card">
            <div className="flex items-center justify-center h-40">
              <div aria-hidden="true" className="animate-spin w-7 h-7 border-2 border-brand-600 border-t-transparent rounded-full" />
              <span role="status" className="sr-only">{t("agents.loading")}</span>
            </div>
          </div>
        ) : error ? (
          <div className="card flex items-center gap-3 text-rose-600 dark:text-rose-400 p-6">
            <AlertCircle className="w-5 h-5 shrink-0" />
            <p role="alert">{t("agents.load_error")}</p>
          </div>
        ) : tokens.length === 0 ? (
          <div className="card flex flex-col items-center justify-center h-40 gap-2">
            <Bot className="w-10 h-10 text-slate-400 opacity-40" aria-hidden="true" />
            <p className="text-sm text-slate-500 dark:text-slate-400">{t("agents.no_agents")}</p>
            <p className="text-xs text-slate-500 dark:text-slate-400">{t("agents.no_agents_hint")}</p>
          </div>
        ) : (
          <div className="grid gap-4 xl:grid-cols-2">
            {tokens.map((token) => (
              <TokenCard key={token.id} token={token} onRevoke={openRevoke} />
            ))}
          </div>
        )}
      </section>

      <ActivityLog tokens={tokens} />

      <Modal
        isOpen={showCreate}
        onClose={closeCreate}
        title={t("agents.create_title")}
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
        title={t("agents.revoke_confirm_title")}
        size="sm"
        returnFocusRef={revokeDone ? agentsHeadingRef : undefined}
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
              {t("agents.revoke")}
            </Button>
          </>
        }
      >
        <p className="text-sm text-slate-600 dark:text-slate-400">
          {revokeTarget ? t("agents.revoke_confirm", { name: revokeTarget.name }) : ""}
        </p>
      </Modal>
    </div>
  );
}
