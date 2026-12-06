import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { ApiError, client, unwrap } from "@/api/client";
import { Button } from "@/components/ui/button";

const endpoint = "/api/equipment/{equipment_id}/manufacturer-warranty";

function retryAfter(error: ApiError) {
 const body = error.detail as { detail?: { retry_after?: unknown } } | null;
 const seconds = body?.detail?.retry_after;
 return typeof seconds === "number" && seconds > 0 ? seconds : null;
}

export function ManufacturerWarranty({ equipmentId }: { equipmentId: string }) {
 const { t, i18n } = useTranslation("parc", { keyPrefix: "manufacturerWarranty" });
 const cache = useQueryClient();
 const key = ["equipment", equipmentId, "manufacturerWarranty"] as const;
 const params = { path: { equipment_id: equipmentId } };
 const query = useQuery({
  queryKey: key,
  queryFn: async ({ signal }) => unwrap(await client.GET(endpoint, { params, signal })),
  retry: false,
 });
 const check = useMutation({
  mutationFn: async () => unwrap(await client.POST(endpoint, { params })),
  onSuccess: result => { cache.setQueryData(key, result); },
  retry: false,
 });

 const view = query.data;
 const capability = view?.capability;
 const result = view?.last_result;
 const format = (value: string) => new Intl.DateTimeFormat(i18n.language, { dateStyle: "long" }).format(
  new Date(value.length === 10 ? value + "T00:00:00" : value),
 );
 const checked = result ? format(result.checked_at) : "";
 const end = result?.warranty_end ? format(result.warranty_end) : "";
 const seconds = check.error instanceof ApiError && check.error.status === 429 ? retryAfter(check.error) : null;

 return <section className="space-y-3 rounded-2xl border border-line p-4">
  <h3 className="font-semibold">{t("title")}</h3>
  <div className="flex flex-wrap items-center gap-3">
   <Button type="button" variant="outline" disabled={capability?.status !== "available" || check.isPending} onClick={() => check.mutate()}>
    {t(check.isPending ? "checking" : "check")}
   </Button>
   {capability?.manual_url && <a className="text-sm font-medium text-accent underline underline-offset-4" href={capability.manual_url} target="_blank" rel="noreferrer">{t("manual")}</a>}
  </div>
  {query.isPending && <p role="status" className="text-sm text-muted">{t("loading")}</p>}
  {query.isError && <p role="alert" className="text-sm text-muted">{t("loadError")}</p>}
  {capability?.status === "not_configured" && <p className="text-sm text-muted">{t("notConfigured", { variables: capability.missing_variables?.join(", "), source: capability.source })}</p>}
  {capability?.status === "unavailable" && <p className="text-sm text-muted">{t(capability.provider === "hp" ? "unavailableHp" : "unavailableApple")}</p>}
  {capability?.status === "unsupported" && <p className="text-sm text-muted">{t("unsupported")}</p>}
  {capability?.status === "serial_missing" && <p className="text-sm text-muted">{t("serialMissing")}</p>}
  <div aria-live="polite" className="space-y-2 text-sm">
   {result && <>
    <p>{result.status === "covered" && end
     ? t("coveredUntil", { checked, end })
     : result.status === "expired" && end
      ? t("expiredOn", { checked, end })
      : t("checkedStatus", { checked, status: t(`results.${result.status}`) })}</p>
    <p className="text-muted">{t("source", { source: capability?.source })}</p>
   </>}
   {view?.comparison === "mismatch" && view.local_warranty_end && <p className="rounded-lg bg-warn-soft p-2">{t("mismatch", { local: format(view.local_warranty_end) })}</p>}
   {view?.comparison === "local_missing" && <p className="text-muted">{t("localMissing")}</p>}
  </div>
  {check.isError && <p role="alert" className="text-sm text-muted">{check.error instanceof ApiError && check.error.status === 429
   ? (seconds === null ? t("rateLimit") : t("rateLimitFor", { seconds }))
   : t("checkError")}</p>}
 </section>;
}
