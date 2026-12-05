// preview.mjs — render a page and save a PNG. The agent's only browser entry point.
//
//   node /app/preview.mjs --url index.html --out .agent/preview.png
//   node /app/preview.mjs --url index.html --do steps.mjs --out .agent/preview.png
//
// `steps.mjs` default-exports `async (page) => {}` and runs before the screenshot,
// so the agent can type into the app and capture the result, not just load it.
// Uses Playwright when installed, otherwise falls back to headless Chrome, which
// cannot interact but still renders.
import { execFileSync } from "node:child_process";
import { mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { pathToFileURL } from "node:url";

const flags = {};
const argv = process.argv.slice(2);
for (let i = 0; i < argv.length; i++) {
  if (argv[i].startsWith("--")) flags[argv[i].slice(2)] = argv[i + 1];
}
if (!flags.url) {
  console.error("usage: preview.mjs --url <url|file> --out <png> [--do steps.mjs] [--size 1280x1000]");
  process.exit(2);
}
const out = flags.out || ".agent/preview.png";
const [width, height] = (flags.size || "1280x1000").split("x").map(Number);
const target = /^https?:/.test(flags.url) ? flags.url : pathToFileURL(flags.url).href;
mkdirSync(dirname(out), { recursive: true });

let playwright = null;
try {
  playwright = await import("playwright");
} catch {
  /* fall through to chrome */
}

if (playwright) {
  const browser = await playwright.chromium.launch({ args: ["--no-sandbox"] });
  const page = await browser.newPage({ viewport: { width, height } });
  await page.goto(target, { waitUntil: "networkidle" });
  if (flags.do) {
    const steps = (await import(pathToFileURL(flags.do).href)).default;
    await steps(page);
  }
  await page.screenshot({ path: out, fullPage: true });
  await browser.close();
} else {
  const bin =
    process.env.CHROME_BIN ||
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
  console.error("playwright not found — chrome --screenshot, no interaction");
  execFileSync(bin, [
    "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
    `--window-size=${width},${height}`, "--virtual-time-budget=4000",
    `--screenshot=${out}`, target,
  ]);
}
console.log(`wrote ${out}`);
