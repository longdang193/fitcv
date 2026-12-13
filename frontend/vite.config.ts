import { Agent } from "node:http";
import { defineConfig, type ProxyOptions } from "vite";
import react from "@vitejs/plugin-react";
import devServerConfig from "../config/dev-server.json";

const apiOrigin = `http://${devServerConfig.host}:${devServerConfig.backendPort}`;
const apiProxyAgent = new Agent({ keepAlive: false });
const apiPaths = [
  "/api-providers",
  "/llm-configuration",
  "/prompt-configurations",
  "/system-settings",
  "/settings",
  "/local",
  "/runs",
  "/scans",
  "/company-catalog",
  "/tracked-companies",
  "/candidate-profiles",
  "/candidate-profile-creation-attempts",
  "/candidate-profile-field-schema",
  "/bookmarks",
  "/synonym-policies",
  "/synonym-suggestions",
  "/synonym-processing-runs",
  "/personalization",
  "/healthz",
  "/cv-versions",
];

function apiProxy(route: string): ProxyOptions {
  return {
    target: apiOrigin,
    agent: apiProxyAgent,
    configure(proxy) {
      proxy.on("error", (error, request) => {
        const rawRequestId = request.headers["x-request-id"];
        const requestId = typeof rawRequestId === "string" && /^[a-zA-Z0-9_-]{1,64}$/.test(rawRequestId)
          ? rawRequestId
          : "unknown";
        const method = typeof request.method === "string" && /^[A-Z]{3,10}$/.test(request.method)
          ? request.method
          : "UNKNOWN";
        const rawCode = (error as NodeJS.ErrnoException).code;
        const code = typeof rawCode === "string" && /^[A-Z0-9_]{1,32}$/.test(rawCode)
          ? rawCode
          : "UNKNOWN";
        console.warn(
          `FitCV Vite API proxy error route=${route} method=${method} request_id=${requestId} code=${code}`,
        );
      });
    },
  };
}

export default defineConfig({
  plugins: [react()],
  base: "/app/",
  resolve: {
    alias: {
      "@": new URL("./src", import.meta.url).pathname,
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
  server: {
    host: devServerConfig.host,
    port: devServerConfig.frontendPort,
    proxy: {
      ...Object.fromEntries(
        apiPaths.map((path) => [path, apiProxy(path)]),
      ),
    },
  },
});
