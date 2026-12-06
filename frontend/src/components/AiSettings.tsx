import { useId } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { ApiError, localRequest } from "@/api/client";
import { StatusDot } from "@/components/bento/StatusDot";
import { Button } from "@/components/ui/button";
import { useOperator } from "@/operator-state";

type EngineId = "ocr" | "classification" | "chat" | "hcompany" | "ollama";
type Engine = {
  id: EngineId;
  state: "configured" | "missing_key" | "production_only" | "demo_only" | "not_selected" | "local_rules" | "mistral_preferred";
  can_test: boolean;
};
type TestResult = { ok: boolean; status: number | null; message: string };

export function AiSettings() {
  return useOperator().isAdmin ? <AdminAiSettings/> : null;
}

function AdminAiSettings() {
  const { t } = useTranslation("settings");
  const title = useId();
  const query = useQuery({
    queryKey: ["ai-engines"],
    queryFn: ({ signal }) => localRequest<Engine[]>("/settings/ai", "GET", undefined, signal),
    retry: false,
  });
  return <section className="space-y-4 rounded-[20px] border border-line bg-surface p-6" aria-labelledby={title}>
    <header className="space-y-1">
      <h2 id={title} className="text-xl font-bold tracking-tight">{t("ai.title")}</h2>
      <p className="max-w-prose text-sm text-muted">{t("ai.hint")}</p>
    </header>
    {query.isPending && <p role="status">{t("common:loading")}</p>}
    {query.isError && <p role="alert" className="text-bad">{t("ai.loadError")}</p>}
    {query.data && <ul className="divide-y divide-line border-y border-line">
      {query.data.map(engine => <EngineRow key={engine.id} engine={engine}/>)}
    </ul>}
  </section>;
}

function EngineRow({ engine }: { engine: Engine }) {
  const { t } = useTranslation("settings");
  const name = t(`ai.engines.${engine.id}.name`);
  const configure = engine.id === "ollama" ? "ai.configureOllama"
    : engine.id === "hcompany" ? "ai.configureHcompany" : "ai.configureMistral";
  const test = useMutation({
    mutationFn: () => localRequest<TestResult>(`/settings/ai/${engine.id}/test`, "POST"),
  });
  const result = test.data;
  return <li className="space-y-2 py-3">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="space-y-1">
        <h3 className="font-semibold">{name}</h3>
        <p className="text-sm text-muted">{t(`ai.engines.${engine.id}.hint`)}</p>
        <p className="flex items-center gap-2 text-sm">
          <StatusDot tone={engine.state === "configured" ? "waiting" : "idle"}/>
          {t(`ai.states.${engine.state}`)}
        </p>
        {!engine.can_test && <p className="text-sm">
          {t(configure)}
        </p>}
      </div>
      <Button type="button" variant="outline" aria-label={t("ai.testEngine", { engine: name })}
        disabled={!engine.can_test || test.isPending} onClick={() => test.mutate()}>
        {t(test.isPending ? "ai.testing" : "ai.test")}
      </Button>
    </div>
    {result && <p role={result.ok ? "status" : "alert"} className={`break-words text-sm ${result.ok ? "text-ok" : "text-bad"}`}>
      {t(result.ok ? "ai.success" : "ai.failure")} {result.status !== null && `HTTP ${result.status} · `}{result.message}
    </p>}
    {test.isError && <p role="alert" className="text-sm text-bad">
      {t("ai.requestError")} {test.error instanceof ApiError && `HTTP ${test.error.status}`}
    </p>}
  </li>;
}
