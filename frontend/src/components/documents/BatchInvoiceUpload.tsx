import { useEffect, useRef, useState } from "react";
import { Check, FolderArchive, Link2, ScanText } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { ApiError, localRequest } from "@/api/client";
import { equipmentLabel, useEquipment } from "@/api/resources";
import { Tile } from "@/components/bento/Tile";
import { Pill } from "@/components/bento/Pill";
import { StatusDot } from "@/components/bento/StatusDot";
import { Button } from "@/components/ui/button";

interface OcrStatus {
  tesseract_installed: boolean;
  tesseract_version: string | null;
  tesseract_languages: string[];
  fra_available: boolean;
  eng_available: boolean;
  mistral_configured: boolean;
  ocrmypdf_installed: boolean;
  active_engine: "mistral" | "tesseract" | "none";
  detail: string;
  fix_hint: string | null;
}

interface FactReviewItem {
  id: string;
  field: string;
  value: unknown;
  confidence: number;
  source: string;
  page: number | null;
  excerpt: string;
  needs_confirmation: boolean;
}

interface BatchItemResult {
  filename: string;
  status:
    | "queued"
    | "processing"
    | "extracted"
    | "pending_extraction"
    | "quarantined"
    | "duplicate"
    | "error";
  document_id: string | null;
  duplicate: boolean;
  reason: string | null;
  ocr_engine: string | null;
  facts_count: number;
  link_status: string | null;
  link_reason: string | null;
  equipment_id: string | null;
  candidate_equipment_ids: string[];
  low_confidence_facts: FactReviewItem[];
  error: string | null;
}

interface BatchStatus {
  batch_id: string;
  status: "running" | "completed" | "failed";
  total: number;
  done: number;
  progress: number;
  items: BatchItemResult[];
}

interface LinkResult {
  document_id: string;
  equipment_id: string;
  verdict: string;
  warranty_end: string | null;
  days_left: number | null;
}

export function BatchInvoiceUpload() {
  const { t, i18n } = useTranslation(["documents", "enums"]);
  const cache = useQueryClient();
  const inputRef = useRef<HTMLInputElement>(null);

  const [batchId, setBatchId] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selectedEquipment, setSelectedEquipment] = useState<Record<string, string>>({});
  const [linkedVerdicts, setLinkedVerdicts] = useState<Record<string, string>>({});
  const [confirmedFacts, setConfirmedFacts] = useState<Record<string, boolean>>({});

  const ocrQuery = useQuery({
    queryKey: ["ocr-status"],
    queryFn: () => localRequest<OcrStatus>("/import/ocr/status"),
    staleTime: 60000,
  });

  const equipmentQuery = useEquipment();

  const batchQuery = useQuery({
    queryKey: ["invoice-batch", batchId],
    enabled: !!batchId,
    queryFn: () => localRequest<BatchStatus>(`/import/invoices/batch/${batchId!}`),
    refetchInterval: (query) =>
      query.state.data?.status === "running" || !query.state.data ? 500 : false,
  });

  async function startBatch(fileList: FileList | null) {
    if (!fileList || fileList.length === 0 || uploading) return;
    setError(null);
    setUploading(true);
    try {
      const form = new FormData();
      Array.from(fileList).forEach((file) => {
        form.append("files", file);
      });
      const response = await fetch("/api/import/invoices/batch", {
        method: "POST",
        credentials: "same-origin",
        body: form,
      });
      if (!response.ok) {
        let detail: unknown = await response.text();
        if (typeof detail === "string") {
          try {
            const parsed = JSON.parse(detail) as { detail?: string };
            if (parsed?.detail) detail = parsed.detail;
          } catch {
            // Keep plain text.
          }
        }
        throw new ApiError(response.status, detail);
      }
      const data = (await response.json()) as { batch_id: string; total: number };
      setBatchId(data.batch_id);
      await cache.invalidateQueries({ queryKey: ["documents"] });
    } catch (err) {
      setError(
        err instanceof ApiError && typeof err.detail === "string"
          ? err.detail
          : t("batch.errorGeneric")
      );
    } finally {
      setUploading(false);
    }
  }

  async function linkDocument(documentId: string) {
    const equipmentId = selectedEquipment[documentId];
    if (!equipmentId) return;
    const result = await localRequest<LinkResult>(
      `/import/documents/${documentId}/link`,
      "POST",
      { equipment_id: equipmentId }
    );
    setLinkedVerdicts((prev) => ({ ...prev, [documentId]: result.verdict }));
    await cache.invalidateQueries({ queryKey: ["documents"] });
    await cache.invalidateQueries({ queryKey: ["equipment-overview"] });
    await cache.invalidateQueries({ queryKey: ["invoice-batch", batchId] });
  }

  async function confirmFact(factId: string) {
    await localRequest(`/import/facts/${factId}/confirm`, "POST", {});
    setConfirmedFacts((prev) => ({ ...prev, [factId]: true }));
    await cache.invalidateQueries({ queryKey: ["documents"] });
  }

  const allEquipment = Array.isArray(equipmentQuery.data) ? equipmentQuery.data : [];
  const ocr = ocrQuery.data;
  const batch = batchQuery.data;
  const batchStatus = batch?.status;

  useEffect(() => {
    if (batchStatus === "completed" || batchStatus === "failed") {
      void cache.invalidateQueries({ queryKey: ["documents"] });
      void cache.invalidateQueries({ queryKey: ["equipment-overview"] });
    }
  }, [batchId, batchStatus, cache]);

  return (
    <Tile className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <FolderArchive size={22} className="text-accent" aria-hidden="true" />
          <h2 className="text-xl font-semibold">{t("batch.title")}</h2>
        </div>
        {ocr && (
          <Pill
            className={`gap-2 text-xs ${
              ocr.active_engine === "none" ? "bg-warn/20" : "bg-ok/15"
            }`}
          >
            <StatusDot tone={ocr.active_engine === "none" ? "waiting" : "ok"} />
            <ScanText size={14} aria-hidden="true" />
            {t(`batch.ocrActive.${ocr.active_engine}`)}
          </Pill>
        )}
      </div>

      {ocr && (
        <div className="rounded-xl bg-canvas px-4 py-3 text-xs text-muted">
          <p className="font-medium text-ink">{ocr.detail}</p>
          {ocr.fix_hint && <p className="mt-1">{ocr.fix_hint}</p>}
        </div>
      )}

      <label
        htmlFor="batch-invoice-files"
        role="button"
        tabIndex={uploading ? -1 : 0}
        aria-label={t("batch.drop")}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            if (!uploading) inputRef.current?.click();
          }
        }}
        onDragOver={(event) => event.preventDefault()}
        onDrop={(event) => {
          event.preventDefault();
          void startBatch(event.dataTransfer.files);
        }}
        className="flex min-h-32 w-full cursor-pointer flex-col items-center justify-center gap-3 rounded-[20px] border-2 border-dashed border-idle bg-canvas p-5 text-center text-sm font-medium focus-visible:outline-2 focus-visible:outline-accent"
      >
        <FolderArchive size={30} className="text-accent" aria-hidden="true" />
        <span>{t("batch.drop")}</span>
        <input
          ref={inputRef}
          id="batch-invoice-files"
          type="file"
          multiple
          accept=".pdf,.xml,.jpg,.jpeg,.png,.zip"
          aria-label={t("batch.choose")}
          tabIndex={-1}
          disabled={uploading}
          className="sr-only"
          onChange={(event) => {
            void startBatch(event.target.files);
            event.target.value = "";
          }}
        />
      </label>
      <p className="text-xs text-muted">{t("batch.formats")}</p>

      {error && (
        <p role="alert" className="rounded-xl bg-bad/10 px-4 py-3 text-sm text-bad">
          {error}
        </p>
      )}

      {batch && (
        <div className="space-y-3">
          <div className="space-y-1.5" role="status" aria-live="polite">
            <p className="text-sm font-medium">
              {t("batch.progress", {
                done: batch.done,
                total: batch.total,
                progress: batch.progress,
              })}
            </p>
            <div className="h-2 w-full overflow-hidden rounded-full bg-canvas">
              <div
                className="h-full bg-accent transition-all"
                style={{ width: `${batch.progress}%` }}
              />
            </div>
          </div>

          <ul className="divide-y divide-line rounded-xl border border-line">
            {batch.items.map((item, idx) => {
              const docId = item.document_id;
              const verdictAfterLink = docId ? linkedVerdicts[docId] : undefined;
              const isLinked = item.link_status === "linked" || !!verdictAfterLink;
              const prioritized = item.candidate_equipment_ids.length
                ? [
                    ...allEquipment.filter(
                      (eq) => !!eq.id && item.candidate_equipment_ids.includes(eq.id)
                    ),
                    ...allEquipment.filter(
                      (eq) => !eq.id || !item.candidate_equipment_ids.includes(eq.id)
                    ),
                  ]
                : allEquipment;

              return (
                <li key={`${item.filename}-${idx}`} className="space-y-2 p-3 text-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-medium break-all">{item.filename}</span>
                    <div className="flex flex-wrap items-center gap-2">
                      <Pill
                        className={`gap-1.5 text-xs ${
                          item.status === "extracted"
                            ? "bg-ok/15"
                            : item.status === "error" || item.status === "quarantined"
                              ? "bg-bad/15"
                              : "bg-warn/20"
                        }`}
                      >
                        <StatusDot
                          tone={
                            item.status === "extracted"
                              ? "ok"
                              : item.status === "error" || item.status === "quarantined"
                                ? "bad"
                                : "waiting"
                          }
                        />
                        {t(`batch.status.${item.status}`)}
                      </Pill>
                      {item.ocr_engine && item.ocr_engine !== "none" && (
                        <Pill className="bg-canvas text-xs">{item.ocr_engine}</Pill>
                      )}
                    </div>
                  </div>

                  {item.error && <p className="text-xs text-bad">{item.error}</p>}

                  {docId && !item.duplicate && item.status !== "error" && (
                    <div className="flex flex-wrap items-center gap-2 pt-1">
                      {isLinked ? (
                        <Pill className="gap-1.5 bg-ok/15 text-xs">
                          <Link2 size={13} aria-hidden="true" />
                          {verdictAfterLink
                            ? t("batch.linkedVerdict", {
                                verdict: t(`enums:VerdictValue.${verdictAfterLink}`),
                              })
                            : t("batch.linked")}
                        </Pill>
                      ) : (
                        <>
                          <span className="text-xs text-muted">{t("batch.unlinked")}</span>
                          <select
                            aria-label={t("batch.selectEquipment")}
                            value={selectedEquipment[docId] ?? ""}
                            onChange={(event) =>
                              setSelectedEquipment((prev) => ({
                                ...prev,
                                [docId]: event.target.value,
                              }))
                            }
                            className="rounded-lg border border-line bg-surface px-2.5 py-1 text-xs"
                          >
                            <option value="">{t("batch.selectEquipment")}</option>
                            {prioritized.map((eq) => (
                              <option key={eq.id} value={eq.id}>
                                {equipmentLabel(eq)}
                              </option>
                            ))}
                          </select>
                          <Button
                            variant="outline"
                            className="py-1 text-xs"
                            disabled={!selectedEquipment[docId]}
                            onClick={() => void linkDocument(docId)}
                          >
                            {t("batch.linkButton")}
                          </Button>
                        </>
                      )}
                    </div>
                  )}

                  {item.low_confidence_facts.length > 0 && (
                    <div className="space-y-1.5 rounded-lg bg-canvas p-2.5">
                      <p className="text-xs font-semibold text-muted">
                        {t("batch.confirmTitle")}
                      </p>
                      {item.low_confidence_facts.map((fact) => {
                        const isConfirmed = !!confirmedFacts[fact.id];
                        return (
                          <div
                            key={fact.id}
                            className="flex flex-wrap items-center justify-between gap-2 text-xs"
                          >
                            <span>
                              <strong>{fact.field}</strong>: {String(fact.value)}
                              {fact.page ? ` (${t("batch.pageRef", { page: fact.page })})` : ""} ·{" "}
                              {new Intl.NumberFormat(i18n.language, {
                                style: "percent",
                              }).format(fact.confidence)}
                            </span>
                            {isConfirmed ? (
                              <Pill className="gap-1 bg-ok/15 text-xs">
                                <Check size={12} aria-hidden="true" />
                                {t("batch.confirmed")}
                              </Pill>
                            ) : (
                              <Button
                                variant="outline"
                                className="py-1 text-xs"
                                onClick={() => void confirmFact(fact.id)}
                              >
                                {t("batch.confirmButton")}
                              </Button>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </Tile>
  );
}
