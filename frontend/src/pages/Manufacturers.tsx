import { useQuery } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { useTranslation } from "react-i18next";
import { localRequest } from "@/api/client";

type Contact = { value: string; source_url: string };
type Terms = { fields: string[]; source_url: string };
type Product = { name: string; months: number | null; qualifier: string | null; source_url: string };
type Manufacturer = {
 id: string; brand: string; consulted_on: string; products: Product[]; exclusions: Terms | null;
 proof: Terms | null; extensions: Contact[]; portal: Contact | null; form: Contact | null;
 email: Contact | null; phone: Contact | null;
};
const channels = ["portal", "form", "email", "phone"] as const;
const linkStyle = "break-words font-medium text-accent-strong underline underline-offset-2";

function Source({ url }: { url: string }) {
 const { t } = useTranslation("manufacturers");
 return <a href={url} target="_blank" rel="noreferrer" className={linkStyle}>{t("source")}</a>;
}

function ManufacturerRow({ manufacturer: item }: { manufacturer: Manufacturer }) {
 const { t, i18n } = useTranslation("manufacturers");
 const date = new Intl.DateTimeFormat(i18n.language, { dateStyle: "long", timeZone: "UTC" }).format(new Date(item.consulted_on));
 return <li>
  <details className="group border-b border-line last:border-line">
   <summary className="flex cursor-pointer list-none items-center justify-between gap-4 px-4 py-4 text-lg font-semibold hover:bg-accent-soft sm:px-6 [&::-webkit-details-marker]:hidden">
    {item.brand}<ChevronDown size={18} aria-hidden="true" className="shrink-0 text-muted group-open:rotate-180"/>
   </summary>
   <div className="grid gap-6 px-4 pb-6 pt-2 text-sm sm:px-6 md:grid-cols-[1.25fr_1fr]">
    <div className="space-y-4">
     <h3 className="text-base font-semibold">{t("models")}</h3>
     <ul className="space-y-2">
      {item.products.map(product => <li key={product.name} className="border-b border-line pb-2">
       <strong className="block">{product.name}</strong>
       <span className="text-muted">
        {product.months === null ? product.qualifier ? t("qualifier." + product.qualifier) : t("verify") : t("months", { count: product.months })}
        {product.months !== null && product.qualifier && <> ({t("qualifier." + product.qualifier)})</>}
       </span>{" "}<Source url={product.source_url}/>
      </li>)}
     </ul>
     <h3 className="text-base font-semibold">{t("extensions")}</h3>
     {item.extensions.length ? <ul className="space-y-1">{item.extensions.map(extension => <li key={extension.value}>
      {extension.value}{" "}<Source url={extension.source_url}/>
     </li>)}</ul> : <p>{t("verify")}</p>}
    </div>
    <div className="min-w-0 space-y-4">
     <h3 className="text-base font-semibold">{t("channels")}</h3>
     <dl className="space-y-2">
      {channels.map(key => {
       const contact = item[key];
       const href = contact && (key === "email" ? "mailto:" + contact.value : key === "phone" ? "tel:" + contact.value.replace(/[^+\d]/g, "") : contact.value);
       return <div key={key}><dt className="font-semibold">{t(key)}</dt><dd>
        {contact && href ? <><a href={href} className={linkStyle} target={key === "form" || key === "portal" ? "_blank" : undefined} rel="noreferrer">
         {key === "form" || key === "portal" ? new URL(href).hostname : contact.value}
        </a>{" "}<Source url={contact.source_url}/></> : <span className="text-muted">{t("verify")}</span>}
       </dd></div>;
      })}
     </dl>
     {(["proof", "exclusions"] as const).map(key => <div key={key}>
      <h3 className="font-semibold">{t(key)}</h3>
      {item[key] ? <p>{item[key].fields.map(field => t("terms." + field)).join(", ")}{" "}<Source url={item[key].source_url}/></p> : <p className="text-muted">{t("verify")}</p>}
     </div>)}
    </div>
    <p className="text-muted md:col-span-2">{t("consulted", { date })}</p>
   </div>
  </details>
 </li>;
}

export default function Manufacturers() {
 const { t } = useTranslation("manufacturers");
 const catalogue = useQuery({ queryKey: ["manufacturers"], queryFn: () => localRequest<Manufacturer[]>("/manufacturers") });
 return <section className="space-y-5">
  <header className="space-y-2">
   <h1 className="text-3xl font-semibold tracking-tight">{t("title")}</h1>
   <p className="max-w-[70ch] text-muted">{t("intro")}</p>
  </header>
  <p className="max-w-[80ch] border-l-2 border-accent px-4 py-1 text-sm text-muted">{t("caution")}</p>
  {catalogue.isPending && <p role="status">{t("loading")}</p>}
  {catalogue.isError && <p role="alert">{t("error")}</p>}
  {catalogue.data?.length === 0 && <p>{t("empty")}</p>}
  {!!catalogue.data?.length && <ul className="overflow-hidden rounded-2xl border border-line bg-surface">
   {catalogue.data.map(item => <ManufacturerRow key={item.id} manufacturer={item}/>)}
  </ul>}
 </section>;
}
