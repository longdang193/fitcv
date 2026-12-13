import { Agent } from "node:http";
import { resolve } from "node:path";
import { loadConfigFromFile } from "vite";
import { describe, expect, it } from "vitest";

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
});
