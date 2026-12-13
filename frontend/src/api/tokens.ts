import client from "./client";
import type { ApiToken, ApiTokenCreate, ApiTokenCreated } from "@/types";

export const listTokens = async (): Promise<ApiToken[]> => {
  const { data } = await client.get<ApiToken[]>("/tokens/");
  return data;
};

export const createToken = async (payload: ApiTokenCreate): Promise<ApiTokenCreated> => {
  const { data } = await client.post<ApiTokenCreated>("/tokens/", payload);
  return data;
};

export const revokeToken = async (id: number): Promise<void> => {
  await client.delete(`/tokens/${id}`);
};
