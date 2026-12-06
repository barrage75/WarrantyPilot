import type { ComponentProps } from "react";
import { useTranslation } from "react-i18next";
import { Input } from "@/components/ui/input";

export function AccountField({ label, ...props }: ComponentProps<typeof Input> & { label: string }) {
 return <label className="block space-y-1.5 text-sm font-medium"><span>{label}</span><Input required {...props}/></label>;
}

export function NewPassword({ name = "password" }: { name?: string }) {
 const { t } = useTranslation("workspace");
 return <div className="space-y-1.5"><AccountField name={name} label={t("newPassword")} type="password" minLength={15} maxLength={256} autoComplete="new-password"/><p className="text-xs text-muted">{t("passwordHelp")}</p></div>;
}
