// Sample answers, so that the dashboard can be looked at without the backend. Nothing is stored and no test runs.
//   node scripts/preview_dashboard_api.mjs     then, in apps/dashboard:  npm run dev
// The samples are those of the dashboard's own browser test, so there is one copy of them.
import { readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const text = readFileSync(new URL("../apps/dashboard/e2e/smoke.spec.ts", import.meta.url), "utf8");
const part = text.slice(text.indexOf("const at ="), text.indexOf("async function mock"));
const file = join(tmpdir(), `omniqa-preview-${process.pid}.ts`);
writeFileSync(file, `${part}\nexport { answers };\n`);
const { answers } = await import(pathToFileURL(file).href);

createServer((req, res) => {
  const path = new URL(req.url, "http://x").pathname.replace("/api/v1", "");
  res.setHeader("Content-Type", "application/json");
  if (req.method !== "GET") {
    res.statusCode = 503;
    return res.end(JSON.stringify({ error: { code: "preview", message: "This is a preview with sample data. Nothing can be saved." } }));
  }
  res.end(JSON.stringify(answers[path] ?? { items: [], next_cursor: null }));
}).listen(8400, "127.0.0.1", () => console.log("Sample answers on http://127.0.0.1:8400"));
