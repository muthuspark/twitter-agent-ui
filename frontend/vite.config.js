import vue from "@vitejs/plugin-vue";
import { createHmac } from "node:crypto";
import { readFileSync } from "node:fs";
import { defineConfig } from "vite";

const apiTarget = process.env.VITE_API_TARGET || "http://127.0.0.1:8000";
const proxySecret = process.env.TWITTER_AGENT_PROXY_SECRET || "";
const frontendPort = Number(process.env.FRONTEND_PORT || 5177);
export default defineConfig(({ command }) => {
  const tlsKey = process.env.VITE_HTTPS_KEY;
  const tlsCert = process.env.VITE_HTTPS_CERT;
  if (command === "serve" && Boolean(tlsKey) !== Boolean(tlsCert)) {
    throw new Error("Set both VITE_HTTPS_KEY and VITE_HTTPS_CERT to enable HTTPS.");
  }
  const https = command === "serve" && tlsKey && tlsCert
    ? { key: readFileSync(tlsKey), cert: readFileSync(tlsCert) }
    : undefined;
  return ({
  plugins: [vue()],
  server: {
    https,
    port: frontendPort,
    strictPort: true,
    proxy: {
      "/api": {
        target: apiTarget,
        configure(proxy) {
          proxy.on("proxyReq", (proxyRequest, request) => {
            const clientAddress = request.socket.remoteAddress || "";
            const forwardedScheme = String(request.headers["x-forwarded-proto"] || "").split(",")[0].trim();
            const browserOrigin = request.headers.origin || request.headers.referer || "";
            let originScheme = "";
            try { originScheme = new URL(browserOrigin).protocol.replace(":", ""); } catch { /* No browser origin on some same-origin requests. */ }
            proxyRequest.setHeader("x-twitter-agent-browser-scheme", forwardedScheme === "https" || originScheme === "https" || request.socket.encrypted ? "https" : "http");
            proxyRequest.setHeader("x-twitter-agent-client-address", clientAddress);
            proxyRequest.setHeader(
              "x-twitter-agent-proxy-auth",
              createHmac("sha256", proxySecret).update(clientAddress).digest("hex"),
            );
          });
        },
      },
    },
  },
  preview: { https, port: Number(process.env.VITE_PREVIEW_PORT || 4173), strictPort: true },
  });
});
