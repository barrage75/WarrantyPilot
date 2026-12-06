import createClient from "openapi-fetch";
import type { paths } from "./schema";
const inFlight = new Set<Promise<Response>>();
let exclusive: Promise<void> | undefined;

export async function apiFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
 while (exclusive) await exclusive;
 const response = fetch(input, { ...init, credentials: "same-origin" });
 inFlight.add(response);
 try { return await response; } finally { inFlight.delete(response); }
}

export const client = createClient<paths>({ baseUrl: window.location.origin, fetch: apiFetch });
export class ApiError extends Error {
 constructor(public status: number, public detail: unknown) { super(`API ${status}`); }
}
export async function unwrap<T>(result: { data?: T; error?: unknown; response: Response }): Promise<T> {
 if (!result.response.ok || result.data === undefined) throw new ApiError(result.response.status, result.error);
 return result.data;
}
async function readResponse<T>(response: Response): Promise<T> {
 if (!response.ok) throw new ApiError(response.status, await response.text());
 if (response.status === 204) return undefined as T;
 return response.json() as Promise<T>;
}

export async function localRequest<T>(path: string, method = "GET", body?: unknown, signal?: AbortSignal): Promise<T> {
 return readResponse(await apiFetch("/api" + path, { method, signal, ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }) }));
}

export async function resetDemo<T>(): Promise<T> {
 while (exclusive) await exclusive;
 let release!: () => void;
 exclusive = new Promise<void>(resolve => { release = resolve; });
 try {
  await Promise.allSettled(inFlight);
  return await readResponse(await fetch("/api/demo/reset", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ confirm: "RESET" }) }));
 } finally {
  exclusive = undefined;
  release();
 }
}
