import type { FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Building2 } from "lucide-react";
import { localRequest } from "@/api/client";
import { Button } from "@/components/ui/button";
import verticalLogo from "@/assets/brand/warranty-logo-vertical.webp";
import { sessionKey, type SessionUser } from "@/operator-state";
import { AccountField, NewPassword } from "./AccountFields";
import { accountError, formValues } from "./form";

export function ProductionLogin() {
 const { t, i18n } = useTranslation("workspace");
 const cache = useQueryClient();
 const state = useQuery({ queryKey: ["auth", "workspace"], queryFn: () => localRequest<{ setup_required: boolean }>("/auth/workspace"), retry: false });
 const setup = state.data?.setup_required;
 const login = useMutation({
  mutationFn: (values: Record<string, string | null>) => localRequest<SessionUser>(setup ? "/auth/workspace" : "/auth/sign-in", "POST", values),
  onSuccess: user => cache.setQueryData(sessionKey, user),
 });
 function submit(event: FormEvent<HTMLFormElement>) {
  event.preventDefault();
  const values = formValues(event.currentTarget);
  login.mutate(setup ? { ...values, siren: values.siren.trim() || null } : values);
 }
 return <main className="grid min-h-screen place-items-center bg-canvas p-4 sm:p-8">
  <div className="w-full max-w-4xl overflow-hidden rounded-3xl border border-line bg-surface md:grid md:grid-cols-[minmax(0,1fr)_minmax(0,1.55fr)]">
   <header className="flex flex-col items-start justify-between gap-8 border-b border-line bg-accent/5 p-6 md:border-b-0 md:border-r md:p-10">
    <img src={verticalLogo} alt={t("common:product")} className="h-16 w-auto"/>
    <div><Building2 aria-hidden="true" className="mb-3 text-accent"/><h1 className="text-3xl font-bold tracking-tight">{t(setup ? "setupTitle" : "loginTitle")}</h1><p className="mt-3 max-w-xs text-sm leading-relaxed text-muted">{t(setup ? "setupIntro" : "loginIntro")}</p></div>
    <label className="flex items-center gap-3 text-sm">{t("common:language")} <select className="rounded-xl border border-line bg-surface px-2 py-1.5" value={i18n.language} onChange={event => void i18n.changeLanguage(event.target.value)}><option value="fr">{t("common:fr")}</option><option value="en">{t("common:en")}</option></select></label>
   </header>
   <div className="p-6 sm:p-8 md:p-10">
    {state.isPending && <p role="status">{t("common:loading")}</p>}
    {state.isError && <p role="alert" className="text-bad">{t("requestError")}</p>}
    {state.data && <form onSubmit={submit} className="space-y-5" key={String(setup)}>
     {setup && <fieldset className="space-y-3 border-b border-line pb-5">
      <legend className="mb-3 font-semibold">{t("companySection")}</legend>
      <AccountField label={t("companyName")} name="company_name" maxLength={160} autoComplete="organization"/>
      <AccountField label={t("domain")} name="email_domain" maxLength={253} autoCapitalize="none" spellCheck={false}/>
      <AccountField label={t("siren")} name="siren" maxLength={9} pattern="[0-9]{9}" inputMode="numeric" required={false}/>
     </fieldset>}
     <fieldset className="space-y-3">
      {setup && <legend className="mb-3 font-semibold">{t("adminSection")}</legend>}
      {setup && <AccountField label={t("name")} name="name" maxLength={160} autoComplete="name"/>}
      <AccountField label={t("email")} name="email" type="email" maxLength={254} autoComplete="username"/>
      {setup ? <NewPassword/> : <AccountField label={t("common:password")} name="password" type="password" maxLength={256} autoComplete="current-password"/>}
     </fieldset>
     {setup && <div className="space-y-1.5"><AccountField label={t("setupKey")} name="setup_key" type="password" maxLength={512} autoComplete="off"/><p className="text-xs text-muted">{t("setupKeyHelp")}</p></div>}
     {login.isError && <p role="alert" className="text-sm text-bad">{t(accountError(login.error, { 401: "common:loginFailed", 403: "setupKeyError", 409: "setupConflict", 429: "rateLimited" }))}</p>}
     <Button disabled={login.isPending}>{t(setup ? "setupButton" : "common:login")}</Button>
    </form>}
   </div>
  </div>
 </main>;
}
