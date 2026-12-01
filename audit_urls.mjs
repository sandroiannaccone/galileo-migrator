// Audit URL frontmatter archivio (new URL() come Zod). Uso: node audit_urls.mjs
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
const require = createRequire("C:/Users/sandr/Documents/Progetti/galileo-mvp/package.json");
const YAML = require("yaml");

const ROOT = "C:/Users/sandr/Documents/Progetti/galileo-mvp/src/content/archivio";
const files = [];
(function walk(d) {
  for (const e of fs.readdirSync(d, { withFileTypes: true })) {
    const p = path.join(d, e.name);
    if (e.isDirectory()) walk(p);
    else if (e.name.endsWith(".md")) files.push(p);
  }
})(ROOT);

const ok = (u) => { try { new URL(u); return true; } catch { return false; } };
let bad = 0, parseErr = 0;
const byField = {};
const examples = [];
for (const f of files) {
  const t = fs.readFileSync(f, "utf8");
  const m = t.match(/^---\r?\n([\s\S]*?)\r?\n---/);
  let fm;
  try { fm = YAML.parse(m[1]); } catch { parseErr++; console.log("YAML ERR", f); continue; }
  const checks = [["legacyCoverUrl", fm.legacyCoverUrl], ["imageCreditUrl", fm.imageCreditUrl],
    ["bookDetails.bookCoverUrl", fm.bookDetails?.bookCoverUrl], ["bookDetails.url", fm.bookDetails?.url]];
  let fileBad = false;
  for (const [k, v] of checks) {
    if (v == null) continue;
    if (typeof v !== "string" || !ok(v)) {
      fileBad = true; byField[k] = (byField[k] || 0) + 1;
      if (examples.length < 15 || f.includes("come-atterrano-i-pipistrelli")) examples.push(`${path.relative(ROOT, f)} | ${k} | ${String(v).slice(0, 140)}`);
    }
  }
  if (fileBad) bad++;
}
console.log(`File: ${files.length} | falliscono: ${bad} | errori YAML: ${parseErr}`);
console.log(byField);
console.log(examples.join("\n"));
process.exit(bad || parseErr ? 1 : 0);
