import { useId, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { ApiError, localRequest } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useOperator } from "@/operator-state";

type Protocol = "smtp" | "imap";
type Endpoint = { host: string; port: number; security: "starttls" | "ssl"; username: string };
type Config = { smtp: Endpoint; imap: Endpoint; sender: string; folder: string; interval_seconds: number };
type Mailbox = {
  mode: "local" | "gmail" | "smtp_imap" | "error";
  source: "database" | "environment" | null;
  config: Config | null;
  problem: string | null;
  can_save: boolean;
  demo_mode: boolean;
};
type Connection = { ok: boolean; stage: string; detail: string };
type Poll = { messages: unknown[]; replies: number };
const protocols = ["smtp", "imap"] as const;
const defaults: Config = {
  smtp: { host: "", port: 587, security: "starttls", username: "" },
  imap: { host: "", port: 993, security: "ssl", username: "" },
  sender: "", folder: "INBOX", interval_seconds: 300,
};

function errorKey(error: unknown) {
  if (error instanceof ApiError && typeof error.detail === "string") {
    try {
      const { detail } = JSON.parse(error.detail) as { detail?: unknown };
      if (typeof detail === "string") return detail;
    } catch { /* Non-JSON errors use the generic message. */ }
  }
  return "request_failed";
}

export function MailboxSettings() {
  return useOperator().isAdmin ? <AdminMailbox/> : null;
}

function AdminMailbox() {
  const { t } = useTranslation("settings");
  const title = useId();
  const query = useQuery({
    queryKey: ["mailbox"],
    queryFn: () => localRequest<Mailbox>("/mailbox"),
    retry: false,
  });
  return <section className="space-y-4 rounded-[20px] border border-line bg-surface p-6" aria-labelledby={title}>
    <header className="space-y-1">
      <h2 id={title} className="text-xl font-bold tracking-tight">{t("mailbox.title")}</h2>
      <p className="max-w-prose text-sm text-muted">{t("mailbox.hint")}</p>
    </header>
    {query.isPending && <p role="status">{t("common:loading")}</p>}
    {query.isError && <p role="alert" className="text-bad">{t("mailbox.errors.request_failed")}</p>}
    {query.data && <MailboxPanel mailbox={query.data} onSave={query.refetch}/>}
  </section>;
}

function MailboxPanel({ mailbox, onSave }: { mailbox: Mailbox; onSave: () => Promise<unknown> }) {
  const { t } = useTranslation("settings");
  const [busy, setBusy] = useState<"save" | "test" | "poll" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [result, setResult] = useState<Record<Protocol, Connection> | null>(null);
  const [poll, setPoll] = useState<Poll | null>(null);
  const config = mailbox.config ?? defaults;

  async function run(kind: "save" | "test" | "poll", action: () => Promise<void>) {
    setBusy(kind); setError(null); setSaved(false); setResult(null); setPoll(null);
    try { await action(); } catch (err) { setError(errorKey(err)); } finally { setBusy(null); }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const value = (field: string) => String(fields.get(field) ?? "");
    const endpoint = (protocol: Protocol) => ({
      host: value(protocol + "_host").trim(),
      port: Number(value(protocol + "_port")),
      security: value(protocol + "_security"),
      username: value(protocol + "_username").trim(),
    });
    void run("save", async () => {
      await localRequest<Mailbox>("/mailbox", "PUT", {
        smtp: endpoint("smtp"), imap: endpoint("imap"),
        smtp_password: value("smtp_password") || null, imap_password: value("imap_password") || null,
        sender: value("sender").trim(), folder: value("folder"),
        interval_seconds: Number(value("interval_seconds")),
      });
      for (const protocol of protocols) {
        (form.elements.namedItem(protocol + "_password") as HTMLInputElement).value = "";
      }
      await onSave(); setSaved(true);
    });
  }

  const label = "block space-y-1 text-sm font-medium";
  return <>
    <p className="rounded-lg bg-canvas px-3 py-2 text-sm">{t("mailbox.modes." + mailbox.mode)}
      {mailbox.source === "environment" && <> {t("mailbox.environment")}</>}
    </p>
    {mailbox.problem && <p role="alert" className="text-bad">{t("mailbox.errors." + mailbox.problem)}</p>}
    {!mailbox.can_save && <p className="text-sm text-muted">{t("mailbox.errors.missing_secret_key")}</p>}
    {mailbox.mode === "smtp_imap" && mailbox.demo_mode && <p className="text-sm">{t("mailbox.demo")}</p>}
    <form className="space-y-4" onSubmit={submit} key={JSON.stringify(config)}>
      <fieldset disabled={busy !== null || !mailbox.can_save} className="space-y-4">
        <div className="grid gap-3 md:grid-cols-2">
          {protocols.map(protocol => <fieldset key={protocol} className="min-w-0 space-y-3 rounded-lg border border-line p-3">
            <legend className="px-2 font-semibold">{t("mailbox." + protocol)}</legend>
            <label className={label}>{t("mailbox.host")}<Input name={protocol + "_host"} defaultValue={config[protocol].host} required maxLength={253}/></label>
            <div className="grid grid-cols-[minmax(4.5rem,1fr)_minmax(7rem,2fr)] gap-2">
              <label className={label}>{t("mailbox.port")}<Input name={protocol + "_port"} type="number" min={1} max={65535} required defaultValue={config[protocol].port}/></label>
              <label className={label}>{t("mailbox.security")}
                <select name={protocol + "_security"} defaultValue={config[protocol].security} className="h-9 w-full rounded-md border border-line bg-surface px-2">
                  <option value="starttls">{t("mailbox.starttls")}</option>
                  <option value="ssl">{t("mailbox.ssl")}</option>
                </select>
              </label>
            </div>
            <label className={label}>{t("mailbox.username")}<Input name={protocol + "_username"} autoComplete="off" defaultValue={config[protocol].username} required maxLength={512}/></label>
            <label className={label}>{t("mailbox.password")}
              <Input name={protocol + "_password"} type="password" autoComplete="new-password" required={mailbox.source !== "database"} maxLength={2048}/>
            </label>
          </fieldset>)}
        </div>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <label className={label}>{t("mailbox.sender")}<Input name="sender" type="email" defaultValue={config.sender} placeholder={t("mailbox.senderDefault")} maxLength={254}/></label>
          <label className={label}>{t("mailbox.folder")}<Input name="folder" defaultValue={config.folder} required maxLength={255}/></label>
          <label className={label}>{t("mailbox.interval")}<Input name="interval_seconds" type="number" min={0} max={86400} required defaultValue={config.interval_seconds}/></label>
        </div>
        <p className="text-sm text-muted">{t("mailbox.savedOnly")}</p>
        <Button>{t("mailbox.save")}</Button>
      </fieldset>
    </form>
    <div className="flex flex-wrap gap-2">
      <Button type="button" variant="outline" disabled={busy !== null || mailbox.mode !== "smtp_imap"} onClick={() => void run("test", async () => {
        setResult(await localRequest<Record<Protocol, Connection>>("/mailbox/test", "POST"));
      })}>{t("mailbox.test")}</Button>
      <Button type="button" variant="outline" disabled={busy !== null || mailbox.mode !== "smtp_imap"} onClick={() => void run("poll", async () => {
        setPoll(await localRequest<Poll>("/mailbox/poll", "POST"));
      })}>{t("mailbox.poll")}</Button>
    </div>
    {busy && <p role="status">{t("mailbox.working")}</p>}
    {saved && <p role="status">{t("mailbox.saved")}</p>}
    {error && <p role="alert" className="text-bad">{t(["mailbox.errors." + error, "mailbox.errors.request_failed"])}</p>}
    {result && <dl aria-live="polite" className="grid gap-3 text-sm md:grid-cols-2">
      {protocols.map(protocol => <div key={protocol} className="min-w-0 border-l-2 border-line pl-3">
        <dt className="font-semibold">{t("mailbox." + protocol)}: {t(result[protocol].ok ? "mailbox.ok" : "mailbox.failed")}</dt>
        <dd className="break-words text-muted">{t("mailbox.stage." + result[protocol].stage)}: {result[protocol].detail}</dd>
      </div>)}
    </dl>}
    {poll && <p role="status">{t("mailbox.pollResult", { messages: poll.messages.length, replies: poll.replies })}</p>}
  </>;
}
