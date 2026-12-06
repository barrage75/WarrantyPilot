import { useQuery } from "@tanstack/react-query";
import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import i18n, { resources } from "@/i18n";
import { renderWithApi } from "@/test/http";
import { BatchInvoiceUpload } from "@/components/documents/BatchInvoiceUpload";

function QueryObservers({
  fetchDocuments,
  fetchEquipmentOverview,
}: {
  fetchDocuments: () => Promise<string[]>;
  fetchEquipmentOverview: () => Promise<string[]>;
}) {
  useQuery({ queryKey: ["documents", 0], queryFn: fetchDocuments });
  useQuery({
    queryKey: ["equipment-overview", "", ""],
    queryFn: fetchEquipmentOverview,
  });
  return null;
}

describe("BatchInvoiceUpload", () => {
  afterEach(async () => {
    cleanup();
    vi.restoreAllMocks();
    await i18n.changeLanguage("fr");
  });

  it("keeps FR and EN batch keys in parity", () => {
    const keys = (value: Record<string, unknown>): string[] =>
      Object.entries(value)
        .flatMap(([key, child]) =>
          typeof child === "object" && child
            ? keys(child as Record<string, unknown>).map((nested) => `${key}.${nested}`)
            : [key]
        )
        .sort();
    expect(keys(resources.fr.documents.batch as unknown as Record<string, unknown>)).toEqual(
      keys(resources.en.documents.batch as unknown as Record<string, unknown>)
    );
  });

  it("refetches documents and equipment after the batch completes", async () => {
    let batchPolls = 0;
    const fetchDocuments = vi.fn(async () => []);
    const fetchEquipmentOverview = vi.fn(async () => []);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof Request
            ? input.url
            : input.toString();
      if (url.endsWith("/api/import/ocr/status")) {
        return Response.json({
          tesseract_installed: true,
          tesseract_version: "5.3.4",
          tesseract_languages: ["eng", "fra"],
          fra_available: true,
          eng_available: true,
          mistral_configured: false,
          ocrmypdf_installed: false,
          active_engine: "tesseract",
          detail: "Tesseract local actif (fra+eng).",
          fix_hint: null,
        });
      }
      if (url.endsWith("/api/equipment")) return Response.json([]);
      if (url.endsWith("/api/import/invoices/batch")) {
        return Response.json({ batch_id: "b-1", total: 1 }, { status: 202 });
      }
      if (url.endsWith("/api/import/invoices/batch/b-1")) {
        batchPolls += 1;
        const running = batchPolls === 1;
        return Response.json({
          batch_id: "b-1",
          status: running ? "running" : "completed",
          total: 1,
          done: running ? 0 : 1,
          progress: running ? 0 : 100,
          items: [
            {
              filename: "scan.png",
              status: running ? "processing" : "extracted",
              document_id: "doc-1",
              duplicate: false,
              reason: null,
              ocr_engine: "tesseract",
              facts_count: 1,
              link_status: "linked",
              link_reason: null,
              equipment_id: "eq-1",
              candidate_equipment_ids: [],
              low_confidence_facts: [],
              error: null,
            },
          ],
        });
      }
      return Response.json({});
    });

    const user = userEvent.setup();
    renderWithApi(
      <>
        <BatchInvoiceUpload />
        <QueryObservers
          fetchDocuments={fetchDocuments}
          fetchEquipmentOverview={fetchEquipmentOverview}
        />
      </>
    );

    await waitFor(() => {
      expect(fetchDocuments).toHaveBeenCalledTimes(1);
      expect(fetchEquipmentOverview).toHaveBeenCalledTimes(1);
    });
    const input = screen.getByLabelText(/Choisir plusieurs fichiers ou un ZIP/i);
    await user.upload(input, new File(["png"], "scan.png", { type: "image/png" }));
    await waitFor(() => expect(batchPolls).toBe(1));
    await waitFor(() => expect(fetchDocuments).toHaveBeenCalledTimes(2));
    fetchDocuments.mockClear();
    fetchEquipmentOverview.mockClear();

    expect(await screen.findByText(/1 \/ 1 \(100 %\)/)).toBeInTheDocument();
    await waitFor(() => {
      expect(fetchDocuments).toHaveBeenCalledTimes(1);
      expect(fetchEquipmentOverview).toHaveBeenCalledTimes(1);
    });
  });

  it("shows OCR status, runs a batch upload, links equipment, and confirms a fact", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof Request
            ? input.url
            : input.toString();
      if (url.endsWith("/api/import/ocr/status")) {
        return new Response(
          JSON.stringify({
            tesseract_installed: true,
            tesseract_version: "5.3.4",
            tesseract_languages: ["eng", "fra"],
            fra_available: true,
            eng_available: true,
            mistral_configured: false,
            ocrmypdf_installed: false,
            active_engine: "tesseract",
            detail: "Tesseract local actif (fra+eng).",
            fix_hint: null,
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.includes("/api/equipment")) {
        return new Response(
          JSON.stringify([
            {
              id: "eq-1",
              brand: "Dell",
              model: "Latitude 5540",
              serial: "SN-1",
              category: "laptop",
            },
          ]),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/api/import/invoices/batch")) {
        return new Response(JSON.stringify({ batch_id: "b-1", total: 1 }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.endsWith("/api/import/invoices/batch/b-1")) {
        return new Response(
          JSON.stringify({
            batch_id: "b-1",
            status: "completed",
            total: 1,
            done: 1,
            progress: 100,
            items: [
              {
                filename: "scan.png",
                status: "extracted",
                document_id: "doc-1",
                duplicate: false,
                reason: null,
                ocr_engine: "tesseract",
                facts_count: 1,
                link_status: "unlinked",
                link_reason: "no_match",
                equipment_id: null,
                candidate_equipment_ids: ["eq-1"],
                low_confidence_facts: [
                  {
                    id: "fact-1",
                    field: "serial",
                    value: "SN-1",
                    confidence: 0.62,
                    source: "ocr",
                    page: 1,
                    excerpt: "SN-1",
                    needs_confirmation: true,
                  },
                ],
                error: null,
              },
            ],
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/api/import/documents/doc-1/link")) {
        return new Response(
          JSON.stringify({
            document_id: "doc-1",
            equipment_id: "eq-1",
            verdict: "covered",
            warranty_end: "2028-01-01",
            days_left: 400,
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/api/import/facts/fact-1/confirm")) {
        return new Response(
          JSON.stringify({
            id: "fact-1",
            field: "serial",
            value: "SN-1",
            confidence: 1.0,
            source: "human",
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response("{}", { status: 200 });
    });

    const user = userEvent.setup();
    renderWithApi(<BatchInvoiceUpload />);

    expect(await screen.findByText("Tesseract local actif (fra+eng).")).toBeInTheDocument();

    const input = screen.getByLabelText(/Choisir plusieurs fichiers ou un ZIP/i);
    await user.upload(input, new File(["png"], "scan.png", { type: "image/png" }));

    expect(await screen.findByText("scan.png")).toBeInTheDocument();
    expect(screen.getByText(/1 \/ 1 \(100 %\)/)).toBeInTheDocument();

    const select = screen.getByLabelText(/Choisir un équipement/i);
    await user.selectOptions(select, "eq-1");
    await user.click(screen.getByRole("button", { name: "Associer" }));
    expect(await screen.findByText(/Garantie recalculée/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Confirmer" }));
    expect(await screen.findByText("Confirmé")).toBeInTheDocument();
  });
});
