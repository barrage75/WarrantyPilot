import { cleanup, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { components } from "@/api/schema";
import i18n from "@/i18n";
import { renderWithApi, stubHttp } from "@/test/http";
import { ManufacturerWarranty } from "./ManufacturerWarranty";

type View = components["schemas"]["WarrantyView"];
const path = "/api/equipment/device/manufacturer-warranty";
const initial: View = {
 capability: { status: "available", provider: "dell", source: "Dell TechDirect API v5", manual_url: "https://www.dell.com/support", missing_variables: [] },
 last_result: null,
 local_warranty_end: "2028-01-01",
 comparison: "manufacturer_missing",
 days_delta: null,
};

beforeEach(async () => { await i18n.changeLanguage("fr"); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("only checks on click and presents the manufacturer's result alongside an unchanged local estimate", async () => {
 const calls = stubHttp(call => {
  if (call.path !== path) return;
  return Response.json(call.method === "GET" ? initial : {
   ...initial,
   last_result: { status: "covered", checked_at: "2026-12-05T12:00:00Z", warranty_end: "2029-01-01" },
   comparison: "mismatch",
   days_delta: 366,
  } satisfies View);
 });
 renderWithApi(<ManufacturerWarranty equipmentId="device"/>);
 expect(await screen.findByRole("link", { name: "Vérifier sur le site officiel" })).toHaveAttribute("href", initial.capability.manual_url);
 expect(calls.map(call => call.method)).toEqual(["GET"]);
 await userEvent.click(screen.getByRole("button", { name: "Vérifier chez le fabricant" }));
 expect(await screen.findByText(/Vérifié chez le fabricant le .*couvert jusqu’au 1 janvier 2029/)).toBeInTheDocument();
 expect(screen.getByText("Source : Dell TechDirect API v5")).toBeInTheDocument();
 expect(screen.getByText(/Le calcul local n’est pas écrasé automatiquement/)).toBeInTheDocument();
 expect(calls.map(call => call.method)).toEqual(["GET", "POST"]);
});

it("disables the check and lists the exact missing configuration", async () => {
 const calls = stubHttp(() => Response.json({
  ...initial,
  capability: { ...initial.capability, status: "not_configured", missing_variables: ["WP_DELL_WARRANTY_CLIENT_SECRET"] },
 } satisfies View));
 renderWithApi(<ManufacturerWarranty equipmentId="device"/>);
 expect(await screen.findByText(/WP_DELL_WARRANTY_CLIENT_SECRET/)).toBeInTheDocument();
 await userEvent.click(screen.getByRole("button", { name: "Vérifier chez le fabricant" }));
 expect(screen.getByRole("button", { name: "Vérifier chez le fabricant" })).toBeDisabled();
 expect(calls.map(call => call.method)).toEqual(["GET"]);
});

it.each([
 ["hp", "https://support.hp.com/us-en/check-warranty", /Enterprise ou Partner/],
 ["apple", "https://checkcoverage.apple.com/", /GSX requiert l’autorisation d’Apple/],
] as const)("offers the official manual route for %s without an automatic check", async (provider, url, requirement) => {
 stubHttp(() => Response.json({
  ...initial, capability: { status: "unavailable", provider, manual_url: url, missing_variables: [] },
 } satisfies View));
 renderWithApi(<ManufacturerWarranty equipmentId="device"/>);
 expect(await screen.findByText(requirement)).toBeInTheDocument();
 expect(screen.getByRole("button", { name: "Vérifier chez le fabricant" })).toBeDisabled();
 expect(screen.getByRole("link", { name: "Vérifier sur le site officiel" })).toHaveAttribute("href", url);
});

it("shows the retry delay without auto-retrying or clearing the saved result", async () => {
 const calls = stubHttp(call => call.method === "GET" ? Response.json({
  ...initial, last_result: { status: "expired", checked_at: "2026-12-05T12:00:00Z", warranty_end: "2025-01-01" },
 } satisfies View) : Response.json({ detail: { code: "rate_limited", retry_after: 60 } }, { status: 429 }));
 renderWithApi(<ManufacturerWarranty equipmentId="device"/>);
 expect(await screen.findByText(/garantie expirée le/)).toBeInTheDocument();
 await userEvent.click(screen.getByRole("button", { name: "Vérifier chez le fabricant" }));
 expect(await screen.findByRole("alert")).toHaveTextContent("Réessayez dans 60 s.");
 expect(screen.getByText(/garantie expirée le/)).toBeInTheDocument();
 expect(calls.map(call => call.method)).toEqual(["GET", "POST"]);
});

it.each([
 ["not_found", /aucune donnée de garantie/],
 ["ambiguous", /SN\.MT/],
] as const)("does not show %s as verified coverage", async (status, message) => {
 stubHttp(call => Response.json(call.method === "GET" ? initial : {
  ...initial, last_result: { status, checked_at: "2026-12-05T12:00:00Z" },
 } satisfies View));
 renderWithApi(<ManufacturerWarranty equipmentId="device"/>);
 await screen.findByRole("link");
 await userEvent.click(screen.getByRole("button", { name: "Vérifier chez le fabricant" }));
 expect(await screen.findByText(message)).toBeInTheDocument();
 expect(screen.queryByText(/couvert jusqu’au/)).not.toBeInTheDocument();
});
