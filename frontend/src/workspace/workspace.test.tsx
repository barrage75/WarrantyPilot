import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { OperatorProvider } from "@/operator";
import { OperatorContext, sessionKey } from "@/operator-state";
import Account from "@/pages/Account";
import { stubHttp } from "@/test/http";
import "@/i18n";

const admin = { person_id: "admin-1", workspace: "Atelier Orion", name: "Camille", role: "admin" as const };
const password = "Example test passphrase 23!";
function mount(child: React.ReactNode, cache = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
 return render(<QueryClientProvider client={cache}>{child}</QueryClientProvider>);
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("creates the workspace without the demo selector", async () => {
 const calls = stubHttp(call => {
  if (call.path === "/api/auth/me") return new Response(null, { status: 401 });
  if (call.path === "/api/auth/people") return new Response(null, { status: 409 });
  if (call.path === "/api/auth/workspace") return Response.json(call.method === "POST" ? admin : { setup_required: true });
 });
 const user = userEvent.setup();
 mount(<OperatorProvider><Account/></OperatorProvider>);
 await screen.findByRole("heading", { name: "Créer votre espace" });
 expect(screen.queryByLabelText("Personne")).not.toBeInTheDocument();
 await user.type(screen.getByLabelText("Nom de l’entreprise"), "Atelier Orion");
 await user.type(screen.getByLabelText("Domaine e-mail de l’entreprise"), "orion.fr");
 await user.type(screen.getByLabelText("Nom complet"), "Camille");
 await user.type(screen.getByLabelText("Adresse e-mail professionnelle"), "camille@orion.fr");
 await user.type(screen.getByLabelText("Nouveau mot de passe"), password);
 await user.type(screen.getByLabelText("Clé d’installation"), "fixture-setup-key");
 await user.click(screen.getByRole("button", { name: "Créer l’espace" }));
 await screen.findByRole("heading", { name: "Mon compte" });
 expect(calls).toContainEqual({
  method: "POST", path: "/api/auth/workspace", body: { company_name: "Atelier Orion", email_domain: "orion.fr", siren: null, name: "Camille", email: "camille@orion.fr", password, setup_key: "fixture-setup-key" },
 });
});

it("signs in by email and shows the rate limit without a demo fallback", async () => {
 let limited = true;
 const calls = stubHttp(call => {
  if (call.path === "/api/auth/me") return new Response(null, { status: 401 });
  if (call.path === "/api/auth/people") return new Response(null, { status: 409 });
  if (call.path === "/api/auth/workspace") return Response.json({ setup_required: false });
  if (call.path === "/api/auth/sign-in") return limited ? new Response(null, { status: 429 }) : Response.json(admin);
 });
 const user = userEvent.setup();
 mount(<OperatorProvider><p>Connected</p></OperatorProvider>);
 await user.type(await screen.findByLabelText("Adresse e-mail professionnelle"), "camille@orion.fr");
 await user.type(screen.getByLabelText("Mot de passe"), password);
 await user.click(screen.getByRole("button", { name: "Se connecter" }));
 expect(await screen.findByRole("alert")).toHaveTextContent("Trop de tentatives");
 limited = false;
 await user.click(screen.getByRole("button", { name: "Se connecter" }));
 await screen.findByText("Connected");
 expect(calls).toContainEqual({ method: "POST", path: "/api/auth/sign-in", body: { email: "camille@orion.fr", password } });
});

it("creates, changes and disables an account and submits a password change", async () => {
 const teammate = { person_id: "user-1", name: "Lou", email: "lou@orion.fr", role: "operator", active: true };
 let users = [{ ...admin, email: "camille@orion.fr", active: true }];
 const calls = stubHttp(call => {
  if (call.path === "/api/auth/users" && call.method === "GET") return Response.json(users);
  if (call.path === "/api/auth/users" && call.method === "POST") {
   users = [...users, teammate as typeof users[number]];
   return Response.json(teammate, { status: 201 });
  }
  if (call.path === "/api/auth/users/user-1") {
   users = users.map(user => user.person_id === teammate.person_id ? { ...user, role: "admin", active: false } : user);
   return new Response(null, { status: 204 });
  }
  if (call.path === "/api/auth/password") return new Response(null, { status: 204 });
 });
 const user = userEvent.setup();
 mount(<OperatorContext.Provider value={{ user: admin, personId: admin.person_id, isAdmin: true, logout: () => undefined }}><Account/></OperatorContext.Provider>);
 await user.type(await screen.findByLabelText("Nom complet"), "Lou");
 await user.type(screen.getByLabelText("Adresse e-mail professionnelle"), teammate.email);
 await user.type(screen.getAllByLabelText("Nouveau mot de passe")[1], password);
 await user.click(screen.getByRole("button", { name: "Créer un compte" }));
 const role = await screen.findByLabelText("Rôle de Lou");
 await user.selectOptions(role, "admin");
 await user.click(screen.getByLabelText("Compte actif : Lou"));
 await user.click(within(screen.getByText(teammate.email).closest("li")!).getByRole("button", { name: "Enregistrer" }));
 expect(await screen.findByText("Désactivé · administrateur")).toBeInTheDocument();
 expect(calls).toContainEqual({ method: "PUT", path: "/api/auth/users/user-1", body: { role: "admin", active: false } });
 await user.type(screen.getByLabelText("Mot de passe actuel"), password);
 await user.type(screen.getAllByLabelText("Nouveau mot de passe")[0], "New example test passphrase 58!");
 await user.click(screen.getByRole("button", { name: "Changer le mot de passe" }));
 await waitFor(() => expect(calls).toContainEqual({
  method: "PUT", path: "/api/auth/password", body: { current_password: password, new_password: "New example test passphrase 58!" },
 }));
});

it("returns to sign-in after a password change without replacing the observed session query", async () => {
 let resolvePending!: (response: Response) => void;
 const pending = new Promise<Response>(resolve => { resolvePending = resolve; });
 let sessionReads = 0;
 stubHttp(call => {
  if (call.path === "/api/auth/me") return ++sessionReads === 1 ? Response.json(admin) : pending;
  if (call.path === "/api/auth/people") return new Response(null, { status: 409 });
  if (call.path === "/api/auth/workspace") return Response.json({ setup_required: false });
  if (call.path === "/api/auth/users") return Response.json([]);
  if (call.path === "/api/auth/password") return new Response(null, { status: 204 });
 });
 const cache = new QueryClient();
 const user = userEvent.setup();
 mount(<OperatorProvider><Account/></OperatorProvider>, cache);
 await screen.findByRole("heading", { name: "Mon compte" });
 const observed = cache.getQueryCache().find({ queryKey: sessionKey, exact: true });
 cache.setQueryData(["private"], "company data");
 void cache.refetchQueries({ queryKey: sessionKey, exact: true });
 await waitFor(() => expect(sessionReads).toBe(2));
 await user.type(screen.getByLabelText("Mot de passe actuel"), password);
 await user.type(screen.getAllByLabelText("Nouveau mot de passe")[0], "New example test passphrase 58!");
 await user.click(screen.getByRole("button", { name: "Changer le mot de passe" }));
 await screen.findByRole("button", { name: "Se connecter" });
 await act(async () => { resolvePending(Response.json(admin)); await pending; });
 expect(cache.getQueryCache().find({ queryKey: sessionKey, exact: true })).toBe(observed);
 expect(cache.getQueryData(sessionKey)).toBeNull();
 expect(cache.getQueryData(["private"])).toBeUndefined();
 expect(screen.queryByRole("heading", { name: "Mon compte" })).not.toBeInTheDocument();
});
