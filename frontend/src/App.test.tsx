import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App";
import { sessionUser, stubHttp } from "@/test/http";

afterEach(() => {
 cleanup();
 vi.unstubAllGlobals();
 window.history.replaceState(null, "", "/");
});

it("opens an authenticated deep link and navigates to another lazy page", async () => {
 window.history.replaceState(null, "", "/manufacturers");
 const calls = stubHttp(call => {
  if (call.path === "/api/auth/me") return Response.json(sessionUser);
  if (call.path === "/api/manufacturers" || call.path === "/api/notifications") return Response.json([]);
  if (call.path === "/api/chat/conversations") return Response.json({ id: "conversation", messages: [], disclosure_key: "aiDisclosure" });
  return undefined;
 });
 const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
 render(<QueryClientProvider client={cache}><App/></QueryClientProvider>);

 expect(await screen.findByRole("heading", { name: "Fabricants" })).toBeInTheDocument();
 const nav = screen.getByRole("navigation");
 await userEvent.click(screen.getByRole("link", { name: "Signalement" }));
 expect(await screen.findByRole("note", { name: "Mention IA" })).toBeInTheDocument();
 expect(screen.getByRole("navigation")).toBe(nav);
 expect(calls).toContainEqual({ method: "GET", path: "/api/manufacturers" });
 expect(calls.filter(call => call.path === "/api/auth/me")).toHaveLength(1);
 expect(calls.some(call => ["/api/agent/status", "/api/journal/verify"].includes(call.path))).toBe(false);
});
