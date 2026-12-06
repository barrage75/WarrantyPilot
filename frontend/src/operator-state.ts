import { createContext, useContext } from "react";
import type { QueryClient } from "@tanstack/react-query";
export const sessionKey = ["auth", "me"] as const;
export async function clearSession(cache: QueryClient) {
 await cache.cancelQueries();
 cache.setQueryData(sessionKey, null);
 cache.removeQueries({ predicate: ({ queryKey }) => queryKey.length !== 2 || queryKey[0] !== "auth" || queryKey[1] !== "me" });
 cache.getMutationCache().clear();
}
export type SessionUser = { person_id: string; name: string; role: "admin" | "operator"; expires_at?: string | null; workspace?: string | null };
export type SessionState = { user: SessionUser | null; personId: string; isAdmin: boolean; logout: () => void };
export const OperatorContext = createContext<SessionState>({ user: null, personId: "", isAdmin: false, logout: () => undefined });
export const useOperator = () => useContext(OperatorContext);
