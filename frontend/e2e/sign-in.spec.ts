import { type Browser, expect, type Page, test } from "@playwright/test";

// Runs after the other journeys (files go in name order): once sign-in is on, nothing here is open any more.
// The sign-in service is tests/fake_idp.py, one port above Archie.
test.describe.configure({ mode: "serial" });

const OWNER = { email: "olive@example.com", password: "a-demo-only-passphrase" };

async function continueAs(page: Page, person: string) {
  await page.goto("/");
  await page.getByRole("link", { name: "Continue with your organisation" }).click();
  await page.getByRole("link", { name: person }).click();
}

async function elsewhere(browser: Browser) {
  const context = await browser.newContext(); // someone else's computer: no cookies
  return { page: await context.newPage(), done: () => context.close() };
}

test("an owner turns on sign-in and connects the company's sign-in service", async ({ page, baseURL }) => {
  await page.goto("/people");
  await page.getByLabel("Name", { exact: true }).fill("Olive");
  await page.getByLabel("Email").fill(OWNER.email);
  await page.getByLabel("Password").fill(OWNER.password);
  await page.getByRole("button", { name: "Turn On Sign-In" }).click();

  await page.getByRole("button", { name: "Add Service…" }).click();
  const dialog = page.getByRole("dialog", { name: "Add a Sign-In Service" });
  await dialog.getByLabel("Service", { exact: true }).selectOption({ label: "Other (OpenID Connect)" });
  await expect(dialog.getByRole("status", { name: "Redirect address" })).toHaveText(`${baseURL}/api/auth/sso/callback`);
  const service = new URL(baseURL ?? "");
  service.port = String(Number(service.port) + 1);
  await dialog.getByLabel("Service address (issuer)").fill(`${service.origin}/wrong`);
  await dialog.getByLabel("Client ID").fill("archie");
  await dialog.getByLabel("Client secret").fill("demo-client-secret");
  await dialog.getByRole("button", { name: "Add", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("didn't answer as expected"); // caught now, not later

  await dialog.getByLabel("Service address (issuer)").fill(service.origin);
  await dialog.getByRole("button", { name: "Add", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByText("Only people you add")).toBeVisible();
});

test("a colleague the owner added gets in with their work account; a stranger doesn't", async ({ page, browser }) => {
  await page.goto("/");
  await page.getByLabel("Email").fill(OWNER.email);
  await page.getByLabel("Password").fill(OWNER.password);
  await page.getByRole("button", { name: "Sign In", exact: true }).click();
  await expect(page.getByRole("button", { name: "Preferences" })).toBeVisible();
  await page.goto("/people");
  await page.getByRole("button", { name: "Add Person" }).click();
  await page.getByRole("dialog").getByLabel("Email").fill("ada@example.com");
  await page.getByRole("dialog").getByRole("button", { name: "Add", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Done" }).click();

  const stranger = await elsewhere(browser);
  await continueAs(stranger.page, "Sam Stranger");
  await expect(stranger.page.getByRole("alert")).toContainText("You don't have access to this Archie yet");
  await expect(stranger.page.getByRole("button", { name: "Preferences" })).toHaveCount(0);
  await stranger.done();

  const colleague = await elsewhere(browser);
  await continueAs(colleague.page, "Ada Colleague");
  await colleague.page.getByRole("button", { name: "Preferences" }).click();
  const preferences = colleague.page.getByRole("dialog", { name: "Preferences" });
  await expect(preferences.getByText("ada@example.com")).toBeVisible();
  await expect(preferences.getByText("Password", { exact: true })).toHaveCount(0); // she has none here
  await preferences.getByRole("button", { name: "Sign Out" }).click();
  await expect(colleague.page.getByRole("heading", { name: "Sign in to Archie" })).toBeVisible();
  await colleague.done();
});
