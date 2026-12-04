// Build and test settings of the UI (ADR-0022). The build writes straight
// into the Go package that embeds it; `go build -tags webui` takes it from
// there. No inline scripts or styles: the panel serves the UI under a CSP
// without 'unsafe-inline' (ADR-0022 п. 4).
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "../panel/internal/webui/dist",
    emptyOutDir: true,
    assetsDir: "assets",
    assetsInlineLimit: 0,
    sourcemap: false,
    modulePreload: { polyfill: false },
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
