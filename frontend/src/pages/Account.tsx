import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { KeyRound, Users } from "lucide-react";
import { localRequest } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Tile } from "@/components/bento/Tile";
import { useOperator } from "@/operator-state";
import { AccountField, NewPassword } from "@/workspace/AccountFields";
import { accountError, formValues } from "@/workspace/form";

type Role = "admin" | "operator";
type User = { person_id: string; name: string; email: string; role: Role; active: boolean };

function PasswordForm() {
 const { t } = useTranslation("workspace");
 const cache = useQueryClient();
 const change = useMutation({
  mutationFn: (values: Record<string, string>) => localRequest<void>("/auth/password", "PUT", values),
  onSuccess: () => { cache.clear(); cache.setQueryData(["auth", "me"], null); },
 });
 return <Tile className="space-y-4">
  <h2 className="flex items-center gap-2 text-xl font-semibold"><KeyRound size={19} aria-hidden="true"/>{t("changePassword")}</h2>
  <p className="text-sm text-muted">{t("changeHelp")}</p>
  <form className="max-w-md space-y-4" onSubmit={event => { event.preventDefault(); change.mutate(formValues(event.currentTarget)); }}>
   <AccountField label={t("currentPassword")} name="current_password" type="password" autoComplete="current-password" maxLength={256}/>
   <NewPassword name="new_password"/>
   {change.isError && <p role="alert" className="text-sm text-bad">{t(accountError(change.error, { 401: "currentPasswordError" }))}</p>}
   <Button disabled={change.isPending}>{t("changePassword")}</Button>
  </form>
 </Tile>;
}

function RoleSelect({ value, disabled, label, onChange }: { value?: Role; disabled?: boolean; label: string; onChange?: (role: Role) => void }) {
 const { t } = useTranslation("workspace");
 return <label className="block space-y-1.5 text-sm font-medium"><span>{label}</span><select name="role" value={value} defaultValue={value === undefined ? "operator" : undefined} disabled={disabled} onChange={onChange ? event => onChange(event.target.value as Role) : undefined} className="block min-h-10 w-full rounded-xl border border-line bg-surface px-3 py-2">
  <option value="operator">{t("common:roles.operator")}</option><option value="admin">{t("common:roles.admin")}</option>
 </select></label>;
}

function UserRow({ user, own }: { user: User; own: boolean }) {
 const { t } = useTranslation("workspace");
 const cache = useQueryClient();
 const [draft, setDraft] = useState({ role: user.role, active: user.active });
 const update = useMutation({
  mutationFn: () => localRequest<void>(`/auth/users/${user.person_id}`, "PUT", draft),
  onSuccess: () => cache.invalidateQueries({ queryKey: ["auth", "users"] }),
 });
 return <li className="border-b border-line py-4 last:border-b-0">
  <div className="flex flex-wrap items-start justify-between gap-4">
   <div className="min-w-0 [overflow-wrap:anywhere]"><p className="font-semibold">{user.name}</p><p className="text-sm text-muted">{user.email}</p><p className="mt-1 text-xs text-muted">{t(user.active ? "active" : "disabled")} · {t("common:roles." + user.role)}{own && ` · ${t("you")}`}</p></div>
   {!own && <form className="flex flex-wrap items-end gap-3" onSubmit={event => { event.preventDefault(); update.mutate(); }}>
    <RoleSelect label={t("roleFor", { name: user.name })} value={draft.role} disabled={update.isPending} onChange={role => setDraft({ ...draft, role })}/>
    <label className="flex min-h-10 items-center gap-2 text-sm"><input type="checkbox" checked={draft.active} disabled={update.isPending} onChange={event => setDraft({ ...draft, active: event.target.checked })}/>{t("enableFor", { name: user.name })}</label>
    <Button variant="outline" disabled={update.isPending || (draft.role === user.role && draft.active === user.active)}>{t("common:save")}</Button>
   </form>}
  </div>
  {update.isError && <p role="alert" className="mt-2 text-sm text-bad">{t(accountError(update.error))}</p>}
 </li>;
}

function UserAdmin({ personId }: { personId: string }) {
 const { t } = useTranslation("workspace");
 const cache = useQueryClient();
 const users = useQuery({ queryKey: ["auth", "users"], queryFn: () => localRequest<User[]>("/auth/users") });
 const create = useMutation({
  mutationFn: (values: Record<string, string>) => localRequest<User>("/auth/users", "POST", values),
  onSuccess: () => cache.invalidateQueries({ queryKey: ["auth", "users"] }),
 });
 function submit(event: FormEvent<HTMLFormElement>) {
  event.preventDefault();
  const form = event.currentTarget;
  create.mutate(formValues(form), { onSuccess: () => form.reset() });
 }
 return <Tile className="space-y-5">
  <h2 className="flex items-center gap-2 text-xl font-semibold"><Users size={19} aria-hidden="true"/>{t("users")}</h2>
  {users.isPending && <p role="status">{t("common:loading")}</p>}
  {users.isError && <p role="alert" className="text-bad">{t("requestError")}</p>}
  {users.data && <ul>{users.data.map(user => <UserRow key={`${user.person_id}:${user.role}:${user.active}`} user={user} own={user.person_id === personId}/>)}</ul>}
  <form onSubmit={submit} className="space-y-4 border-t border-line pt-5">
   <h3 className="font-semibold">{t("createUser")}</h3>
   <p className="text-sm text-muted">{t("createHelp")}</p>
   <div className="grid gap-4 sm:grid-cols-2">
    <AccountField label={t("name")} name="name" maxLength={160} autoComplete="off"/>
    <AccountField label={t("email")} name="email" type="email" maxLength={254} autoComplete="off"/>
    <NewPassword/>
    <RoleSelect label={t("role")}/>
   </div>
   {create.isError && <p role="alert" className="text-sm text-bad">{t(accountError(create.error, { 409: "duplicateEmail" }))}</p>}
   {create.isSuccess && <p role="status" className="text-sm text-ok">{t("created")}</p>}
   <Button disabled={create.isPending}>{t("createUser")}</Button>
  </form>
 </Tile>;
}

export default function Account() {
 const { t } = useTranslation("workspace");
 const { user, personId, isAdmin } = useOperator();
 return <div className="space-y-5"><header className="space-y-2"><h1 className="text-3xl font-bold tracking-tight">{t("title")}</h1><p className="text-muted">{user?.workspace}</p></header>
  <PasswordForm/>
  {isAdmin && <UserAdmin personId={personId}/>}
 </div>;
}
