import { afterEach, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import i18n from "@/i18n";
import { renderWithApi, sessionUser, stubHttp } from "@/test/http";
import { MailboxSettings } from "./MailboxSettings";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("does not request mailbox settings for non-admins", () => {
  const calls = stubHttp(() => undefined);
  renderWithApi(<MailboxSettings/>, "/", { ...sessionUser, role: "operator" });
  expect(screen.queryByRole("heading")).not.toBeInTheDocument();
  expect(calls).toHaveLength(0);
});

it("saves passwords without repopulating them and shows the per-protocol test and poll results", async () => {
  await i18n.changeLanguage("fr");
  const config = {
    smtp: { host: "smtp.company.test", port: 587, security: "starttls", username: "company" },
    imap: { host: "imap.company.test", port: 993, security: "ssl", username: "company" },
    sender: "claims@company.test", folder: "INBOX", interval_seconds: 300,
  };
  const view = { mode: "smtp_imap", source: "database", config, can_save: true };
  const calls = stubHttp(call => {
    if (call.path === "/api/mailbox") return Response.json(view);
    if (call.path === "/api/mailbox/test") return Response.json({
      smtp: { ok: false, stage: "login", detail: "SMTPAuthenticationError: 535 invalid login" },
      imap: { ok: true, stage: "folder", detail: "OK LOGIN complete" },
    });
    if (call.path === "/api/mailbox/poll") return Response.json({ replies: 1, messages: [{}] });
  });
  renderWithApi(<MailboxSettings/>);
  const smtp = await screen.findByRole("group", { name: "SMTP · Envoi" });
  const password = within(smtp).getByLabelText("Mot de passe");
  expect(password).toHaveValue("");
  await userEvent.type(password, "local-test-only");
  await userEvent.click(screen.getByRole("button", { name: "Enregistrer la boîte e-mail" }));
  expect(await screen.findByText("Réglages de la boîte e-mail enregistrés.")).toBeInTheDocument();
  const save = calls.find(call => call.method === "PUT");
  expect(save?.body).toEqual({ ...config, smtp_password: "local-test-only", imap_password: null });
  expect(password).toHaveValue("");
  await userEvent.click(screen.getByRole("button", { name: "Tester la connexion" }));
  expect(await screen.findByText("Authentification: SMTPAuthenticationError: 535 invalid login")).toBeInTheDocument();
  expect(screen.getByText("IMAP · Réception: Connecté")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Relever maintenant" }));
  expect(await screen.findByText("Relève terminée : 1 éléments entrants vérifiés, 1 nouvelles réponses enregistrées.")).toBeInTheDocument();
});
