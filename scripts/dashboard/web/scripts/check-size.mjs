// Fails when the committed build is over the plan's budget (gzip bytes).
// lightweight-charts is outside it: one pinned file, cached forever.
import { readdirSync, readFileSync } from "node:fs";
import { gzipSync } from "node:zlib";

const APP = new URL("../../static/app/", import.meta.url);
const INITIAL_MAX = 40 * 1024;
const CHUNK_MAX = 25 * 1024;

const page = readFileSync(new URL("index.html", APP), "utf8");
const files = readdirSync(new URL("assets/", APP)).map((name) => ({
  name,
  initial: page.includes(`/static/app/assets/${name}`),
  size: gzipSync(readFileSync(new URL(`assets/${name}`, APP))).length,
}));
const initial = files.filter((f) => f.initial).reduce((sum, f) => sum + f.size, 0);
const over = files.filter((f) => !f.initial && f.size > CHUNK_MAX).map((f) => f.name);

for (const f of files) console.log(`${f.size} B  ${f.initial ? "initial" : "on demand"}  ${f.name}`);
console.log(`initial load: ${initial} B of ${INITIAL_MAX} B`);
if (initial === 0) throw new Error("index.html loads nothing from assets/");
if (initial > INITIAL_MAX) throw new Error("the initial load is over budget");
if (over.length) throw new Error(`over ${CHUNK_MAX} B: ${over.join(", ")}`);
