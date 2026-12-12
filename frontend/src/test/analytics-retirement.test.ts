import { describe, expect, it } from "vitest";
import { discoverFeatureRoutes, matchRoute } from "../app/route-registry";

describe("retired analytics dashboard", () => {
  it("does not register or directly match the former dashboard route", () => {
    const routes = discoverFeatureRoutes();

    expect(routes.some((route) => route.id === "analytics-dashboard")).toBe(false);
    expect(routes.some((route) => route.path === "#/analytics")).toBe(false);
    expect(matchRoute("#/analytics", routes).id).toBe("overview");
  });

  it("has no dashboard-only API client module", () => {
    const clientModules = import.meta.glob("../features/analytics-dashboard/api.ts");

    expect(Object.keys(clientModules)).toEqual([]);
  });

  it("keeps unaffected run navigation available", () => {
    const routes = discoverFeatureRoutes();

    expect(matchRoute("#/runs", routes).id).toBe("runs");
  });
});
