import { Agent } from "node:http";
import { resolve } from "node:path";
import { loadConfigFromFile } from "vite";
import { describe, expect, it, vi } from "vitest";

describe("Vite API proxy", () => {
  it("does not reuse upstream sockets that can outlive the backend keep-alive window", async () => {
    const configPath = resolve(process.cwd(), "vite.config.ts");
    const loaded = await loadConfigFromFile(
      { command: "serve", mode: "test" },
      configPath,
      process.cwd(),
    );
    const proxy = loaded?.config.server?.proxy as
      | Record<string, string | { agent?: Agent }>
      | undefined;
    const runsProxy = proxy?.["/runs"];

    expect(runsProxy).toBeDefined();
    expect(typeof runsProxy).toBe("object");
    expect(runsProxy).toHaveProperty("agent");
    const agent = (runsProxy as { agent?: Agent }).agent;
    expect(agent).toBeInstanceOf(Agent);
    expect((agent as unknown as { options: { keepAlive: boolean } }).options.keepAlive).toBe(false);
  }, 20_000);

  it("logs proxy resets with the request ID and sanitized route metadata", async () => {
    const configPath = resolve(process.cwd(), "vite.config.ts");
    const loaded = await loadConfigFromFile(
      { command: "serve", mode: "test" },
      configPath,
      process.cwd(),
    );
    const proxy = loaded?.config.server?.proxy as
      | Record<string, { configure?: (proxy: { on: (event: string, handler: (...args: any[]) => void) => void }) => void }>
      | undefined;
    const on = vi.fn();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    proxy?.["/runs"]?.configure?.({ on });

    const errorHandler = on.mock.calls.find(([event]) => event === "error")?.[1] as
      | ((error: Error & { code?: string }, request: { headers: Record<string, string>; method: string; url: string }) => void)
      | undefined;
    expect(errorHandler).toBeDefined();
    const failure = Object.assign(new Error("ECONNRESET private-body"), { code: "ECONNRESET" });
    errorHandler?.(failure, {
      headers: { "x-request-id": "b".repeat(32) },
      method: "GET",
      url: "/runs?token=private-query",
    });

    expect(warn).toHaveBeenCalledTimes(1);
    const output = warn.mock.calls[0].join(" ");
    expect(output).toContain("route=/runs");
    expect(output).toContain(`request_id=${"b".repeat(32)}`);
    expect(output).toContain("code=ECONNRESET");
    expect(output).not.toContain("private-body");
    expect(output).not.toContain("private-query");
  });
});
