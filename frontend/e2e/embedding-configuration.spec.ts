import { test, expect } from "@playwright/test";
const prefix = "evidence_retrieval.semantic_alignment.";
const enabled = prefix + "enabled", backend = prefix + "embedding_backend", model = prefix + "model", dimension = prefix + "embedding_dimension";

test("embedding page safely saves credentials, changes backend and tests saved configuration", async ({ page }) => {
  let revision = "revision-1", configured = false, tested = 0;
  let submittedKey = "";
  const values: Record<string, unknown> = { [enabled]: true, [backend]: "google_gemini", [model]: "gemini-embedding-001", [dimension]: 768 };
  const resource = () => ({ data: { revision, values, schema: { pages: [{ sections: [{rows: [backend, model, dimension].map(key => ({key,kind:"direct"}))}]}] }, embedding_readiness: {
    mode: values[backend] === "google_gemini" ? "online" : "offline", backend: values[backend], model: values[model], dimension: values[dimension],
    credential_configured: configured, credential_source: configured ? "credential_store" : "missing", ready: false,
    degradation_reason: !configured && values[backend] === "google_gemini" ? "embedding_credential_missing" : null,
  } } });
  await page.route("**/settings/pipeline", async route => {
    if (route.request().method() === "PATCH") {
      const body = route.request().postDataJSON();
      expect(body.expected_revision).toEqual(revision);
      expect(Object.keys(body.changes).sort()).toEqual([backend, model, dimension].sort());
      Object.assign(values, body.changes); revision = "revision-2";
    }
    await route.fulfill({ json: resource() });
  });
  await page.route("**/settings/embedding/credential", async route => {
    expect(route.request().method()).toBe("PUT"); submittedKey = route.request().postDataJSON().api_key; configured = true;
    await route.fulfill({ json: { data: { saved: configured } } });
  });
  await page.route("**/settings/embedding/actions/test", async route => {
    tested += 1;
    await route.fulfill({json:{ data:{ verified:true, detail:"Embedding test succeeded", revision } }});
  });
  await page.goto(`${process.env.FITCV_EMBEDDING_TEST_URL || ""}/app/#/settings/embedding-configuration`);
  await expect(page.getByRole("heading", {name:"Embedding Configuration", exact:true, level:2})).toBeVisible();
  const testButton = page.getByRole("button", {name:"Test saved configuration"});
  await expect(testButton).toBeDisabled();
  await page.getByLabel("New API key").fill("mock-credential");
  await expect(page.getByLabel("New API key")).toHaveAttribute("type","password");
  await page.getByRole("button", {name:"Save credential"}).click();
  await expect(page.getByText("Configured in local OS credential storage.")).toBeVisible();
  await expect(page.getByLabel("New API key")).toHaveValue("");
  expect(submittedKey).toBe("mock-credential");
  await testButton.click();
  await expect(page.getByText("Test passed", {exact:true})).toBeVisible();
  expect(tested).toBe(1);
  await page.getByLabel("Embedding backend").selectOption("offline");
  await expect(testButton).toBeDisabled();
  await page.getByRole("button",{name:"Save embedding settings"}).click();
  await expect(page.getByText("Embedding settings saved.")).toBeVisible();
  await expect(page.getByText("sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", {exact:true})).toBeVisible();
  await expect(page.getByLabel("New API key")).toHaveCount(0);
});

