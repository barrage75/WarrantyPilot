import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import i18n, { resources } from "@/i18n";
import { renderWithApi } from "@/test/http";
import { FleetImportWizard } from "@/components/parc/FleetImportWizard";

describe("FleetImportWizard", () => {
  afterEach(async () => {
    vi.restoreAllMocks();
    await i18n.changeLanguage("fr");
  });

  it("keeps FR and EN import keys in parity", () => {
    const keys = (value: Record<string, unknown>): string[] =>
      Object.entries(value)
        .flatMap(([key, child]) =>
          typeof child === "object" && child
            ? keys(child as Record<string, unknown>).map((nested) => `${key}.${nested}`)
            : [key]
        )
        .sort();
    expect(keys(resources.fr.parc.import as unknown as Record<string, unknown>)).toEqual(
      keys(resources.en.parc.import as unknown as Record<string, unknown>)
    );
  });

  it("runs the 3-step CSV import flow and displays the warranty report", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/api/import/parse")) {
        return new Response(
          JSON.stringify({
            filename: "parc.csv",
            kind: "equipment",
            headers: ["Marque", "Modèle", "N° de série"],
            sample_rows: [["Dell", "Latitude 5540", "SN-001"]],
            total_rows: 1,
            suggested_mapping: {
              brand: "Marque",
              model: "Modèle",
              serial: "N° de série",
            },
            target_fields: ["brand", "model", "serial", "supplier_email"],
            required_fields: ["brand", "model", "serial"],
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/api/import/preview")) {
        return new Response(
          JSON.stringify({
            kind: "equipment",
            total_rows: 1,
            valid_count: 1,
            duplicate_count: 0,
            error_count: 0,
            rows: [
              {
                row_number: 2,
                status: "valid",
                errors: [],
                warnings: [],
                data: { brand: "Dell", model: "Latitude 5540", serial: "SN-001" },
              },
            ],
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/api/import/commit")) {
        return new Response(
          JSON.stringify({
            kind: "equipment",
            total_rows: 1,
            created: 1,
            duplicates: 0,
            errors: 0,
            created_ids: ["eq-1"],
            rows: [],
            warranty_summary: { covered: 1 },
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response("{}", { status: 200 });
    });

    const user = userEvent.setup();
    renderWithApi(<FleetImportWizard onClose={() => undefined} />);

    expect(screen.getByRole("link", { name: /modèle CSV/i })).toHaveAttribute(
      "href",
      "/api/import/templates/equipment"
    );

    const fileInput = screen.getByLabelText(/Choisir un fichier CSV ou Excel/i);
    const file = new File(["Marque;Modèle;N° de série\nDell;Latitude 5540;SN-001\n"], "parc.csv", {
      type: "text/csv",
    });
    await user.upload(fileInput, file);

    expect(await screen.findByText(/1 lignes détectées/i)).toBeInTheDocument();
    expect(screen.getByText("E-mail du fournisseur")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Vérifier l’aperçu/i }));

    expect(await screen.findByText(/1 valides/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Importer 1 lignes/i }));

    expect(await screen.findByText(/Import terminé/i)).toBeInTheDocument();
    expect(screen.getByText(/1 créés/i)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
});
