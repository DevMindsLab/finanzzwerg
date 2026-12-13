import client from "./client";
import type {
  ApiToken,
  ApiTokenCreate,
  ApiTokenCreated,
  ApiTokenUpdate,
} from "@/types";

export const listTokens = async (): Promise<ApiToken[]> => {
  const { data } = await client.get<ApiToken[]>("/tokens/");
  return data;
};

export const createToken = async (payload: ApiTokenCreate): Promise<ApiTokenCreated> => {
  const { data } = await client.post<ApiTokenCreated>("/tokens/", payload);
  return data;
};

/** Changes what was sent: name, scopes and/or limits. An unchanged token answers 200 without an audit row. */
export const updateToken = async (id: number, payload: ApiTokenUpdate): Promise<ApiToken> => {
  const { data } = await client.patch<ApiToken>(`/tokens/${id}`, payload);
  return data;
};

export const pauseToken = async (id: number): Promise<ApiToken> => {
  const { data } = await client.post<ApiToken>(`/tokens/${id}/pause`);
  return data;
};

export const resumeToken = async (id: number): Promise<ApiToken> => {
  const { data } = await client.post<ApiToken>(`/tokens/${id}/resume`);
  return data;
};

export const revokeToken = async (id: number): Promise<void> => {
  await client.delete(`/tokens/${id}`);
};
