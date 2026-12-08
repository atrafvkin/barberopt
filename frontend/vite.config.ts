import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const backend = new URL(process.env.BARBEROPT_BACKEND_URL ?? "http://127.0.0.1:8000");
const loopbackHosts = ["127.0.0.1", "localhost", "[::1]"];

if (
  !["http:", "https:"].includes(backend.protocol) ||
  !loopbackHosts.includes(backend.hostname) ||
  backend.username ||
  backend.password ||
  backend.pathname !== "/" ||
  backend.search ||
  backend.hash
) {
  throw new Error("BARBEROPT_BACKEND_URL must be a loopback origin");
}

const proxy = { "/api/": { target: backend.origin } };

export default defineConfig({
  plugins: [react()],
  server: { host: "127.0.0.1", port: 5173, strictPort: true, proxy },
  preview: { host: "127.0.0.1", port: 4173, strictPort: true, proxy },
});
