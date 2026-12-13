import { useEffect, useId, useRef } from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import { useTranslation } from "react-i18next";
import { cn } from "@/lib/utils";
import { FOCUSABLE, findOpener, focusTracker } from "@/lib/dialogFocus";

interface ModalProps {
  isOpen: boolean;
  onClose: () => void;
  title: string;
  children: React.ReactNode;
  size?: "sm" | "md" | "lg";
  footer?: React.ReactNode;
  /**
   * Where the focus goes after closing, instead of to the opener. For a dialog whose action
   * removes its opener (a revoke, an undo): name an element that stays, such as a heading
   * with tabIndex -1 or a button of the page.
   */
  returnFocusRef?: React.RefObject<HTMLElement | null>;
}

const sizeClasses = {
  sm: "max-w-sm",
  md: "max-w-lg",
  lg: "max-w-2xl",
};

/** What the focus was on before the dialog opened, from the events of the document. */
const tracker = focusTracker();

/** The open dialogs, outermost first: Escape closes only the top one. */
const openDialogs: HTMLElement[] = [];

export default function Modal({ isOpen, onClose, title, children, size = "md", footer, returnFocusRef }: ModalProps) {
  const { t } = useTranslation();
  // Unique per dialog, so that two open dialogs never share the id of their title.
  const titleId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  // The element that had the focus when the dialog opened; it gets it back on close.
  const openerRef = useRef<HTMLElement | null>(null);
  // The latest returnFocusRef for the cleanup, which runs with the props of the render that opened the dialog.
  const returnFocus = useRef(returnFocusRef);
  returnFocus.current = returnFocusRef;

  // Close on Escape
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      // Only the dialog on top: one opened from inside another must not close both.
      if (e.key === "Escape" && isOpen && openDialogs[openDialogs.length - 1] === dialogRef.current) onClose();
    };
    document.addEventListener("keydown", handler);
    return () => document.removeEventListener("keydown", handler);
  }, [isOpen, onClose]);

  // Move the focus into the dialog when it opens and back to its opener on close.
  // Not a focus trap: Tab still walks the page behind the dialog.
  useEffect(() => {
    if (!isOpen) return;
    const dialog = dialogRef.current;
    if (dialog) {
      // The element that was focused when this dialog opened: inside the dialog below for a nested
      // one, the page's control otherwise. Also for a mouse click, which does not move the focus in
      // Safari and Firefox on macOS.
      openerRef.current = findOpener({
        activeElement: document.activeElement,
        click: tracker.click,
        focus: tracker.focus,
        inside: (element) => dialog.contains(element),
      });
      openDialogs.push(dialog);
      if (!dialog.contains(document.activeElement)) {
        // A control with autoFocus already has the focus. Otherwise the first control a Tab
        // would reach, else the dialog itself, which a screen reader announces by its title.
        const first = Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE)).find(
          (element) => element.getClientRects().length > 0,
        );
        (first ?? dialog).focus();
      }
    }
    return () => {
      if (dialog) {
        const index = openDialogs.indexOf(dialog);
        if (index !== -1) openDialogs.splice(index, 1);
      }
      const opener = openerRef.current;
      openerRef.current = null;
      // Only a real close takes the dialog out of the document. React's development-only
      // double run of the effects leaves it in place and must not pull the focus out of it.
      if (dialogRef.current !== null) return;
      // The named target wins when it still exists; otherwise the opener, when it still exists.
      const target = [returnFocus.current?.current, opener].find((element) => element?.isConnected);
      target?.focus({ preventScroll: true });
    };
  }, [isOpen, tracker]);

  // Prevent body scroll
  useEffect(() => {
    document.body.style.overflow = isOpen ? "hidden" : "";
    return () => { document.body.style.overflow = ""; };
  }, [isOpen]);

  if (!isOpen) return null;

  // Portal to document.body so CSS transform on sidebar doesn't trap fixed positioning
  return createPortal(
    <div
      ref={dialogRef}
      tabIndex={-1}
      className="fixed inset-0 z-50 flex items-center justify-center p-4 outline-none"
      aria-modal="true"
      role="dialog"
      aria-labelledby={titleId}
    >
      {/* Backdrop */}
      <div
        className="absolute inset-0 bg-black/50 backdrop-blur-sm"
        onClick={onClose}
      />

      {/* Panel */}
      <div
        className={cn(
          "relative w-full bg-white dark:bg-slate-800 rounded-xl shadow-2xl flex flex-col max-h-[90vh]",
          sizeClasses[size],
        )}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-slate-200 dark:border-slate-700">
          <h2 id={titleId} className="text-base font-semibold text-slate-900 dark:text-white">
            {title}
          </h2>
          {/* The icon is the whole button: its name comes from the label. */}
          <button
            type="button"
            onClick={onClose}
            className="text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200 transition-colors rounded-lg p-1 hover:bg-slate-100 dark:hover:bg-slate-700"
            aria-label={t("common.close")}
          >
            <X className="w-5 h-5" aria-hidden="true" />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-6 py-5">{children}</div>

        {/* Footer */}
        {footer && (
          <div className="px-6 py-4 border-t border-slate-200 dark:border-slate-700 flex justify-end gap-3">
            {footer}
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}
