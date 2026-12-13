import type { QueryClient } from "@tanstack/react-query";
import type { ApiToken } from "@/types";

export const TOKENS_QUERY_KEY = ["tokens"] as const;

/** Puts the token the server just answered with into the list cache, so its card updates without a refetch. */
export function replaceTokenInCache(qc: QueryClient, token: ApiToken): void {
  qc.setQueryData<ApiToken[]>(TOKENS_QUERY_KEY, (old) =>
    (old ?? []).map((existing) => (existing.id === token.id ? token : existing)),
  );
}
