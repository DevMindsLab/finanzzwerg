/**
 * Where the focus was before a dialog opened, tracked from the events of the document.
 *
 * The opener of a dialog is the element that had the focus when the dialog opened. Three sources
 * decide it, in this order:
 * 1. the focusable element under the last click, as long as the focus did not move on to another
 *    element outside the dialog afterwards. Safari and Firefox on macOS do not focus a button
 *    that is clicked with the mouse, so the active element can still be an earlier one. The focus
 *    that the dialog itself takes when it opens (a control with autoFocus, the first control) does
 *    not supersede the click: it lands inside the dialog;
 * 2. the active element, when it lies outside the dialog that opens: keyboard use, other browsers,
 *    and a dialog opened from inside another dialog;
 * 3. the last element that received the focus outside the dialog: a control with autoFocus inside
 *    the dialog already has the focus by the time the dialog's effects run, and a dialog that
 *    mounts already open has no history of its own.
 */

/** The controls a Tab reaches inside the dialog, in document order. */
export const FOCUSABLE = [
  "a[href]",
  "button:not([disabled])",
  'input:not([disabled]):not([type="hidden"])',
  "select:not([disabled])",
  "textarea:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(",");

/** How many focus moves are kept: a nested dialog with an autofocused control needs the one before. */
const FOCUS_HISTORY = 10;

export interface FocusRecord {
  element: HTMLElement;
  /** performance.now() of the event. */
  at: number;
}

export interface FocusTracker {
  /** The focusable element under the last click; null once the last click was on nothing focusable. */
  click: FocusRecord | null;
  /** The elements that received the focus, oldest first. */
  focus: FocusRecord[];
}

const TRACKER = "finanzzwerg.dialogFocus";

/**
 * The tracker of this document. Its listeners are installed once: a hot reload of this module
 * re-evaluates it and finds the tracker in place instead of adding a second pair of listeners.
 */
export function focusTracker(): FocusTracker {
  const root = globalThis as unknown as Record<string, FocusTracker | undefined>;
  const existing = root[TRACKER];
  if (existing) return existing;

  const tracker: FocusTracker = { click: null, focus: [] };
  if (typeof document !== "undefined") {
    document.addEventListener("click", (event) => {
      const target = event.target instanceof Element ? event.target.closest<HTMLElement>(FOCUSABLE) : null;
      tracker.click = target ? { element: target, at: performance.now() } : null;
    }, true);
    document.addEventListener("focusin", (event) => {
      if (!(event.target instanceof HTMLElement)) return;
      tracker.focus.push({ element: event.target, at: performance.now() });
      if (tracker.focus.length > FOCUS_HISTORY) tracker.focus.splice(0, tracker.focus.length - FOCUS_HISTORY);
    }, true);
  }
  root[TRACKER] = tracker;
  return tracker;
}

export interface OpenerSources {
  activeElement: Element | null;
  click: FocusRecord | null;
  focus: FocusRecord[];
  /** Whether an element lies inside the dialog that is opening. */
  inside: (element: HTMLElement) => boolean;
}

/** The element that gets the focus back when the dialog closes; null when there is none. */
export function findOpener({ activeElement, click, focus, inside }: OpenerSources): HTMLElement | null {
  // Body (or html) means that nothing has the focus: the mouse case, or a page that was only scrolled.
  const usable = (element: HTMLElement | null | undefined): element is HTMLElement =>
    element != null && element.tagName !== "BODY" && element.tagName !== "HTML" && element.isConnected && !inside(element);

  const clicked = click?.element;
  if (click && usable(clicked)) {
    const lastFocus = focus[focus.length - 1];
    // Another element got the focus after the click, outside this dialog: the click is history.
    // A focus inside this dialog is the dialog's own doing (autofocus, first control), not the user's.
    const movedOn = lastFocus !== undefined && lastFocus.element !== clicked && lastFocus.at >= click.at && !inside(lastFocus.element);
    if (!movedOn) return clicked;
  }

  const active = activeElement as HTMLElement | null;
  if (usable(active)) return active;

  for (let index = focus.length - 1; index >= 0; index -= 1) {
    if (usable(focus[index].element)) return focus[index].element;
  }
  return null;
}
