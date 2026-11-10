import path from "node:path";
import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Required by `infra/web.Dockerfile`: without it `.next/standalone` is never emitted
  // and the runtime stage copies nothing. The Dockerfile states this as a precondition;
  // this is the line that satisfies it.
  output: "standalone",

  // The repository root, two levels up. This is not tidiness -- it decides the SHAPE of
  // `.next/standalone`. Next writes the server at the app's path RELATIVE to this root,
  // so a root of `apps/web` emits `standalone/server.js` while a root of the repository
  // emits `standalone/apps/web/server.js`. `infra/web.Dockerfile` copies standalone to
  // `/app` and runs `node apps/web/server.js`, so the second shape is the one it needs.
  outputFileTracingRoot: path.join(__dirname, "..", ".."),

  reactStrictMode: true,
};

export default nextConfig;
