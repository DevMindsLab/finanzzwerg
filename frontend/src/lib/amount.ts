/**
 * Normalise a user-entered amount to the API format ("-12.50"), accepting comma or
 * dot as the decimal separator and ignoring thousands separators.
 *
 * Rule set:
 *  - optional leading +/- (a leading "+" is dropped);
 *  - both "." and "," present → the LAST of them is the decimal separator and every
 *    other separator is removed ("1.234,56" → "1234.56", "1,234.56" → "1234.56");
 *  - one kind present exactly once → it is the decimal separator ("12,50" → "12.50");
 *  - one kind present several times → thousands separators, removed
 *    ("1.234.567" → "1234567").
 * The result must match ^[+-]?\d+(\.\d{1,2})?$, otherwise null is returned.
 *
 * Known limitation: "1.234" (a single separator, three digits) is kept as "1.234" and
 * then rejected by the pattern. A bare thousands separator cannot be told apart from a
 * three-decimal number, so such an input is an error rather than 1234.
 */
export function normalizeAmount(raw: string): string | null {
  const s = raw.trim();
  const lastDot = s.lastIndexOf(".");
  const lastComma = s.lastIndexOf(",");

  // Index of the separator to keep as the decimal point; -1 when every separator is a
  // thousands separator (or there is none at all).
  let decimalIndex = -1;
  if (lastDot !== -1 && lastComma !== -1) {
    decimalIndex = Math.max(lastDot, lastComma);
  } else if (lastDot !== -1) {
    decimalIndex = s.indexOf(".") === lastDot ? lastDot : -1;
  } else if (lastComma !== -1) {
    decimalIndex = s.indexOf(",") === lastComma ? lastComma : -1;
  }

  const normalised = s.replace(/[.,]/g, (_sep: string, index: number) =>
    index === decimalIndex ? "." : "",
  );

  if (!/^[+-]?\d+(\.\d{1,2})?$/.test(normalised)) return null;
  return normalised.replace(/^\+/, "");
}
