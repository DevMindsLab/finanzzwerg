import { useTranslation } from "react-i18next";
import toast from "react-hot-toast";
import { AlertTriangle, Copy } from "lucide-react";
import type { ApiTokenCreated } from "@/types";
import Button from "@/components/ui/Button";
import Modal from "@/components/ui/Modal";

/** Shows the secret of a freshly created token exactly once. */
export default function TokenRevealModal({ created, onClose }: { created: ApiTokenCreated; onClose: () => void }) {
  const { t } = useTranslation();

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(created.token);
      toast.success(t("agents.copied"));
    } catch {
      toast.error(t("agents.copy_failed"));
    }
  };

  return (
    <Modal
      isOpen
      onClose={onClose}
      title={t("agents.created_title")}
      footer={
        <>
          <Button variant="secondary" icon={<Copy className="w-4 h-4" />} onClick={copy}>
            {t("agents.copy")}
          </Button>
          <Button onClick={onClose}>{t("common.close")}</Button>
        </>
      }
    >
      <div className="space-y-4">
        <p className="text-sm text-slate-600 dark:text-slate-400">
          {t("agents.created_intro", { name: created.name })}
        </p>
        <code className="block font-mono text-sm bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-3 py-3 text-slate-800 dark:text-slate-200 break-all select-all">
          {created.token}
        </code>
        <div className="flex items-start gap-2 text-sm text-amber-700 dark:text-amber-400 bg-amber-50 dark:bg-amber-950 border border-amber-200 dark:border-amber-800 rounded-lg px-3 py-2">
          <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
          <p>{t("agents.secret_warning")}</p>
        </div>
      </div>
    </Modal>
  );
}
