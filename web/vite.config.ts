/// <reference types="vitest" />
import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import { viteSingleFile } from "vite-plugin-singlefile";

// A dedicated dev origin must never proxy its 24 h requests to another site's engine.
function siteProxy(mode: string) {
  const port = loadEnv(mode, ".", "HOSPITALOS_SITE_PORT").HOSPITALOS_SITE_PORT;
  if (!port) return undefined;
  if (!/^[1-9][0-9]{0,4}$/.test(port) || Number(port) > 65535) throw Error("Invalid site port");
  return { "/api": { target: "http://127.0.0.1:" + port, rewrite: (p: string) => p.replace(/^\/api/, "") } };
}

// "demo" mode produces one self-contained HTML file running on bundled fixtures,
// suitable for sharing a preview. The default build talks to the local API.
export default defineConfig(({ mode }) => ({
  plugins: mode === "demo" ? [react(), viteSingleFile()] : [react()],
  define: { __DEMO_ONLY__: JSON.stringify(mode === "demo") },
  build: { outDir: mode === "demo" ? "dist-demo" : "dist" },
  server: {
    port: 5173,
    proxy: siteProxy(mode) ?? {
      // 24-hour decision-support engine (web/decision/serve.py), loopback only. Must precede "/api".
      "/api/decision": {
        target: "http://127.0.0.1:8765",
        rewrite: (p) => p.replace(/^\/api\/decision/, "/api"),
      },
      // FastAPI hybrid app (services/api/hybrid_app.py), loopback only.
      "/api": { target: "http://127.0.0.1:8000", rewrite: (p) => p.replace(/^\/api/, "") },
    },
  },
  test: { environment: "jsdom", globals: true },
}));
