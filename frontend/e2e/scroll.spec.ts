import { expect, test } from "@playwright/test";

test("reaching Add files with the keyboard keeps the window in place", async ({ page, request }) => {
  const made = await request.post("/api/kbs", { data: { name: "Scroll", config: { source: { type: "uploads" } } } });
  const { id } = await made.json();
  await page.goto(`/kb/${id}/manage/settings`);
  await expect(page.getByText("No files yet.")).toBeAttached();
  await page.locator('input[type="file"]').focus();
  await expect(page.getByText("Add files", { exact: true })).toBeInViewport();
  expect(await page.evaluate(() => document.scrollingElement?.scrollTop)).toBe(0);
  await expect(page.getByRole("link", { name: "Archie home" })).toBeInViewport();
  expect((await request.delete(`/api/kbs/${id}`)).ok()).toBe(true);
});
