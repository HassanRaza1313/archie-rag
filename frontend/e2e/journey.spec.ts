import { readFile } from "node:fs/promises";
import { expect, type Page, test } from "@playwright/test";

// One person's first day with Archie, in order. Each test starts where the last one left off.
test.describe.configure({ mode: "serial" });

const QUESTION = "What ratio of browns to greens should a compost pile have?";
let chatbot = "";
let shareLink = "";

async function ask(page: Page, question: string) {
  await page.getByLabel("Your question").fill(question);
  await page.getByRole("button", { name: "Ask", exact: true }).click();
}

/** The answer in the conversation, not its copy announced to screen readers. */
const answer = (page: Page) => page.getByRole("list").getByText(/According to the documents/);

async function openPreferences(page: Page) {
  await page.goto("/");
  await page.getByRole("button", { name: "Preferences" }).click();
  return page.getByRole("dialog", { name: "Preferences" });
}

test("a first-timer creates a chatbot from the sample folder and it builds", async ({ page }) => {
  await page.goto("/");
  await page
    .getByRole("link", { name: /chatbot/i })
    .first()
    .click();
  await page.getByLabel("Chatbot name").fill("Garden help");
  await page.getByRole("button", { name: "Continue" }).click();
  await page.getByRole("radio", { name: /A folder Archie can read/ }).check();
  await page.getByRole("button", { name: /^sample/ }).click();
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(page.getByText("qwen3.5:9b, ready")).toBeVisible();
  await page.getByRole("button", { name: "Create" }).click();
  await expect(page.getByLabel("Your question")).toBeEnabled({ timeout: 45_000 }); // opens once the build finishes
  chatbot = new URL(page.url()).pathname;
});

test("an answer shows its source, and the source shows the passage", async ({ page }) => {
  await page.goto(chatbot);
  await ask(page, QUESTION);
  await expect(answer(page)).toBeVisible();
  await page.getByRole("button", { name: "Show source S1" }).click();
  const source = page.getByRole("dialog").filter({ hasText: "home-composting-guide.md" });
  await expect(source.getByText(/browns/i).first()).toBeVisible();
});

test("a source opens on its original page, marked, and warns that it is old", async ({ page }) => {
  await page.goto(chatbot);
  await ask(page, "When are refunds paid after a return arrives at the warehouse?");
  await page.getByRole("button", { name: "Show source S1" }).click();
  const source = page.getByRole("dialog").filter({ hasText: "store-policy.pdf" });
  await expect(source.getByText(/2019.*check it still applies/)).toBeVisible();
  await source.getByRole("radio", { name: "Original Page" }).click();
  const drawn = source.getByRole("img", { name: "Page 1 of store-policy.pdf" });
  await expect(drawn).toBeVisible();
  expect(await drawn.evaluate((image: HTMLImageElement) => image.naturalHeight)).toBeGreaterThan(1000);
  await expect(source.getByText(/couldn't be marked/)).toHaveCount(0);
  await page.screenshot({ path: "test-results/original-page.png" });
});

test("a total is worked out from the spreadsheet, and shows how", async ({ page }) => {
  await page.goto(chatbot);
  await ask(page, "What was the total revenue in Berlin?");
  await expect(page.getByRole("list").getByText(/Berlin made \$2,000\.50/)).toBeVisible();
  await page.getByRole("button", { name: "Show source S1" }).click();
  const source = page.getByRole("dialog").filter({ hasText: "sales.csv" });
  await expect(source.getByText("Calculated", { exact: true })).toBeVisible();
  await expect(source.getByRole("cell", { name: "2000.5" })).toBeVisible();
  await page.screenshot({ path: "test-results/calculated.png" });
});

test("a paid model's price shows what answers cost", async ({ page, request }) => {
  const id = /\/kb\/([^/]+)/.exec(chatbot)?.[1];
  const current = (await (await request.get(`/api/kbs/${id}`)).json()).config;
  const paid = { ...current, generation: { ...current.generation, provider: "openai", model: "big-1" } };
  expect((await request.post(`/api/kbs/${id}/configs`, { data: { config: paid } })).ok()).toBe(true);

  const dialog = await openPreferences(page);
  await expect(dialog.getByText(/its cost isn't counted/)).toBeVisible();
  await dialog.getByRole("button", { name: "Set the price of big-1" }).click();
  await dialog.getByLabel("Text sent ($ per million)").fill("300");
  await dialog.getByLabel("Text written ($ per million)").fill("1500");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByText(/\$300\.00 in, \$1500\.00 out/)).toBeVisible();
  await page.screenshot({ path: "test-results/prices.png" });

  await page.goto(chatbot);
  await ask(page, "How should I layer the browns and greens in my compost?");
  await expect(answer(page).last()).toBeVisible();
  await page.getByRole("button", { name: "How Archie found this" }).last().click();
  await expect(page.getByRole("definition").filter({ hasText: /^\$0\.\d+/ })).toBeVisible();
  await page.goto("/status");
  await expect(page.getByRole("heading", { name: "What answers cost" })).toBeVisible();
  await expect(page.getByRole("listitem").filter({ hasText: /Garden help.*1 question/ })).toBeVisible();
  await page.screenshot({ path: "test-results/costs.png", fullPage: true });
});

test("a past question is asked again on the old and the new settings, side by side", async ({ page }) => {
  await page.goto(chatbot.replace(/\/ask.*$/, "/manage/activity"));
  await page.getByRole("button", { name: QUESTION }).first().click();
  await page.getByRole("link", { name: "Compare Answers…" }).click();
  await expect(page.getByLabel("Question", { exact: true })).toHaveValue(QUESTION);

  // Asked on version 1; version 2 answers with the paid model.
  await page.getByRole("button", { name: "Ask Both" }).click();
  const first = page.getByRole("region", { name: "First answer" });
  const second = page.getByRole("region", { name: "Second answer" });
  await expect(first.getByText(/According to the documents/)).toBeVisible();
  await expect(second.getByText(/According to the documents/)).toBeVisible();
  await expect(second.getByText(/big-1 · .* · \$0\.\d+/)).toBeVisible();
  await expect(first.getByText("big-1")).toHaveCount(0);
  await page.screenshot({ path: "test-results/compare.png", fullPage: true });

  await second.getByRole("button", { name: "Show source S1" }).first().click();
  await expect(page.getByRole("dialog", { name: /Source S1/ })).toBeVisible();
  await page.keyboard.press("Escape");
  await second.getByLabel("Second answer: settings").selectOption("1");
  await expect(second.getByText("The answer will appear here.")).toBeVisible(); // no stale answer under new settings
  await expect(page.getByText("Both sides are the same.", { exact: false })).toBeVisible();
});

test("a file that couldn't be read is fixed and tried again", async ({ page, request }) => {
  const made = await request.post("/api/kbs", {
    data: { name: "Notices", config: { source: { type: "uploads" } } },
  });
  const { id } = await made.json();
  const upload = (name: string, content: string) =>
    request.post(`/api/kbs/${id}/uploads`, {
      multipart: { files: { name, mimeType: "text/plain", buffer: Buffer.from(content) } },
    });
  expect((await upload("hall.md", "# Hall\n\nThe hall opens at nine every day.")).ok()).toBe(true);
  expect((await upload("rates.json", '{"rates": [')).ok()).toBe(true);

  await page.goto(`/kb/${id}/manage/builds`);
  await page.getByRole("button", { name: "Build Now" }).click();
  await expect(page.getByRole("heading", { name: "Ready, with some documents skipped" })).toBeVisible({
    timeout: 30_000,
  });
  await expect(page.getByText("rates.json")).toBeVisible();

  await page.goto(`/kb/${id}/manage/settings`);
  const fixed = { name: "rates.json", mimeType: "application/json", buffer: Buffer.from('{"evening": "forty euros"}') };
  await page.locator('input[type="file"]').setInputFiles(fixed);
  const clash = page.getByRole("dialog", { name: /already here/ });
  await clash.getByRole("button", { name: "Replace" }).click();
  await expect(clash).toBeHidden();
  await expect(page.getByRole("button", { name: /^Remove / })).toHaveCount(2);

  await page.goto(`/kb/${id}/manage/builds`);
  await page.getByRole("button", { name: "Try Again" }).click();
  await expect(page.getByRole("heading", { name: "Ready to answer" })).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText(/Archie read 2 documents/)).toBeVisible();
  await expect(page.getByText("Documents that couldn't be read")).toHaveCount(0);
  expect((await request.delete(`/api/kbs/${id}`)).ok()).toBe(true);
});

test("a question the documents can't answer is declined, not guessed", async ({ page }) => {
  await page.goto(chatbot);
  await ask(page, "Who won the 1998 football world cup?");
  await expect(page.getByRole("region", { name: "Closest passages" })).toBeVisible();
  await expect(answer(page)).toHaveCount(0);
});

test("kept questions can be saved as a spreadsheet and deleted", async ({ page }) => {
  await page.goto(chatbot.replace(/\/ask.*$/, "/manage/activity"));
  await expect(page.getByRole("button", { name: QUESTION }).first()).toBeVisible();
  const [file] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Export" }).click(),
  ]);
  expect(file.suggestedFilename()).toBe("Garden help questions.csv");
  expect(await readFile(await file.path(), "utf8")).toContain(QUESTION);

  await page.getByRole("button", { name: "Delete…" }).click();
  await page.getByRole("button", { name: "Delete All" }).click();
  await expect(page.getByText("No questions yet")).toBeVisible();
});

test("a visitor with the share link can ask, and nothing else", async ({ page, browser }) => {
  await page.goto(chatbot);
  await page.getByRole("button", { name: "Share" }).click();
  await page.getByRole("switch", { name: "Share with a link" }).click();
  const link = page.getByRole("status", { name: "Link", exact: true });
  await expect(link).toContainText("/share/");
  shareLink = (await link.textContent()) ?? "";

  const visitor = await (await browser.newContext()).newPage();
  await visitor.goto(shareLink);
  await ask(visitor, QUESTION);
  await expect(answer(visitor)).toBeVisible();
  await expect(visitor.getByRole("link", { name: "Activity" })).toHaveCount(0);
});

test("an API key made in Preferences works in another app until it is revoked", async ({ page, request }) => {
  const dialog = await openPreferences(page);
  await dialog.getByRole("button", { name: "New Key…" }).click();
  await dialog.getByLabel("Name", { exact: true }).fill("Open WebUI");
  await dialog.getByRole("button", { name: "Create Key" }).click();
  const key = await dialog.getByRole("status", { name: "Open WebUI's key" }).textContent();
  const address = await dialog.getByRole("status", { name: "Address for chat apps" }).textContent();
  const headers = { Authorization: `Bearer ${key}` };

  const models = await (await request.get(`${address}/models`, { headers })).json();
  expect(models.data.map((m: { name: string }) => m.name)).toEqual(["Garden help"]);
  const reply = await request.post(`${address}/chat/completions`, {
    headers,
    data: { model: "Garden help", messages: [{ role: "user", content: QUESTION }] },
  });
  expect((await reply.json()).choices[0].message.content).toContain("home-composting-guide.md");

  await dialog.getByRole("button", { name: "Done" }).first().click();
  await dialog.getByRole("button", { name: "Revoke" }).click();
  await expect(dialog.getByText("Open WebUI")).toHaveCount(0);
  expect((await request.get(`${address}/models`, { headers })).status()).toBe(401);
});

test("a question is limited to one folder, then to one kind of document once Archie has described them", async ({
  page,
}) => {
  const id = /\/kb\/([^/]+)/.exec(chatbot)?.[1];
  const files = () => page.getByRole("main").getByRole("list").last();
  await page.goto(chatbot);
  await page.getByLabel("Look in").selectOption({ label: "hr" });
  await ask(page, "What is the night shift allowance?");
  await expect(page.getByText("Looked in hr")).toBeVisible();
  await expect(files()).toContainText("night-shifts.md");
  await ask(page, QUESTION); // answered from the composting guide a moment ago, which isn't in this folder
  await expect(page.getByText("I do not have enough information to answer this question.")).toBeVisible();

  await page.goto(`/kb/${id}/manage/settings`);
  await page.getByRole("button", { name: /^Enrichment/ }).click();
  await page.getByRole("switch", { name: "Describe each document" }).click();
  await page.getByRole("button", { name: /rebuild/ }).click();
  await expect
    .poll(async () => (await (await page.request.get(`/api/kbs/${id}/choices`)).json()).kinds, { timeout: 45_000 })
    .toEqual(["Manual", "Policy"]);

  await page.goto(chatbot);
  await page.getByRole("button", { name: "New Conversation" }).click();
  await page.getByLabel("Look in").selectOption({ label: "Policy" });
  await ask(page, "When are refunds paid after a return arrives at the warehouse?");
  await expect(files()).toContainText("store-policy.pdf");
  await expect(files()).not.toContainText(".md");
  await page.screenshot({ path: "test-results/look-in.png" });

  await page.goto(`/kb/${id}/manage/documents?uri=store-policy.pdf`);
  await expect(page.getByRole("region", { name: "Summary" })).toContainText("A policy for the demo");
  await page.screenshot({ path: "test-results/summary.png" });
});
