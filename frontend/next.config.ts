import type { NextConfig } from "next";

const isDev = process.env.NODE_ENV === "development";
// Same variable and fallback as src/lib/api.ts. Read at build time, like the client bundle.
const apiOrigin = new URL(process.env.NEXT_PUBLIC_API_URL || "http://localhost:7860").origin;

// Inline scripts stay allowed: Next.js and next-themes need them, and nonces would mean
// rendering every page load on the server. The rest still limits where a page can connect,
// load images from, or be framed.
const csp = {
  "default-src": ["'self'"],
  // React's development build uses eval for debugging.
  "script-src": ["'self'", "'unsafe-inline'", ...(isDev ? ["'unsafe-eval'"] : [])],
  "style-src": ["'self'", "'unsafe-inline'"],
  // The sprites (src/lib/sprites.ts), and data: for the grass tiles in globals.css.
  "img-src": ["'self'", "data:", "https://raw.githubusercontent.com"],
  "font-src": ["'self'"],
  // ws: is the dev server's hot reload.
  "connect-src": ["'self'", apiOrigin, ...(isDev ? ["ws:"] : [])],
  "object-src": ["'none'"],
  "base-uri": ["'self'"],
  "form-action": ["'self'"],
  "frame-ancestors": ["'none'"],
};

const securityHeaders = [
  {
    key: "Content-Security-Policy",
    value: Object.entries(csp)
      .map(([directive, sources]) => `${directive} ${sources.join(" ")}`)
      .join("; "),
  },
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "X-Frame-Options", value: "DENY" },
  { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
  {
    key: "Permissions-Policy",
    value: "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
  },
];

const nextConfig: NextConfig = {
  poweredByHeader: false,
  // Every image is an SVG or pixel art that shouldn't be resized, so the optimizer endpoint
  // would only be something to attack.
  images: { unoptimized: true },
  headers: () => [{ source: "/:path*", headers: securityHeaders }],
};

export default nextConfig;
