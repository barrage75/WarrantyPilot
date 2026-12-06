import { useRef, useState } from "react";
import { Download, FileSpreadsheet, UploadCloud, X } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Tile } from "@/components/bento/Tile";
import { Pill } from "@/components/bento/Pill";
import { StatusDot } from "@/components/bento/StatusDot";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/api/client";

type ImportKind = "equipment" | "people";

interface ParseResponse {
  filename: string;
  kind: ImportKind;
  headers: string[];
  sample_rows: string[][];
  total_rows: number;
  suggested_mapping: Record<string, string>;
  target_fields: string[];
  required_fields: string[];
}

interface PreviewRow {
  row_number: number;
  status: "valid" | "duplicate" | "error";
  errors: string[];
  warnings: string[];
  data: Record<string, unknown>;
}

interface PreviewResponse {
  kind: ImportKind;
  total_rows: number;
  valid_count: number;
  duplicate_count: number;
  error_count: number;
  rows: PreviewRow[];
}

interface CommitResponse {
  kind: ImportKind;
  total_rows: number;
  created: number;
  duplicates: number;
  errors: number;
  created_ids: string[];
  rows: PreviewRow[];
  warranty_summary: Record<string, number>;
}

async function postForm<T>(path: string, form: FormData): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method: "POST",
    credentials: "same-origin",
    body: form,
  });
  if (!response.ok) {
    let detail: unknown = await response.text();
    if (typeof detail === "string") {
      try {
        const parsed = JSON.parse(detail) as { detail?: string };
        if (parsed && typeof parsed.detail === "string") detail = parsed.detail;
      } catch {
        // Keep plain text detail.
      }
    }
    throw new ApiError(response.status, detail);
  }
  return response.json() as Promise<T>;
}

export function FleetImportWizard({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation(["parc", "enums"]);
  const cache = useQueryClient();
  const inputRef = useRef<HTMLInputElement>(null);

  const [kind, setKind] = useState<ImportKind>("equipment");
  const [step, setStep] = useState<1 | 2 | 3>(1);
  const [file, setFile] = useState<File | null>(null);
  const [parsed, setParsed] = useState<ParseResponse | null>(null);
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [preview, setPreview] = useState<PreviewResponse | null>(null);
  const [report, setReport] = useState<CommitResponse | null>(null);
  const [busy, setBusy] = useState<"parse" | "preview" | "commit" | null>(null);
  const [error, setError] = useState<string | null>(null);

  function reset(nextKind?: ImportKind) {
    if (nextKind) setKind(nextKind);
    setStep(1);
    setFile(null);
    setParsed(null);
    setMapping({});
    setPreview(null);
    setReport(null);
    setError(null);
  }

  function extractError(err: unknown): string {
    if (err instanceof ApiError && typeof err.detail === "string" && err.detail.trim()) {
      return err.detail;
    }
    return t("import.errorGeneric");
  }

  async function handleFile(selected?: File) {
    if (!selected || busy) return;
    setError(null);
    setBusy("parse");
    try {
      const form = new FormData();
      form.append("file", selected);
      form.append("kind", kind);
      const data = await postForm<ParseResponse>("/import/parse", form);
      setFile(selected);
      setParsed(data);
      setMapping(data.suggested_mapping);
      setStep(2);
    } catch (err) {
      setError(extractError(err));
    } finally {
      setBusy(null);
    }
  }

  async function handlePreview() {
    if (!file || busy) return;
    setError(null);
    setBusy("preview");
    try {
      const form = new FormData();
      form.append("file", file);
      form.append("kind", kind);
      form.append("mapping", JSON.stringify(mapping));
      const data = await postForm<PreviewResponse>("/import/preview", form);
      setPreview(data);
      setStep(3);
    } catch (err) {
      setError(extractError(err));
    } finally {
      setBusy(null);
    }
  }

  async function handleCommit() {
    if (!file || busy) return;
    setError(null);
    setBusy("commit");
    try {
      const form = new FormData();
      form.append("file", file);
      form.append("kind", kind);
      form.append("mapping", JSON.stringify(mapping));
      const data = await postForm<CommitResponse>("/import/commit", form);
      setReport(data);
      await cache.invalidateQueries({ queryKey: ["equipment-overview"] });
      await cache.invalidateQueries({ queryKey: ["equipment"] });
      await cache.invalidateQueries({ queryKey: ["people"] });
    } catch (err) {
      setError(extractError(err));
    } finally {
      setBusy(null);
    }
  }

  function rowSummary(row: PreviewRow): string {
    const d = row.data;
    if (kind === "equipment") {
      return [d.brand, d.model, d.serial].filter(Boolean).join(" · ");
    }
    return [d.name, d.email, d.role].filter(Boolean).join(" · ");
  }

  return (
    <Tile className="space-y-5 border-accent/40" aria-label={t("import.title")}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <FileSpreadsheet size={22} className="text-accent" aria-hidden="true" />
          <h2 className="text-lg font-semibold">{t("import.title")}</h2>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" className="py-1.5 text-xs" asChild>
            <a href={`/api/import/templates/${kind}`} download>
              <Download size={15} className="mr-1.5" aria-hidden="true" />
              {t("import.downloadTemplate")}
            </a>
          </Button>
          <Button
            variant="outline"
            className="px-2.5 py-1.5"
            aria-label={t("import.close")}
            onClick={onClose}
          >
            <X size={16} aria-hidden="true" />
          </Button>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div role="group" aria-label={t("import.title")} className="flex flex-wrap gap-2">
          {(["equipment", "people"] as const).map((item) => (
            <button
              key={item}
              type="button"
              aria-pressed={kind === item}
              onClick={() => reset(item)}
              className={`min-h-9 rounded-full px-3.5 py-1.5 text-sm font-medium transition-colors ${
                kind === item
                  ? "bg-accent text-white"
                  : "bg-canvas text-ink hover:bg-accent-soft"
              }`}
            >
              {t(item === "equipment" ? "import.kindEquipment" : "import.kindPeople")}
            </button>
          ))}
        </div>

        <ol className="flex flex-wrap items-center gap-2 text-xs font-medium">
          {([1, 2, 3] as const).map((n) => (
            <li
              key={n}
              className={`rounded-full px-3 py-1 ${
                step === n
                  ? "bg-accent text-white"
                  : step > n
                    ? "bg-ok/15 text-ink"
                    : "bg-canvas text-muted"
              }`}
            >
              {t(`import.step${n}`)}
            </li>
          ))}
        </ol>
      </div>

      {error && (
        <p role="alert" className="rounded-xl bg-bad/10 px-4 py-3 text-sm text-bad">
          {error}
        </p>
      )}

      {step === 1 && (
        <div className="space-y-3">
          <label
            htmlFor="fleet-import-file"
            role="button"
            tabIndex={busy ? -1 : 0}
            aria-label={t("import.drop")}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                if (!busy) inputRef.current?.click();
              }
            }}
            onDragOver={(event) => event.preventDefault()}
            onDrop={(event) => {
              event.preventDefault();
              void handleFile(event.dataTransfer.files[0]);
            }}
            className="flex min-h-36 w-full cursor-pointer flex-col items-center justify-center gap-3 rounded-2xl border-2 border-dashed border-idle bg-canvas p-6 text-center text-sm font-medium focus-visible:outline-2 focus-visible:outline-accent"
          >
            <UploadCloud size={32} className="text-accent" aria-hidden="true" />
            <span>{busy === "parse" ? t("import.parsing") : t("import.drop")}</span>
            <input
              ref={inputRef}
              id="fleet-import-file"
              type="file"
              accept=".csv,.xlsx"
              aria-label={t("import.chooseFile")}
              tabIndex={-1}
              disabled={!!busy}
              className="sr-only"
              onChange={(event) => {
                void handleFile(event.target.files?.[0]);
                event.target.value = "";
              }}
            />
          </label>
          <p className="text-xs text-muted">{t("import.formats")}</p>
        </div>
      )}

      {step === 2 && parsed && (
        <div className="space-y-4">
          <p className="text-sm text-muted">
            {t("import.mappingHelp", { count: parsed.total_rows })}
          </p>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {parsed.target_fields.map((fieldName) => {
              const required = parsed.required_fields.includes(fieldName);
              const selectId = `map-${fieldName}`;
              return (
                <label key={fieldName} htmlFor={selectId} className="space-y-1 text-sm">
                  <span className="flex items-center gap-1.5 font-medium">
                    <span>{t(`import.fields.${fieldName}`)}</span>
                    {required && (
                      <span className="rounded bg-accent-soft px-1.5 py-0.5 text-[11px] text-accent">
                        {t("import.required")}
                      </span>
                    )}
                  </span>
                  <select
                    id={selectId}
                    value={mapping[fieldName] ?? ""}
                    onChange={(event) => {
                      const val = event.target.value;
                      setMapping((prev) => {
                        const next = { ...prev };
                        if (val) next[fieldName] = val;
                        else delete next[fieldName];
                        return next;
                      });
                    }}
                    className="w-full rounded-xl border border-line bg-surface px-3 py-2 text-sm"
                  >
                    <option value="">{t("import.ignoreColumn")}</option>
                    {parsed.headers.map((header) => (
                      <option key={header} value={header}>
                        {header}
                      </option>
                    ))}
                  </select>
                </label>
              );
            })}
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3 pt-2">
            <Button variant="outline" onClick={() => setStep(1)} disabled={!!busy}>
              {t("import.back")}
            </Button>
            <Button onClick={() => void handlePreview()} disabled={!!busy}>
              {busy === "preview" ? t("import.previewing") : t("import.previewButton")}
            </Button>
          </div>
        </div>
      )}

      {step === 3 && preview && !report && (
        <div className="space-y-4">
          <div className="flex flex-wrap gap-2">
            <Pill className="gap-2 bg-ok/15">
              <StatusDot tone="ok" />
              {t("import.validCount", { count: preview.valid_count })}
            </Pill>
            <Pill className="gap-2 bg-warn/20">
              <StatusDot tone="waiting" />
              {t("import.duplicateCount", { count: preview.duplicate_count })}
            </Pill>
            <Pill className="gap-2 bg-bad/15">
              <StatusDot tone="bad" />
              {t("import.errorCount", { count: preview.error_count })}
            </Pill>
          </div>

          <div className="max-h-72 overflow-auto rounded-xl border border-line">
            <table className="w-full text-left text-sm">
              <thead className="bg-canvas text-xs text-muted">
                <tr>
                  <th className="px-3 py-2">{t("import.rowColumn")}</th>
                  <th className="px-3 py-2">{t("import.statusColumn")}</th>
                  <th className="px-3 py-2">{t("import.summaryColumn")}</th>
                  <th className="px-3 py-2">{t("import.detailsColumn")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line">
                {preview.rows.slice(0, 50).map((row) => (
                  <tr key={row.row_number}>
                    <td className="px-3 py-2 font-mono text-xs">{row.row_number}</td>
                    <td className="px-3 py-2">
                      <Pill
                        className={`gap-1.5 text-xs ${
                          row.status === "valid"
                            ? "bg-ok/15"
                            : row.status === "duplicate"
                              ? "bg-warn/20"
                              : "bg-bad/15"
                        }`}
                      >
                        <StatusDot
                          tone={
                            row.status === "valid"
                              ? "ok"
                              : row.status === "duplicate"
                                ? "waiting"
                                : "bad"
                          }
                        />
                        {t(`import.rowStatus.${row.status}`)}
                      </Pill>
                    </td>
                    <td className="px-3 py-2">{rowSummary(row)}</td>
                    <td className="px-3 py-2 text-xs text-muted">
                      {[...row.errors, ...row.warnings].join(" · ") || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 pt-2">
            <Button variant="outline" onClick={() => setStep(2)} disabled={!!busy}>
              {t("import.back")}
            </Button>
            <Button
              onClick={() => void handleCommit()}
              disabled={!!busy || preview.valid_count === 0}
            >
              {busy === "commit"
                ? t("import.committing")
                : t("import.commitButton", { count: preview.valid_count })}
            </Button>
          </div>
        </div>
      )}

      {report && (
        <div role="status" className="space-y-4 rounded-2xl bg-canvas p-4">
          <h3 className="font-semibold">{t("import.reportTitle")}</h3>
          <div className="flex flex-wrap gap-2">
            <Pill className="gap-2 bg-ok/15">
              <StatusDot tone="ok" />
              {t("import.reportCreated", { count: report.created })}
            </Pill>
            <Pill className="gap-2 bg-warn/20">
              <StatusDot tone="waiting" />
              {t("import.reportDuplicates", { count: report.duplicates })}
            </Pill>
            <Pill className="gap-2 bg-bad/15">
              <StatusDot tone="bad" />
              {t("import.reportErrors", { count: report.errors })}
            </Pill>
          </div>

          {Object.keys(report.warranty_summary).length > 0 && (
            <div className="space-y-2">
              <p className="text-xs font-medium text-muted">
                {t("import.warrantySummaryTitle")}
              </p>
              <div className="flex flex-wrap gap-2">
                {Object.entries(report.warranty_summary).map(([verdictKey, count]) => (
                  <Pill key={verdictKey} className="bg-surface text-xs">
                    {t(`enums:VerdictValue.${verdictKey}`)} · {count}
                  </Pill>
                ))}
              </div>
            </div>
          )}

          <div>
            <Button variant="outline" className="py-1.5 text-xs" onClick={() => reset()}>
              {t("import.newImport")}
            </Button>
          </div>
        </div>
      )}
    </Tile>
  );
}
