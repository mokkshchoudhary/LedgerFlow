import { createServer } from "node:http";
import { spawn } from "node:child_process";
import { mkdir } from "node:fs/promises";
import { chromium } from "@playwright/test";

const api = createServer((request, response) => {
  if (
    request.url === "/v1/auth/me" &&
    request.headers.cookie?.includes("lf_session=visual-check")
  ) {
    response.writeHead(200, { "content-type": "application/json" });
    response.end(
      JSON.stringify({
        user: { username: "Local operator" },
        memberships: [],
        csrf_token: "visual-csrf",
      }),
    );
    return;
  }
  response.writeHead(401, { "content-type": "application/json", "x-correlation-id": "cor_visual" });
  response.end(
    JSON.stringify({
      error: { code: "unauthorized", message: "Sign in required", correlation_id: "cor_visual" },
    }),
  );
});
api.listen(8100, "127.0.0.1");

const web = spawn(
  process.execPath,
  ["node_modules/next/dist/bin/next", "start", "--hostname", "127.0.0.1", "--port", "3100"],
  { stdio: "ignore" },
);
let browser;
try {
  await mkdir("test-results", { recursive: true });
  const deadline = Date.now() + 60_000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch("http://127.0.0.1:3100/login");
      if (response.ok) break;
    } catch {
      /* wait for the local server to become ready */
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }

  browser = await chromium.launch({ headless: true });
  for (const viewport of [
    { name: "desktop", width: 1440, height: 1000 },
    { name: "mobile-390", width: 390, height: 844 },
  ]) {
    for (const theme of ["light", "dark"]) {
      const login = await browser.newPage({ viewport });
      await login.goto("http://127.0.0.1:3100/login");
      if (theme === "dark")
        await login.getByRole("button", { name: "Switch to dark theme" }).click();
      await login.screenshot({
        path: `test-results/login-${viewport.name}-${theme}.png`,
        fullPage: true,
      });
      await login.close();

      const shell = await browser.newPage({ viewport });
      await shell.context().addCookies([
        {
          name: "lf_session",
          value: "visual-check",
          url: "http://127.0.0.1:3100",
          httpOnly: true,
          sameSite: "Strict",
        },
      ]);
      await shell.goto("http://127.0.0.1:3100/");
      await shell.getByRole("heading", { name: "Overview" }).waitFor();
      if (theme === "dark")
        await shell.getByRole("button", { name: "Switch to dark theme" }).click();
      await shell.screenshot({
        path: `test-results/shell-${viewport.name}-${theme}.png`,
        fullPage: true,
      });
      await shell.close();
    }
  }
} finally {
  await browser?.close();
  api.close();
  web.kill();
}
