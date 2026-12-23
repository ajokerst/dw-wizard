import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The build goes inside the Python package so an installed copy serves the UI.
export default defineConfig({
  plugins: [react()],
  build: { outDir: "../dwwizard/web", emptyOutDir: true },
  server: { proxy: { "/api": "http://localhost:8000" } },
});
