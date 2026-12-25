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

test("a folder limited to nobody answers its editors and stays silent for a colleague", async ({ page, browser }) => {
  const question = "What is the night shift allowance?";
  const ask = async (visitor: Page, chatbot: string) => {
    await visitor.goto(`/kb/${chatbot}/ask`);
    const fresh = visitor.getByRole("button", { name: "New Conversation" });
    await expect(visitor.getByLabel("Your question")).toBeVisible();
    if (await fresh.isEnabled()) await fresh.click(); // what someone was already told stays on their screen
    await expect(visitor.getByRole("main")).not.toContainText(question);
    await visitor.getByLabel("Your question").fill(question);
    await visitor.getByRole("button", { name: "Ask", exact: true }).click();
    await expect(visitor.getByRole("button", { name: /helpful/i }).first()).toBeVisible();
    return visitor.getByRole("main");
  };
  await page.goto("/");
  await page.getByLabel("Email").fill(OWNER.email);
  await page.getByLabel("Password").fill(OWNER.password);
  await page.getByRole("button", { name: "Sign In", exact: true }).click();
  await expect(page.getByRole("button", { name: "Preferences" })).toBeVisible();
  const { data_roots } = await (await page.request.get("/api/system/capabilities")).json();
  const made = await page.request.post("/api/kbs", {
    data: { name: "Staff handbook", config: { source: { path: `${data_roots[0]}/sample` } } },
  });
  const { id } = await made.json();
  await page.request.post(`/api/kbs/${id}/builds`);
  await expect
    .poll(async () => (await (await page.request.get(`/api/kbs/${id}`)).json()).status, { timeout: 40_000 })
    .toBe("ready");

  const colleague = await elsewhere(browser);
  await continueAs(colleague.page, "Ada Colleague");
  await expect(await ask(colleague.page, id)).toContainText("night-shifts.md");

  await page.goto(`/kb/${id}/manage/documents`);
  await page.getByRole("button", { name: "Limit a Folder…" }).click();
  const dialog = page.getByRole("dialog", { name: "Limit a Folder" });
  await dialog.getByLabel("Folder", { exact: true }).selectOption("hr");
  await dialog.getByRole("button", { name: "Limit", exact: true }).click();
  await expect(page.getByText("Only editors and owners")).toBeVisible();

  await expect(await ask(colleague.page, id)).not.toContainText("night-shifts.md");
  await expect(await ask(page, id)).toContainText("night-shifts.md");

  await page.goto(`/kb/${id}/manage/documents`);
  await page.getByRole("button", { name: "Change hr" }).click();
  await page.getByLabel("Ada Colleague").check();
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.getByText("Ada Colleague")).toBeVisible();
  await expect(await ask(colleague.page, id)).toContainText("night-shifts.md");
  await colleague.done();
});
