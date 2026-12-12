import { describe, expect, it } from "vitest";
import { discoverFeatureRoutes, matchRoute } from "../app/route-registry";

describe("retired Preference Optimization routes", () => {
  it("does not register rating optimization or its legacy aliases", () => {
    const routes = discoverFeatureRoutes();
    expect(routes.some((route) => route.id === "preference-optimization")).toBe(false);

    for (const hash of [
      "#/preference-optimization",
      "#preference-optimization",
      "#/settings/preference-optimization",
      "#/settings/personalization",
      "#personalization",
      "#/personalization",
      "#/preference-optimization/old-run",
    ]) {
      expect(matchRoute(hash, routes).id).toBe("overview");
    }
  });
});
