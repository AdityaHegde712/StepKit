import { defineConfig } from "@playwright/test";

/**
 * The tests run against a REAL build of this app, talking to the REAL API.
 *
 * Not a mocked fetch and not `next dev`: the two things this suite exists to prove --
 * that the server renders step 1, and that the images it names actually load -- are both
 * green against a mock no matter what the app does. `npm test` therefore builds and
 * starts the production server, and fails if the API is not up.
 */

/** The seeded demo guide. Override to point the suite at a different one. */
export const TEST_SLUG = process.env.PLAYER_TEST_SLUG ?? "s94m50ubgg7sdozu";

/** Where the API answers, from the perspective of both this app and the browser. */
export const API_ORIGIN = process.env.PLAYER_TEST_API ?? "http://localhost:8000";

const PORT = Number(process.env.PLAYER_TEST_PORT ?? 3100);
export const BASE_URL = `http://127.0.0.1:${PORT}`;

export default defineConfig({
  testDir: "./tests",
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: 0,
  reporter: [["list"]],
  timeout: 30_000,
  expect: { timeout: 7_000 },
  use: {
    baseURL: BASE_URL,
    // iPhone 14 (AC4). Chromium rather than WebKit: `isMobile` and the CDP touch
    // dispatch the gesture tests drive are both Chromium-only, and a gesture test that
    // cannot send two fingers is a gesture test that proves nothing.
    viewport: { width: 390, height: 844 },
    deviceScaleFactor: 3,
    isMobile: true,
    hasTouch: true,
    trace: "off",
    screenshot: "off",
  },
  projects: [{ name: "iphone-14", use: {} }],
  webServer: {
    // `npm run start` alone, with the build in `pretest`. A compound `build && start`
    // here is one command whose first half exits and whose second half must not, which
    // is a shape that has hung on Windows; keeping the webServer command a single
    // long-lived process removes the ambiguity.
    command: "npm run start",
    // **Not the origin root.** This app serves `/g/{slug}` and nothing else, so `/` is a
    // 404 -- and Playwright reads a 4xx as "not ready yet" and waits out its whole
    // timeout against a server that started in 600ms. Probing the real route also means
    // a run cannot start unless the API behind it is up, which is the one dependency
    // every test here has.
    url: `${BASE_URL}/g/${TEST_SLUG}`,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
    env: {
      PORT: String(PORT),
      // Both point at the host API here. They differ only inside compose, where the
      // server fetches `http://api:8000` and the phone loads images from the LAN origin.
      API_BASE_URL: API_ORIGIN,
      API_PUBLIC_BASE_URL: API_ORIGIN,
      NEXT_TELEMETRY_DISABLED: "1",
    },
  },
});
