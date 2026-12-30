import React from "react";
import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { discoverFeatureRoutes, matchRoute } from "../app/route-registry";
import { DataBackupPage, backupDownloadHref, formatBackupSize } from "../features/data-backup/route";

describe("Data & Backup", () => {
  it("registers Data & Backup in settings and renders accessible loading state", () => {
    const route = matchRoute("#/settings/data-backup", discoverFeatureRoutes());
    expect(route.id).toBe("data-backup");
    expect(route.group).toBe("settings");
    const markup = renderToStaticMarkup(React.createElement(DataBackupPage));
    expect(markup).toContain("Data &amp; Backup");
    expect(markup).toContain('aria-busy="true"');
  });
  it("formats multi-gigabyte backups without losing scale", () => {
    expect(formatBackupSize(4 * 1024 ** 3)).toBe("4.0 GiB");
    expect(formatBackupSize(512)).toBe("512 B");
  });
  it("accepts only native same-origin backup URLs tied to the returned filename", () => {
    const origin = "http://127.0.0.1:8000";
    const backup = { filename: "fitcv-backup.fitcv.zip", size_bytes: 10, created_at: "", download_url: "/local/data/backups/fitcv-backup.fitcv.zip" };
    expect(backupDownloadHref(backup, origin)).toBe(origin + backup.download_url);
    for (const download_url of [
      "https://evil.example/local/data/backups/fitcv-backup.fitcv.zip", "//evil.example/x", "javascript:alert(1)",
      "/local/data/backups/another.zip", "/local/data/backups/fitcv-backup.fitcv.zip?x=1",
      "/local/data/backups/fitcv-backup.fitcv.zip#x", "/local/data/backups/../fitcv-backup.fitcv.zip",
      "/local/data/backups/%2Ffitcv-backup.fitcv.zip",
    ]) {
      expect(() => backupDownloadHref({ ...backup, download_url }, origin)).toThrow();
    }
  });
});
