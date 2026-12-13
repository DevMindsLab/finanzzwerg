/**
 * Normalise a user-entered amount to the API format ("-12.50").
 *
 * The SHAPE of the input is validated before anything is stripped, so malformed
 * input is rejected instead of collapsing into a different amount ("1.23." must
 * never become 123). After trimming whitespace exactly these shapes are accepted:
 *
 *  - optional leading +/- (a leading "+" is dropped);
 *  - a separator ("," or ".") never leads, trails or touches another separator;
 *  - both separators present → the LAST one is the decimal separator and the other
 *    kind only forms thousands groups of exactly three digits
 *    ("1.234,56" → "1234.56", "1,234,567.89" → "1234567.89");
 *  - one kind present exactly once → it is the decimal separator ("12,50" → "12.50");
 *  - one kind present several times → thousands separators, each group exactly
 *    three digits ("1.234.567" → "1234567");
 *  - no separator → an integer ("42" → "42").
 *
 * Every other input returns null, in particular a doubled or trailing separator
 * ("1..5", "12,5,"), groups of the wrong size ("1.234.5", "1,234,5") and more
 * than two decimals.
 *
 * Known limitation: "1.234" (a single separator, three digits) is rejected as
 * ambiguous. A bare thousands separator cannot be told apart from a three-decimal
 * number, so such an input is an error rather than 1234.
 */
const FINAL_SHAPE = /^[+-]?\d+(\.\d{1,2})?$/;

/** Escapes a separator for use in a RegExp built at runtime. */
const rxSep = (sep: string): string => (sep === "." ? "\\." : sep);

export function normalizeAmount(raw: string): string | null {
  const s = raw.trim();

  // A separator right after the sign, at the end or next to another separator
  // is always a typo ("-.5", "12,5,", "1..5") and would otherwise vanish silently.
  if (/^[+-]?[.,]|[.,]{2}|[.,]$/.test(s)) return null;

  const lastDot = s.lastIndexOf(".");
  const lastComma = s.lastIndexOf(",");
  const hasDot = lastDot !== -1;
  const hasComma = lastComma !== -1;

  // Index of the separator that is the decimal point; -1 when every separator is a
  // thousands separator (or there is none at all).
  let decimalIndex = -1;
  // The exact shape the input must have before anything is stripped.
  let shape: RegExp;

  if (hasDot && hasComma) {
    // Both kinds: the last one is the decimal separator, the other one only forms
    // thousands groups of exactly three digits ("1.234,56", "1,234,567.89").
    decimalIndex = Math.max(lastDot, lastComma);
    const decimal = decimalIndex === lastDot ? "." : ",";
    const group = decimal === "." ? "," : ".";
    shape = new RegExp(`^[+-]?\\d{1,3}(?:${rxSep(group)}\\d{3})+${rxSep(decimal)}\\d{1,2}$`);
  } else if (hasDot || hasComma) {
    const sep = hasDot ? "." : ",";
    if (s.indexOf(sep) === s.lastIndexOf(sep)) {
      // Exactly one separator: it is the decimal one. Three digits after it stay
      // rejected (see the known limitation above).
      decimalIndex = s.indexOf(sep);
      shape = new RegExp(`^[+-]?\\d+${rxSep(sep)}\\d{1,2}$`);
    } else {
      // One kind, several times: thousands separators, each group exactly three digits.
      shape = new RegExp(`^[+-]?\\d{1,3}(?:${rxSep(sep)}\\d{3})+$`);
    }
  } else {
    // No separator: an integer.
    shape = /^[+-]?\d+$/;
  }
  if (!shape.test(s)) return null;

  // The shape is validated, so stripping is safe now: every separator except the
  // decimal one is a thousands separator. The final check only guards the output
  // contract of this function.
  const normalised = s.replace(/[.,]/g, (_sep: string, index: number) =>
    index === decimalIndex ? "." : "",
  );
  return FINAL_SHAPE.test(normalised) ? normalised.replace(/^\+/, "") : null;
}
