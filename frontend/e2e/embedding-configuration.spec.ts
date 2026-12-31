import { test, expect } from "@playwright/test";
const prefix = "evidence_retrieval.semantic_alignment.";
const enabled = prefix + "enabled", backend = prefix + "embedding_backend", model = prefix + "model", dimension = prefix + "embedding_dimension";

test("native settings design, isolated credential flow, and saved/draft separation", async ({ page }) => {
  let revision = "revision-1", configured = false, tested = 0, patchCount = 0;
  let submittedKey = "";
  let lastTest: "passed" | "failed" | null = null;
  const values: Record<string, unknown> = { [enabled]: true, [backend]: "google_gemini", [model]: "gemini-embedding-001", [dimension]: 768 };
  const resource = () => ({ data: { revision, values, schema: { pages: [{ sections: [{rows: [backend, model, dimension].map(key => ({key,kind:"direct"}))}]}] }, embedding_readiness: {
    mode: values[backend] === "google_gemini" ? "online" : "offline", backend: values[backend], model: values[model], dimension: values[dimension],
    credential_configured: configured, credential_source: configured ? "credential_store" : "missing", ready: lastTest === "passed",
    credential_verified: values[backend] === "google_gemini" && lastTest === "passed",
    model_loading_verified: values[backend] === "sentence_transformers" && lastTest === "passed",
    last_test_status: lastTest, last_test_at: lastTest ? "2026-12-30T12:00:00Z" : null,
    degradation_reason: !configured && values[backend] === "google_gemini" ? "embedding_credential_missing" : null,
    local_files_available: values[backend] === "sentence_transformers" ? true : null,
  } } });
  await page.route("**/settings/pipeline", async route => {
    if (route.request().method() === "PATCH") {
      const body = route.request().postDataJSON();
      expect(body.expected_revision).toEqual(revision);
      expect(Object.keys(body.changes).sort()).toEqual((patchCount === 0 ? [backend, model, dimension] : [enabled]).sort());
      Object.assign(values, body.changes); lastTest = null; revision = "revision-" + (++patchCount + 1);
    }
    await route.fulfill({ json: resource() });
  });
  await page.route("**/settings/embedding/credential", async route => {
    if (route.request().method() === "PUT") {
      submittedKey = route.request().postDataJSON().api_key; configured = true;
    } else {
      expect(route.request().method()).toBe("DELETE"); configured = false;
    }
    lastTest = null;
    await route.fulfill({ json: { data: { saved: configured } } });
  });
  await page.route("**/settings/embedding/actions/test", async route => {
    tested += 1; lastTest = "passed";
    await route.fulfill({json:{ data:{ verified:true, detail:"Embedding test succeeded", revision } }});
  });
  await page.goto(`${process.env.FITCV_EMBEDDING_TEST_URL || ""}/app/#/settings/embedding-configuration`);
  await expect(page.getByRole("heading", {name:"Embedding Configuration", exact:true, level:2})).toBeVisible();
  await expect(page.locator(".embedding-section.section-card")).toHaveCount(3);
  await expect(page.getByLabel("Embedding Backend")).toHaveClass("field-input");
  await expect(page.getByLabel("New API Key")).toHaveClass("field-input");
  await expect(page.getByText("GEMINI_API_KEY", {exact:false})).toHaveCount(0);
  const testButton = page.getByRole("button", {name:"Test saved configuration"});
  const remove = page.getByRole("button", {name:"Remove saved credential"});
  await expect(testButton).toBeDisabled();
  await expect(remove).toBeDisabled();
  await page.getByLabel("New API Key").fill("mock-credential");
  await expect(page.getByLabel("New API Key")).toHaveAttribute("type","password");
  await page.getByRole("button", {name:"Save credential"}).click();
  await expect(page.getByText("API key configured. You can replace or remove it at any time.")).toBeVisible();
  await expect(page.getByLabel("New API Key")).toHaveValue("");
  expect(submittedKey).toBe("mock-credential");
  await testButton.click();
  await expect(page.getByText("Online · Last Test Passed", {exact:true})).toBeVisible();
  await page.reload();
  await expect(page.getByText("Online · Last Test Passed", {exact:true})).toBeVisible();
  await page.goto(`${process.env.FITCV_EMBEDDING_TEST_URL || ""}/app/#/settings/pipeline`);
  await page.getByRole("tab", {name: "Evidence & Shortlisting"}).click();
  await expect(page.locator(".semantic-readiness-panel").getByText("Online · Last Test Passed", {exact:true})).toBeVisible();
  await page.goto(`${process.env.FITCV_EMBEDDING_TEST_URL || ""}/app/#/settings/embedding-configuration`);
  await expect(page.getByText("Online · Last Test Passed", {exact:true})).toBeVisible();
  expect(tested).toBe(1);
  await remove.click();
  await expect(testButton).toBeDisabled();
  await expect(remove).toBeDisabled();
  await page.getByLabel("Embedding Backend").selectOption("offline");
  await expect(testButton).toBeDisabled();
  await expect(page.locator(".embedding-section").last()).toContainText("gemini-embedding-001");
  await page.getByRole("button",{name:"Discard",exact:true}).click();
  await expect(page.getByLabel("Embedding Backend")).toHaveValue("online");
  expect(patchCount).toBe(0);
  await page.getByLabel("Embedding Backend").selectOption("offline");
  await page.getByRole("button",{name:"Save embedding settings"}).click();
  await expect(page.getByText("Embedding settings saved.")).toBeVisible();
  await expect(page.getByText("sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", {exact:true})).toBeVisible();
  await expect(page.getByLabel("New API Key")).toHaveCount(0);
  await testButton.click();
  await expect(page.getByText("Offline · Last Test Passed", {exact:true})).toBeVisible();
  await page.locator(".embedding-line .track").click();
  await page.getByRole("button",{name:"Save embedding settings"}).click();
  await expect(testButton).toBeDisabled();
  await expect(page.getByText("Disabled · Lexical Only")).toBeVisible();
  await page.setViewportSize({width:390,height:844});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("loading and credential failure states use native notices without exposing configuration internals", async ({ page }) => {
  let loadFailed = true;
  let keyConfigured = false;
  let saveFailed = true;
  let testFailed = false;
  const values = { [enabled]: true, [backend]: "google_gemini", [model]: "gemini-embedding-001", [dimension]: 768 };
  await page.route("**/settings/pipeline", async route => {
    if (loadFailed) {
      await route.fulfill({ status: 503, json: { error: { code: "unavailable", message: "Configuration unavailable." } } });
    } else {
      await route.fulfill({ json: { data: { revision: "r1", values, schema: { pages: [{ sections: [{rows: [backend, model, dimension].map(key => ({ key, kind: "direct" }))}]}] }, embedding_readiness: {
        mode: "online", credential_configured: keyConfigured, credential_source: keyConfigured ? "credential_store" : "missing",
        credential_verified: false, last_test_status: testFailed ? "failed" : null, last_test_at: testFailed ? "2026-12-30T12:00:00Z" : null,
        degradation_reason: keyConfigured ? null : "embedding_credential_missing",
      } } } });
    }
  });
  await page.route("**/settings/embedding/credential", async route => {
    if (saveFailed) {
      await route.fulfill({ status: 503, json: { error: { code: "credential_store_failed", message: "Local credential storage is unavailable." } } });
    } else {
      keyConfigured = true;
      await route.fulfill({ json: { data: { saved: true } } });
    }
  });
  await page.route("**/settings/embedding/actions/test", async route => {
    testFailed = true;
    await route.fulfill({ json: { data: { verified: false, detail: "Embedding test failed.", revision: "r1" } } });
  });
  await page.goto(`${process.env.FITCV_EMBEDDING_TEST_URL || ""}/app/#/settings/embedding-configuration`);
  await expect(page.getByText("Failed to load Embedding Configuration")).toBeVisible();
  loadFailed = false;
  await page.getByRole("button", { name: "Retry" }).click();
  await page.getByLabel("New API Key").fill("never-echo-fixture");
  await page.getByRole("button", { name: "Save credential" }).click();
  await expect(page.locator(".notice.error")).toContainText("Local credential storage is unavailable.");
  await expect(page.getByLabel("New API Key")).toHaveValue("");
  await expect(page.getByRole("button", { name: "Test saved configuration" })).toBeDisabled();
  saveFailed = false;
  await page.getByLabel("New API Key").fill("another-fixture");
  await page.getByRole("button", { name: "Save credential" }).click();
  await page.getByRole("button", { name: "Test saved configuration" }).click();
  await expect(page.getByText("Online · Last Test Failed", { exact: true })).toBeVisible();
  await expect(page.locator(".notice.warn").first()).toContainText("Embedding test failed.");
  await expect(page.getByText("GEMINI_API_KEY", { exact: false })).toHaveCount(0);
});
