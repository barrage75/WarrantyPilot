import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import i18n from "@/i18n";
import { renderWithApi, stubHttp } from "@/test/http";
import Manufacturers from "./Manufacturers";

afterEach(async () => {
 cleanup();
 vi.unstubAllGlobals();
 await i18n.changeLanguage("fr");
});

it.each([
 ["fr", "Fabricants", "24 mois", "À vérifier", "Source officielle"],
 ["en", "Manufacturers", "24 months", "To verify", "Official source"],
])("renders documented terms and real contacts in %s", async (language, title, period, verify, sourceLabel) => {
 const url = "https://www.samsung.com/fr/business/info/warranty/";
 const calls = stubHttp(() => Response.json([{
  id: "samsung",
  brand: "Samsung",
  consulted_on: "2026-12-06",
  products: [{ name: "Product", months: 24, qualifier: null, source_url: url }],
  extensions: [],
  proof: null,
  exclusions: null,
  portal: { value: url, source_url: url },
  email: { value: "svc.pro@samsung.com", source_url: url },
  phone: null,
  form: null,
 }]));
 await i18n.changeLanguage(language);
 renderWithApi(<Manufacturers />);
 expect(screen.getByRole("heading", { name: title })).toBeInTheDocument();
 const summary = await screen.findByText("Samsung");
 fireEvent.click(summary);
 expect(screen.getByText(period)).toBeInTheDocument();
 expect(screen.getAllByText(verify).length).toBeGreaterThan(0);
 expect(screen.getAllByRole("link", { name: sourceLabel })[0]).toHaveAttribute("href", url);
 expect(screen.getByRole("link", { name: "svc.pro@samsung.com" })).toHaveAttribute("href", "mailto:svc.pro@samsung.com");
 expect(calls).toEqual([{ method: "GET", path: "/api/manufacturers" }]);
});

it("shows an error rather than an empty catalogue when the request fails", async () => {
 stubHttp(() => Response.json({}, { status: 503 }));
 renderWithApi(<Manufacturers />);
 expect(await screen.findByRole("alert")).toHaveTextContent("Impossible de charger");
});
