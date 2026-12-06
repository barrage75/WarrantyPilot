import { cleanup, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import i18n from "@/i18n";
import { renderWithApi, sessionUser, stubHttp } from "@/test/http";
import { AiSettings } from "./AiSettings";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("does not load diagnostics for an operator", () => {
  const calls = stubHttp(() => undefined);
  renderWithApi(<AiSettings/>, "/", { ...sessionUser, role: "operator" });
  expect(screen.queryByRole("heading")).not.toBeInTheDocument();
  expect(calls).toHaveLength(0);
});

it("shows which tests are available and the real HTTP results in French", async () => {
  await i18n.changeLanguage("fr");
  const calls = stubHttp(call => {
    if (call.path === "/api/settings/ai") return Response.json([
      { id: "ocr", state: "configured", can_test: true },
      { id: "classification", state: "configured", can_test: true },
      { id: "chat", state: "configured", can_test: true },
      { id: "hcompany", state: "demo_only", can_test: false },
    ]);
    if (call.path === "/api/settings/ai/chat/test") return Response.json({
      ok: false, status: 429, message: "Rate limit exceeded",
    });
    if (call.path === "/api/settings/ai/ocr/test") return Response.json({
      ok: true, status: 200, message: "Warranty OCR test",
    });
  });
  renderWithApi(<AiSettings/>);
  expect(await screen.findByRole("heading", { name: "Intelligence artificielle" })).toBeInTheDocument();
  expect(await screen.findByRole("button", { name: "Tester Navigateur H Company" })).toBeDisabled();
  expect(screen.getByText(/Configurer WP_BROWSER_HCOMPANY_API_KEY dans .env/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Tester Chat Mistral" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 429 · Rate limit exceeded");
  await userEvent.click(screen.getByRole("button", { name: "Tester OCR Mistral" }));
  expect(await screen.findByText(/HTTP 200 · Warranty OCR test/)).toBeInTheDocument();
  expect(calls.map(({ method }) => method)).toEqual(["GET", "POST", "POST"]);
});

it.each([
  { language: "fr", button: "Tester Ollama (IA locale)", failure: "Échec du test :" },
  { language: "en", button: "Test Ollama (local AI)", failure: "Test failed:" },
])("runs the Ollama test and reports an outage in $language", async ({ language, button, failure }) => {
  await i18n.changeLanguage(language);
  const calls = stubHttp(call => {
    if (call.path === "/api/settings/ai") return Response.json([
      { id: "ollama", state: "configured", can_test: true },
    ]);
    if (call.path === "/api/settings/ai/ollama/test") return Response.json({
      ok: false, status: null, message: "Could not connect to Ollama",
    });
  });
  renderWithApi(<AiSettings/>);
  await userEvent.click(await screen.findByRole("button", { name: button }));
  expect(await screen.findByRole("alert")).toHaveTextContent(failure + " Could not connect to Ollama");
  expect(calls.map(({ method, path }) => [method, path])).toEqual([
    ["GET", "/api/settings/ai"], ["POST", "/api/settings/ai/ollama/test"],
  ]);
});
