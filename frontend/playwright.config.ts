import { mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { defineConfig, devices } from "@playwright/test";

const databaseDirectory = path.join(tmpdir(), "phase6b-playwright");
const databasePath = path.join(databaseDirectory, "staging.db");
mkdirSync(databaseDirectory, { recursive: true });

const sharedEnv = {
  STORE_DB_PATH: databasePath,
  STORE_MANAGER_PASSWORD: "staging-manager-pass",
  STORE_CASHIER_PASSWORD: "staging-cashier-pass",
  STAGING_API_PORT: "8017",
  STORE_CORS_ORIGINS: "http://127.0.0.1:5175,http://localhost:5175",
};

const external = process.env.STAGING_EXTERNAL === "1";

export default defineConfig({
  testDir: "./e2e",
  timeout: 90000,
  expect: { timeout: 20000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  use: {
    baseURL: process.env.STAGING_WEB_ORIGIN || "http://127.0.0.1:5175",
    trace: "retain-on-failure",
  },
  testMatch: external ? "**/modes.spec.ts" : "**/staging.spec.ts",
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: external
    ? undefined
    : [
        {
          command: "python -m staging.server",
          cwd: "..",
          url: "http://127.0.0.1:8017/api/health",
          reuseExistingServer: false,
          timeout: 90000,
          env: {
            ...process.env,
            ...sharedEnv,
            STAGING_ENABLE_DECIMAL: "1",
            STAGING_BOOTSTRAP: "decimal",
            STAGING_RESET: "1",
          },
        },
        {
          command: "npm run dev -- --host 127.0.0.1 --port 5175 --strictPort",
          url: "http://127.0.0.1:5175",
          reuseExistingServer: false,
          timeout: 90000,
          env: {
            ...process.env,
            STORE_API_ORIGIN: "http://127.0.0.1:8017",
          },
        },
      ],
});
