import { expect, type APIRequestContext, type Page } from "@playwright/test";
export const SAMY = "0366886f-898d-51be-87ad-2cb539f58c9a";
export async function openUserMenu(page: Page) {
 await page.getByTestId("user-menu-trigger").click();
}
export async function loginUi(page: Page, person = SAMY, path = "/") {
 await page.goto(path);
 await expect(page.getByRole("heading", { name: "Connexion opérateur" })).toBeVisible({ timeout: 15000 });
 await page.getByLabel("Personne", { exact: true }).selectOption(person);
 await page.getByRole("button", { name: "Se connecter", exact: true }).click();
 await openUserMenu(page);
 await expect(page.getByText(/Opérateur actif : /)).toBeVisible();
 await page.keyboard.press("Escape");
}
export async function resetFromUi(page: Page) {
 const needsLogin = page.url() === "about:blank" || await page.getByRole("heading", { name: "Connexion opérateur" }).isVisible();
 const startup = ["/api/demo/preflight", "/api/notifications", "/api/agent/status", "/api/journal/verify"].map(path =>
  page.waitForResponse(response => response.request().method() === "GET" && new URL(response.url()).pathname === path),
 );
 const [responses] = await Promise.all([Promise.all(startup), needsLogin ? loginUi(page, SAMY, "/demo") : page.goto("/demo")]);
 for (const response of responses) {
  expect(response.ok(), new URL(response.url()).pathname).toBeTruthy();
  expect(await response.finished(), new URL(response.url()).pathname).toBeNull();
 }
 await page.getByRole("button", { name: "Réinitialiser la démo", exact: true }).click();
 const [reset] = await Promise.all([
  page.waitForResponse(response => response.request().method() === "POST" && new URL(response.url()).pathname === "/api/demo/reset"),
  page.getByRole("dialog").getByRole("button", { name: "Confirmer la remise à zéro" }).click(),
 ]);
 expect(reset.ok()).toBeTruthy();
 await expect(page.getByText(/Démo réinitialisée. Le journal précédent a été archivé/)).toBeVisible();
}
export async function demoIdentities(request: APIRequestContext): Promise<{ person: string; jabra: string; dell: string }> {
 const people = await request.get("/api/people"), equipment = await request.get("/api/equipment");
 expect(people.ok()).toBeTruthy(); expect(equipment.ok()).toBeTruthy();
 const staff = await people.json() as { id: string; role?: string | null }[];
 const person = staff.find(item => item.role === "responsable informatique") ?? staff[0];
 const items = await equipment.json() as { id: string; brand: string }[];
 const jabra = items.find(item => item.brand === "Jabra"), dell = items.find(item => item.brand === "Dell");
 if (!person || !jabra || !dell) throw new Error("Demo seed must expose a person, a Jabra and a Dell through /api/people and /api/equipment");
 return { person: person.id, jabra: jabra.id, dell: dell.id };
}
export async function expectSignedIn(page: Page) {
 await openUserMenu(page);
 await expect(page.getByText(/Opérateur actif : /)).toBeVisible();
 await page.keyboard.press("Escape");
}
export async function configureDemo(request: APIRequestContext) {
 const response = await request.get("/api/settings"); expect(response.ok()).toBeTruthy();
 const settings = await response.json() as Record<string, unknown>;
 const update = await request.put("/api/settings", { data: { ...settings, auto_send_threshold_eur: "0" } });
 expect(update.ok()).toBeTruthy();
}
export async function fakeCase(request: APIRequestContext, equipment: string, person: string) {
 const response = await request.post("/api/dev/fake-case", { data: { equipment_id: equipment, reporter_id: person } });
 expect(response.status()).toBe(201);
 return await response.json() as { id: string; status: string };
}
export async function resolveFromUi(page: Page, request: APIRequestContext = page.request) {
 await resetFromUi(page);
 const identities = await demoIdentities(request);
 await configureDemo(request);
 const item = await fakeCase(request, identities.jabra, identities.person);
 expect(item.status).toBe("awaiting_validation");
 await page.goto("/");
 const card = page.getByTestId("decision-beam").filter({ has: page.locator(`a[href="/cases/${item.id}"]`) });
 await expect(card).toBeVisible();
 await expectSignedIn(page);
 await card.getByRole("button", { name: "Valider", exact: true }).click();
 await expect.poll(async () => (await (await request.get("/api/cases/" + item.id)).json() as { status: string }).status, { timeout: 15000 }).toMatch(/^(sent|tracked|resolved)$/);
 await page.goto("/cases/" + item.id);
 if ((await (await request.get("/api/cases/" + item.id)).json() as { status: string }).status !== "resolved") {
  await page.getByLabel("Note de résolution", { exact: true }).fill("Remplacement reçu (démo fictive).");
  await page.getByRole("button", { name: "Marquer comme résolu", exact: true }).click();
  await expect.poll(async () => (await (await request.get("/api/cases/" + item.id)).json() as { status: string }).status).toBe("resolved");
 }
 await expect(page.locator("main header").getByText("Résolu", { exact: true })).toBeVisible();
 await expect(page.getByRole("heading", { name: "Ligne de temps", exact: true })).toBeVisible();
 await expect(page.getByText("Actualisation toutes les 2 s", { exact: true })).toBeVisible();
 await expect(page.getByRole("heading", { name: "Action réussie", exact: true }).first()).toBeVisible();
 return { ...identities, resolved: item.id };
}
