import { useEffect, useRef } from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import { cn } from "@/lib/utils";

interface ModalProps {
  isOpen: boolean;
  onClose: () => void;
  title: string;
  children: React.ReactNode;
  size?: "sm" | "md" | "lg";
  footer?: React.ReactNode;
}

const sizeClasses = {
  sm: "max-w-sm",
  md: "max-w-lg",
  lg: "max-w-2xl",
};

/** The controls a Tab reaches inside the dialog, in document order. */
const FOCUSABLE = [
  "a[href]",
  "button:not([disabled])",
  'input:not([disabled]):not([type="hidden"])',
  "select:not([disabled])",
  "textarea:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(",");

/**
 * The element that had the focus last outside every dialog. Tracked from the focusin
 * events of the document because a control with autoFocus inside a dialog already has
 * the focus by the time the dialog's effects run, and a dialog that mounts already
 * open has no history of its own.
 */
let lastFocusedOutside: HTMLElement | null = null;
if (typeof document !== "undefined") {
  document.addEventListener("focusin", (event) => {
    const target = event.target;
    if (target instanceof HTMLElement && !target.closest('[role="dialog"]')) lastFocusedOutside = target;
  });
}

export default function Modal({ isOpen, onClose, title, children, size = "md", footer }: ModalProps) {
  const dialogRef = useRef<HTMLDivElement>(null);
  // The element that had the focus when the dialog opened; it gets it back on close.
  const openerRef = useRef<HTMLElement | null>(null);

  // Close on Escape
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key === "Escape" && isOpen) onClose();
    };
    document.addEventListener("keydown", handler);
    return () => document.removeEventListener("keydown", handler);
  }, [isOpen, onClose]);

  // Move the focus into the dialog when it opens and back to its opener on close.
  // Not a focus trap: Tab still walks the page behind the dialog.
  useEffect(() => {
    if (!isOpen) return;
    openerRef.current = lastFocusedOutside;
    const dialog = dialogRef.current;
    if (dialog && !dialog.contains(document.activeElement)) {
      // A control with autoFocus already has the focus. Otherwise the first control a Tab
      // would reach, else the dialog itself, which a screen reader announces by its title.
      const first = Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE)).find(
        (element) => element.getClientRects().length > 0,
      );
      (first ?? dialog).focus();
    }
    return () => {
      const opener = openerRef.current;
      openerRef.current = null;
      // Only a real close takes the dialog out of the document. React's development-only
      // double run of the effects leaves it in place and must not pull the focus out of it.
      if (dialogRef.current === null && opener?.isConnected) opener.focus({ preventScroll: true });
    };
  }, [isOpen]);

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
      aria-labelledby="modal-title"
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
          <h2 id="modal-title" className="text-base font-semibold text-slate-900 dark:text-white">
            {title}
          </h2>
          <button
            onClick={onClose}
            className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 transition-colors rounded-lg p-1 hover:bg-slate-100 dark:hover:bg-slate-700"
            aria-label="Close"
          >
            <X className="w-5 h-5" />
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
