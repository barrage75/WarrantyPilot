import { lazy, Suspense } from "react";
import { useTranslation } from "react-i18next";
import { OperatorProvider } from "./operator";
import "./i18n";

const Shell = lazy(() => import("./Shell"));

export default function App() {
 const { t } = useTranslation();
 return <OperatorProvider><Suspense fallback={<p role="status" className="p-6">{t("loading")}</p>}><Shell/></Suspense></OperatorProvider>;
}
