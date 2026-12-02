// 把 CodeMirror 6 与 xterm.js 一次性预打包进 src/flywhl_harness/web/vendor/（控制台保持零构建，运行时不需要 Node）。
//
//   cd scripts/vendor && npm ci --ignore-scripts && node build.mjs           # 重新生成
//   node build.mjs --check                                                  # 在临时目录重建，逐个比对哈希
//
// 产物：cm.js / xterm.js 两个入口、chunks/ 下按语言拆开的块、xterm.css、LICENSES.txt（各包许可证全文与源码里保留的版权注释）、
// MANIFEST.json（打进去的包与版本、每个文件的 sha256 与字节数）。esbuild 的输出是确定的：同样的锁文件重建出同样的字节。
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const HERE = dirname(fileURLToPath(import.meta.url));
const OUT = join(HERE, "..", "..", "src", "flywhl_harness", "web", "vendor");
const BUDGET = 2.5 * 1024 * 1024;   // 未压缩总量上限

const sha256 = (buf) => createHash("sha256").update(buf).digest("hex");
const posix = (p) => p.split(sep).join("/");

/** node_modules/@scope/name/… 或 node_modules/name/… → 包名 */
function pkgOf(input) {
  const m = /node_modules\/((?:@[^/]+\/)?[^/]+)\//.exec(posix(input));
  return m ? m[1] : null;
}

function licenseText(name) {
  const dir = join(HERE, "node_modules", name);
  const file = readdirSync(dir).find((f) => /^licen[cs]e(\.md|\.txt)?$/i.test(f));
  if (!file) throw new Error(`${name} 没有许可证文件，不能打包`);
  return readFileSync(join(dir, file), "utf8").trim();
}

async function build(outdir) {
  const res = await esbuild.build({
    absWorkingDir: HERE,
    entryPoints: { cm: "entries/cm.js", xterm: "entries/xterm.js" },
    bundle: true,
    splitting: true,
    format: "esm",
    target: "es2020",
    minify: true,
    legalComments: "external",
    entryNames: "[name]",
    chunkNames: "chunks/[name]-[hash]",
    outdir,
    metafile: true,
    write: false,
    logLevel: "warning",
  });
  const files = new Map();   // 相对路径 → Buffer
  const legal = [];
  for (const f of res.outputFiles) {
    const rel = posix(relative(outdir, f.path));
    if (rel.endsWith(".LEGAL.txt")) { if (f.text.trim()) legal.push(`--- ${rel.replace(/\.LEGAL\.txt$/, "")}\n${f.text.trim()}`); continue; }
    files.set(rel, Buffer.from(f.contents));
  }
  files.set("xterm.css", readFileSync(join(HERE, "node_modules", "@xterm", "xterm", "css", "xterm.css")));

  const names = new Set();
  for (const input of Object.keys(res.metafile.inputs)) { const n = pkgOf(input); if (n) names.add(n); }
  names.add("@xterm/xterm");   // xterm.css 直接复制，不经过 esbuild
  const packages = {};
  for (const n of [...names].sort()) packages[n] = JSON.parse(readFileSync(join(HERE, "node_modules", n, "package.json"), "utf8")).version;

  const lic = ["flywhl harness 控制台打包的第三方前端库。每个包的许可证全文如下，最后是源码中保留的版权注释。", ""];
  for (const n of Object.keys(packages)) lic.push(`=== ${n}@${packages[n]}`, licenseText(n), "");
  if (legal.length) lic.push("=== 源码中保留的版权注释", ...legal, "");
  files.set("LICENSES.txt", Buffer.from(lic.join("\n")));

  const listed = {};
  let total = 0;
  for (const rel of [...files.keys()].sort()) {
    const buf = files.get(rel);
    listed[rel] = { sha256: sha256(buf), bytes: buf.length };
    total += buf.length;
  }
  const manifest = { generator: "scripts/vendor/build.mjs", esbuild: esbuild.version, total_bytes: total, packages, files: listed };
  files.set("MANIFEST.json", Buffer.from(JSON.stringify(manifest, null, 2) + "\n"));
  return { files, total };
}

function write(outdir, files) {
  rmSync(outdir, { recursive: true, force: true });
  for (const [rel, buf] of files) {
    mkdirSync(dirname(join(outdir, rel)), { recursive: true });
    writeFileSync(join(outdir, rel), buf);
  }
}

function listDir(dir, base = dir) {
  const out = [];
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    const p = join(dir, e.name);
    if (e.isDirectory()) out.push(...listDir(p, base));
    else out.push(posix(relative(base, p)));
  }
  return out;
}

const check = process.argv.includes("--check");
if (check) {
  const tmp = mkdtempSync(join(tmpdir(), "flywhl-vendor-"));
  try {
    const { files } = await build(tmp);
    let have = [];
    try { if (statSync(OUT).isDirectory()) have = listDir(OUT); } catch { /* 还没生成过 */ }
    const problems = [];
    for (const [rel, buf] of files) {
      let cur = null;
      try { cur = readFileSync(join(OUT, rel)); } catch { /* 缺文件 */ }
      if (!cur) problems.push(`缺少 ${rel}`);
      else if (sha256(cur) !== sha256(buf)) problems.push(`内容不一致 ${rel}`);
    }
    for (const rel of have) if (!files.has(rel)) problems.push(`多出来的文件 ${rel}`);
    if (problems.length) {
      console.error(`web/vendor/ 与锁文件重建的结果不一致：\n  ${problems.join("\n  ")}\n请运行 node build.mjs 重新生成并提交。`);
      process.exit(1);
    }
    console.log(`web/vendor/ 与重建结果一致（${files.size} 个文件）`);
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
} else {
  const { files, total } = await build(OUT);
  write(OUT, files);
  const kb = (n) => `${(n / 1024).toFixed(1)} KB`;
  for (const rel of [...files.keys()].sort()) console.log(`${kb(files.get(rel).length).padStart(10)}  ${rel}`);
  console.log(`合计 ${kb(total)}（不含 MANIFEST.json），上限 ${kb(BUDGET)}`);
  if (total > BUDGET) { console.error("超过体积上限"); process.exit(1); }
}
