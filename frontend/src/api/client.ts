import axios from "axios";

const TOKEN_KEY = "fl_token";

export const tokenStorage = {
  get: (): string | null => localStorage.getItem(TOKEN_KEY),
  set: (token: string): void => { localStorage.setItem(TOKEN_KEY, token); },
  clear: (): void => { localStorage.removeItem(TOKEN_KEY); },
};

/**
 * What a rejected request turns into: the server's detail as the message, plus
 * its machine-readable code and the HTTP status when the response carried them.
 * Callers branch on the code (e.g. "already_undone") instead of parsing text.
 */
export class ApiError extends Error {
  readonly code: string | undefined;
  readonly status: number | undefined;

  constructor(message: string, code?: string, status?: number) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
  }
}

/** The error channel for callers: message, code and status of a failed request. A failure without a server answer has no code and no status. */
export function apiError(err: unknown): {
  message: string;
  code: string | undefined;
  status: number | undefined;
} {
  if (err instanceof ApiError) return { message: err.message, code: err.code, status: err.status };
  return {
    message: err instanceof Error ? err.message : String(err),
    code: undefined,
    status: undefined,
  };
}

const client = axios.create({
  baseURL: "/api/v1",
  headers: { "Content-Type": "application/json" },
  timeout: 30_000,
});

// Attach Bearer token to every request
client.interceptors.request.use((config) => {
  const token = tokenStorage.get();
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// Handle errors + auto-logout on 401
client.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response?.status === 401) {
      tokenStorage.clear();
      // Redirect to login if not already there
      if (!window.location.pathname.startsWith("/login") && !window.location.pathname.startsWith("/register")) {
        window.location.href = "/login";
      }
    }
    const detail = err.response?.data?.detail;
    const message: string =
      (Array.isArray(detail)
        ? detail.map((e: { msg?: string }) => e.msg ?? String(e)).join(", ")
        : detail) ||
      err.response?.data?.message ||
      err.message ||
      "An unexpected error occurred";
    // Only what the server really sent: a plain FastAPI 404 has no code, a
    // network failure has neither. Callers read both through `apiError`.
    const body = err.response?.data;
    const code = typeof body?.code === "string" ? body.code : undefined;
    const status = typeof err.response?.status === "number" ? err.response.status : undefined;
    return Promise.reject(new ApiError(message, code, status));
  },
);

export default client;
