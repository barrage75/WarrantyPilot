import { ApiError } from "@/api/client";

export function accountError(error: unknown, messages: Partial<Record<number, string>> = {}) {
 if (error instanceof ApiError) {
  return messages[error.status] ?? (error.status === 422 ? "invalidFields" : "requestError");
 }
 return "requestError";
}

export function formValues(form: HTMLFormElement): Record<string, string> {
 return Object.fromEntries([...new FormData(form)].map(([key, value]) => [key, String(value)]));
}
