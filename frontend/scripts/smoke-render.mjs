// Opens the built app in headless Chrome and fails unless the login page renders.
// Uses the Chrome that is already installed (GitHub's runners ship one), so no
// browser-automation dependency is needed. Set CHROME to use another binary.
import { execFile } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { extname, join, normalize } from "node:path";
import { fileURLToPath } from "node:url";

const DIST = fileURLToPath(new URL("../dist/", import.meta.url));
const TYPES = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml" };
const CHROME = [
  process.env.CHROME,
  "/usr/bin/google-chrome",
  "/usr/bin/chromium",
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
].find((path) => path && existsSync(path));

if (!CHROME) {
  console.error("smoke: no Chrome found, set CHROME to its path");
  process.exit(1);
}

// Stands in for the backend on a first visit: login required, nobody logged in.
const server = createServer((req, res) => {
  const path = new URL(req.url, "http://localhost").pathname;
  if (path === "/api/auth/me") {
    res.writeHead(200, { "Content-Type": "application/json" }).end('{"user":null,"auth_required":true}');
    return;
  }
  if (path.startsWith("/api/")) {
    res.writeHead(401, { "Content-Type": "application/json" }).end('{"detail":"Not authenticated"}');
    return;
  }
  const file = join(DIST, normalize(path === "/" ? "/index.html" : path));
  if (!file.startsWith(DIST) || !existsSync(file)) {
    res.writeHead(404).end();
    return;
  }
  res.writeHead(200, { "Content-Type": TYPES[extname(file)] ?? "application/octet-stream" }).end(readFileSync(file));
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));

const profile = mkdtempSync(join(tmpdir(), "smoke-"));
const args = [
  "--headless=new", "--no-sandbox", "--disable-gpu", "--enable-logging=stderr",
  `--user-data-dir=${profile}`, "--virtual-time-budget=10000", "--dump-dom",
  `http://127.0.0.1:${server.address().port}/`,
];
const { error, stdout, stderr } = await new Promise((resolve) =>
  execFile(CHROME, args, { timeout: 60_000, maxBuffer: 32 * 1024 * 1024 }, (error, stdout, stderr) =>
    resolve({ error, stdout, stderr })),
);
server.close();
rmSync(profile, { recursive: true, force: true, maxRetries: 5 });

if (!/<input[^>]*type="password"/.test(stdout)) {
  console.error("smoke: the login page did not render", error ?? "");
  console.error(stderr.split("\n").filter((line) => line.includes("CONSOLE")).join("\n"));
  process.exit(1);
}
console.log("smoke: login page rendered");
