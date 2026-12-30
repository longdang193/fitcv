import { test, expect } from "@playwright/test";

const url = `${process.env.FITCV_DATA_BACKUP_TEST_URL || ""}/app/#/settings/data-backup`;
const storage = {
  data_root: "C:\\FitCV",
  database_path: "C:\\FitCV\\data\\" + "long-folder-".repeat(12) + "\\fitcv.sqlite3",
  database_size_bytes: 4208234496,
  database_schema_version: 13,
  database_integrity: "not checked",
  last_backup_at: null,
};
const capabilities = { can_backup: true, can_import: true, can_relocate: true, folder_picker: true };
const status = { storage, capabilities, active_work_reasons: [] as string[] };
const backup = { filename: "test.fitcv.zip", size_bytes: 1024, created_at: "2026-12-30T12:00:00Z", download_url: "/local/data/backups/test.fitcv.zip" };
const preview = { preview_id: "preview-one", filename: "test.fitcv.zip", size_bytes: 1024, created_at: "2026-12-30T12:00:00Z",
  db_schema_version: 13, app_version: "0.1.0", database_size_bytes: storage.database_size_bytes, suggested_destination: "C:\\FitCV-restored" };

test("creates a backup and streams it via native browser download; validates import before explicit restore", async ({ page }) => {
  await page.route("**/local/data/status", route => route.fulfill({ json: status }));
  let creates = 0, previews = 0, confirms = 0, discards = 0;
  let failConfirm = true;
  await page.route("**/local/data/backups", route => {
    expect(route.request().method()).toBe("POST");
    creates++;
    return route.fulfill({ json: backup });
  });
  // Chromium's native download manager can bypass Playwright's page routes.
  // Capture the anchor invocation rather than sending any download request to
  // a live backend, and assert no fetch-based archive transfer occurs.
  await page.addInitScript(() => {
    const original = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () {
      if (this.download) {
        document.documentElement.dataset.mockDownload = JSON.stringify({ href: this.href, filename: this.download });
        return;
      }
      original.call(this);
    };
  });
  const archiveFetches: string[] = [];
  await page.route("**/local/data/backups/test.fitcv.zip", route => {
    archiveFetches.push(route.request().resourceType());
    return route.abort();
  });
  await page.route("**/local/data/import/preview", route => {
    expect(route.request().method()).toBe("POST");
    expect(route.request().postData()).toContain('name="archive"; filename="test.fitcv.zip"');
    previews++;
    return route.fulfill({ json: preview });
  });
  await page.route("**/local/data/import/preview/preview-one", route => {
    expect(route.request().method()).toBe("DELETE");
    discards++;
    return route.fulfill({ status: 204 });
  });
  await page.route("**/local/data/import/confirm", route => {
    confirms++;
    expect(route.request().postDataJSON()).toEqual({ preview_id: preview.preview_id, destination: "D:\\FitCV-new" });
    if (failConfirm) return route.fulfill({ status: 409, json: { detail: "Destination is not empty." } });
    return route.fulfill({ status: 202, json: { restart_required: true, destination: "D:\\FitCV-new" } });
  });

  await page.goto(url);
  await expect(page.getByRole("heading", { name: "Database Location" })).toBeVisible();
  await expect(page.getByText(storage.database_path, { exact: true })).toBeVisible();
  await expect(page.getByText("3.9 GiB", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Download Backup", exact: true }).click();
  const nativeDownload = { href: new URL(backup.download_url, page.url()).href, filename: backup.filename };
  await expect(page.locator("html")).toHaveAttribute("data-mock-download", JSON.stringify(nativeDownload));
  await expect(page.getByRole("link", { name: "Download again" })).toBeVisible();
  expect(creates).toBe(1);
  expect(archiveFetches).toEqual([]);

  await page.getByLabel("Choose FitCV backup archive").setInputFiles({ name: "test.fitcv.zip", mimeType: "application/zip", buffer: Buffer.from("test") });
  await expect(page.getByRole("heading", { name: "Review backup before importing" })).toBeVisible();
  await expect(page.getByLabel("Restore to new workspace")).toHaveValue(preview.suggested_destination);
  expect(confirms).toBe(0);
  await page.getByRole("button", { name: "Cancel import" }).click();
  await expect(page.getByRole("heading", { name: "Review backup before importing" })).toHaveCount(0);
  expect(discards).toBe(1);

  await page.getByLabel("Choose FitCV backup archive").setInputFiles({ name: "test.fitcv.zip", mimeType: "application/zip", buffer: Buffer.from("test") });
  await expect(page.getByLabel("Restore to new workspace")).toHaveValue(preview.suggested_destination);
  expect(previews).toBe(2);
  await page.getByLabel("Restore to new workspace").fill("D:\\FitCV-new");
  await page.getByRole("button", { name: "Restore and stop FitCV" }).click();
  await expect(page.getByText("Destination is not empty.")).toBeVisible();
  await expect(page.getByLabel("Restore to new workspace")).toHaveValue("D:\\FitCV-new");
  failConfirm = false;
  await page.getByRole("button", { name: "Restore and stop FitCV" }).click();
  await expect(page.getByText("Start FitCV again to finish the operation.", { exact: false })).toBeVisible();
  expect(confirms).toBe(2);
  await expect(page.getByRole("button", { name: "Import Backup" })).toBeDisabled();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("handles active work, absent local endpoints and an explicitly requested relocation", async ({ page }) => {
  let phase = "absent", relocations = 0;
  await page.route("**/local/data/status", route => phase === "absent"
    ? route.fulfill({ status: 404, json: { detail: "Not Found" } })
    : route.fulfill({ json: phase === "busy" ? { ...status, capabilities: { ...capabilities, can_backup: false, can_import: false, can_relocate: false }, active_work_reasons: ["Active run"] } : status }));
  await page.route("**/local/folder-picker", route => route.fulfill({ json: { path: "D:\\FitCV" } }));
  await page.route("**/local/data/relocate", route => {
    relocations++;
    expect(route.request().postData()).toContain("D:\\FitCV");
    return route.fulfill({ status: 202, json: { restart_required: true, destination: "D:\\FitCV" } });
  });
  await page.goto(url);
  await expect(page.getByText("Data & Backup is available only in the local FitCV application.")).toBeVisible();
  phase = "busy";
  await page.getByRole("button", { name: "Reload" }).click();
  await expect(page.getByText("Active run", { exact: true })).toBeVisible();
  for (const label of ["Download Backup", "Import Backup", "Change location"]) {
    await expect(page.getByRole("button", { name: label, exact: true })).toBeDisabled();
  }
  phase = "ready";
  await page.getByRole("button", { name: "Reload" }).click();
  await page.getByRole("button", { name: "Change location" }).click();
  await expect(page.getByRole("button", { name: "Move and stop FitCV" })).toBeDisabled();
  await page.getByRole("button", { name: "Browse…" }).click();
  await expect(page.getByLabel("New workspace location")).toHaveValue("D:\\FitCV");
  expect(relocations).toBe(0);
  await page.getByRole("button", { name: "Move and stop FitCV" }).click();
  await expect(page.getByText("Start FitCV again to finish the operation.", { exact: false })).toBeVisible();
  expect(relocations).toBe(1);
});
