import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const api = process.env.OMNIQA_API ?? "http://127.0.0.1:8400";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // The API is served from the dashboard's own origin, so the session cookie stays SameSite.
  server: { host: "127.0.0.1", port: 5273, strictPort: true, proxy: { "/api": api } },
  preview: { host: "127.0.0.1", port: 5273, strictPort: true, proxy: { "/api": api } },
  test: { environment: "jsdom", setupFiles: ["./tests/setup.ts"], include: ["tests/**/*.test.{ts,tsx}"] },
});
