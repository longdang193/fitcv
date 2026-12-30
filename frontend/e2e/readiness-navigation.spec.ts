import { test, expect } from "@playwright/test";

test("rejected New Run readiness action opens API Providers at the Vite SPA base", async ({ page }) => {
  const pageInfo = { number: 1, size: 20, total_items: 0, total_pages: 1 };
  await page.route("**/runs?*", route => route.fulfill({ json: {
    data: [], page: pageInfo, meta: { active_count: 0, archived_count: 0, view: "active", search: "" },
  } }));
  await page.route("**/candidate-profiles?*", route => route.fulfill({ json: {
    data: [{ profile_id: "mock-profile", profile_name: "Mock Profile", lifecycle: "active", revision: 1, capabilities: { use_for_run: true } }],
    page: { ...pageInfo, total_items: 1 },
  } }));
  let launchRequests = 0;
  const readinessAction = "Configure API Providers and LLM Configuration before launching a run.";
  await page.route("**/runs", route => {
    expect(route.request().method()).toBe("POST");
    launchRequests++;
    return route.fulfill({ status: 409, json: {
      error: { code: "local_readiness_required", message: "No verified provider model is available.", action: readinessAction },
    } });
  });
  await page.route("**/api-providers", route => route.fulfill({ json: { data: [] } }));

  await page.goto(`${process.env.FITCV_SPA_TEST_URL || ""}/app/#/runs`);
  await page.getByRole("button", { name: "New Run", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("Candidate Profile")).toHaveValue("mock-profile");
  await dialog.locator('input[type="file"]').setInputFiles({
    name: "jobs.json", mimeType: "application/json", buffer: Buffer.from("[]"),
  });
  await dialog.getByRole("button", { name: "Launch Run" }).click();
  await expect(dialog.getByText("No verified provider model is available.", { exact: true })).toBeVisible();
  expect(launchRequests).toBe(1);
  // Click the actual link, not an independently constructed URL.
  await dialog.getByRole("link", { name: readinessAction }).click();
  await expect(page).toHaveURL(/\/app\/#\/settings\/api-providers$/);
  await expect(page.getByRole("heading", { name: "API Providers", exact: true, level: 2 })).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(launchRequests).toBe(1);
});
