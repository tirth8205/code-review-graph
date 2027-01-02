/**
 * `npm test`: bundles every test file under test/ and runs each one with
 * Node's own test runner.
 *
 * The `vscode` module exists only inside the editor, so the tests get
 * test/vscode-stub.ts in its place.
 *
 * The run fails when a test fails, and also when a test file on disk ran no
 * test. So a file left out of the bundle, or one that holds no test, shows.
 */

import * as esbuild from "esbuild";
import { readdirSync, rmSync } from "node:fs";
import * as path from "node:path";
import { run } from "node:test";
import { spec } from "node:test/reporters";
import { fileURLToPath } from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const testDir = path.join(root, "test");
const outDir = path.join(root, "out", "test");

/** No test file may run longer than this. */
const FILE_TIMEOUT_MS = 120_000;

/** Every test file on disk, relative to test/. */
function testFiles() {
  return readdirSync(testDir, { recursive: true })
    .filter((name) => /\.test\.[cm]?[jt]sx?$/.test(name))
    .sort();
}

/** Where the bundle of a test file goes. */
function bundlePath(name) {
  return path.join(outDir, name.replace(/\.[cm]?[jt]sx?$/, ".js"));
}

async function bundle(names) {
  rmSync(outDir, { recursive: true, force: true });
  await esbuild.build({
    absWorkingDir: root,
    entryPoints: names.map((name) => path.join(testDir, name)),
    bundle: true,
    outbase: testDir,
    outdir: outDir,
    alias: { vscode: path.join(testDir, "vscode-stub.ts") },
    external: ["better-sqlite3", "esbuild"],
    format: "cjs",
    platform: "node",
    target: "node18",
    logLevel: "warning",
  });
}

/** Run the bundles. Returns whether all passed, and which files ran a test. */
async function runBundles(names) {
  const ran = new Set();
  let passed = true;

  const events = run({
    files: names.map(bundlePath),
    concurrency: true,
    timeout: FILE_TIMEOUT_MS,
  });
  const noteTest = (event) => {
    // A file with no test is reported as one passing test named after itself.
    const isFile = event.name === event.file;
    if (event.details.type !== "suite" && !event.skip && !isFile) {
      ran.add(event.file);
    }
  };
  events.on("test:pass", noteTest);
  events.on("test:fail", (event) => {
    noteTest(event);
    passed = false;
  });

  const report = events.compose(new spec());
  for await (const text of report) {
    process.stdout.write(text);
  }
  return { passed, ran };
}

const names = testFiles();
await bundle(names);
const { passed, ran } = await runBundles(names);

const missing = testFiles().filter((name) => !ran.has(bundlePath(name)));
console.log(`${names.length - missing.length} of ${names.length} test files ran a test.`);
if (missing.length > 0) {
  console.error(`These test files ran no test: ${missing.join(", ")}`);
}
if (!passed || missing.length > 0) {
  process.exitCode = 1;
}
