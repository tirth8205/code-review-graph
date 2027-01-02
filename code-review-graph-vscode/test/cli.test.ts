/**
 * The extension runs the CLI as a program with a fixed argument list, never
 * through a shell, and turns each way it can fail into a plain result.
 *
 * The programs are real: small scripts that write down how they were called.
 */

import * as assert from 'assert';
import { after, beforeEach, describe, it } from 'node:test';
import * as fs from 'fs';
import * as path from 'path';
import { CliWrapper } from '../src/backend/cli';
import { tempDir } from './graph-fixture';
import { recorded, reset, setSetting } from './vscode-stub';

const NOT_FOUND = 'CLI binary not found. Is code-review-graph installed?';

const top = tempDir();
const systemPath = process.env.PATH;
let dir: string;
let log: string;

/** How a fake program behaves once it has written down its call. */
interface Behaviour { stdout?: string; stderr?: string; exit?: number; then?: string }

function quote(text: string): string {
  return `'${text.replace(/'/g, `'\\''`)}'`;
}

/** Write a program that notes its name, folder and arguments, one per line. */
function program(file: string, does: Behaviour = {}): string {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, [
    '#!/bin/sh',
    `printf '%s\\n' ${quote(path.basename(file))} "$(pwd -P)" "$@" >> ${quote(log)}`,
    `printf '%s' ${quote(does.stdout ?? '')}`,
    `printf '%s' ${quote(does.stderr ?? '')} >&2`,
    does.then ?? '',
    `exit ${does.exit ?? 0}`,
    '',
  ].join('\n'), { mode: 0o755 });
  return file;
}

/** What the programs wrote down: name, folder, then each argument. */
function calls(): string[] {
  return fs.existsSync(log) ? fs.readFileSync(log, 'utf8').split('\n').slice(0, -1) : [];
}

function wrapper(cliPath: string): CliWrapper {
  setSetting('codeReviewGraph.cliPath', cliPath);
  return new CliWrapper();
}

async function until(done: () => boolean): Promise<void> {
  while (!done()) { await new Promise((resolve) => setTimeout(resolve, 10)); }
}

const windows = process.platform === 'win32' && 'the fake programs are shell scripts';

describe('CliWrapper', { skip: windows, timeout: 60_000 }, () => {
  beforeEach(() => {
    reset();
    process.env.PATH = systemPath;
    dir = fs.mkdtempSync(path.join(top, 'case-'));
    log = path.join(dir, 'calls.log');
  });

  after(() => {
    process.env.PATH = systemPath;
    fs.rmSync(top, { recursive: true, force: true });
  });

  // -- What runs ----------------------------------------------------------

  const commands: Array<[string, (cli: CliWrapper, root: string) => Promise<unknown>, string[]]> = [
    ['build', (cli, root) => cli.buildGraph(root), ['build']],
    ['full build', (cli, root) => cli.buildGraph(root, { fullRebuild: true }), ['build', '--full']],
    ['update', (cli, root) => cli.updateGraph(root), ['update']],
    ['embed', (cli, root) => cli.embedGraph(root), ['embed']],
    ['watch', (cli, root) => cli.watchGraph(root), ['watch']],
  ];
  for (const [name, start, args] of commands) {
    it(`${name} runs exactly "${args.join(' ')}" in the workspace folder`, async () => {
      const cli = wrapper(program(path.join(dir, 'crg')));
      assert.deepStrictEqual(await start(cli, dir), { success: true, stdout: '', stderr: '' });
      assert.deepStrictEqual(calls(), ['crg', dir, ...args]);
    });
  }

  it('hands back what the program printed', async () => {
    const cli = wrapper(program(path.join(dir, 'crg'), { stdout: 'done\n', stderr: 'INFO: ok\n' }));
    assert.deepStrictEqual(await cli.updateGraph(dir), {
      success: true, stdout: 'done\n', stderr: 'INFO: ok\n',
    });
  });

  it('runs code-review-graph from PATH when no path is set', async () => {
    program(path.join(dir, 'bin', 'code-review-graph'));
    process.env.PATH = path.join(dir, 'bin');
    assert.strictEqual((await wrapper('').updateGraph(dir)).success, true);
    assert.deepStrictEqual(calls(), ['code-review-graph', dir, 'update']);
  });

  it('shows a progress notice for a build and for embeddings', async () => {
    const cli = wrapper(program(path.join(dir, 'crg')));
    await cli.buildGraph(dir);
    await cli.embedGraph(dir);
    assert.deepStrictEqual(recorded.progress, [
      'Code Review Graph: Building graph\u2026',
      'Code Review Graph: Computing embeddings\u2026',
    ]);
  });

  // -- No shell -----------------------------------------------------------

  it('runs a program and a workspace whose paths hold spaces', async () => {
    const root = path.join(dir, 'my work space');
    fs.mkdirSync(root);
    const cli = wrapper(program(path.join(dir, 'my tools', 'code review graph')));
    assert.strictEqual((await cli.buildGraph(root)).success, true);
    assert.deepStrictEqual(calls(), ['code review graph', root, 'build']);
  });

  it('watches with a program whose path holds spaces', async () => {
    const cli = wrapper(program(path.join(dir, 'my tools', 'code review graph')));
    assert.strictEqual((await cli.watchGraph(dir)).success, true);
    assert.deepStrictEqual(calls(), ['code review graph', dir, 'watch']);
  });

  it('never reads a path as shell text', async () => {
    const root = path.join(dir, 'a $(touch pwned) & b');
    fs.mkdirSync(root);
    const crg = program(path.join(dir, 'crg'));
    assert.strictEqual((await wrapper(crg).updateGraph(root)).success, true);
    assert.deepStrictEqual(calls(), ['crg', root, 'update']);

    const cli = wrapper(`${crg}; touch pwned;`);
    const missing = { success: false, stdout: '', stderr: NOT_FOUND };
    assert.deepStrictEqual(await cli.updateGraph(dir), missing);
    assert.deepStrictEqual(await cli.watchGraph(dir), missing);
    assert.strictEqual(await cli.isInstalled(), false);

    assert.deepStrictEqual(calls(), ['crg', root, 'update'], 'nothing else ran');
    assert.deepStrictEqual(fs.readdirSync(root), []);
    assert.ok(!fs.existsSync(path.join(dir, 'pwned')));
    assert.ok(!fs.existsSync('pwned'));
  });

  // -- Failures -----------------------------------------------------------

  it('says the CLI is missing when there is no such program', async () => {
    const cli = wrapper(path.join(dir, 'nowhere', 'crg'));
    const missing = { success: false, stdout: '', stderr: NOT_FOUND };
    assert.deepStrictEqual(await cli.buildGraph(dir), missing);
    assert.deepStrictEqual(await cli.updateGraph(dir), missing);
    assert.deepStrictEqual(await cli.embedGraph(dir), missing);
    assert.deepStrictEqual(await cli.watchGraph(dir), missing);
    assert.strictEqual(cli.isWatching(), false);
    assert.strictEqual(await cli.isInstalled(), false);
    assert.strictEqual(await cli.getVersion(), undefined);
  });

  it('reports a failing exit code with the output so far', async () => {
    const cli = wrapper(program(path.join(dir, 'crg'), {
      stdout: 'half', stderr: 'Error: no repository', exit: 2,
    }));
    const failed = { success: false, stdout: 'half', stderr: 'Error: no repository' };
    assert.deepStrictEqual(await cli.buildGraph(dir), failed);
    assert.deepStrictEqual(await cli.updateGraph(dir), failed);
    assert.deepStrictEqual(await cli.embedGraph(dir), failed);
    assert.strictEqual(await cli.isInstalled(), false);
    assert.strictEqual(await cli.getVersion(), undefined);
  });

  // -- Version ------------------------------------------------------------

  it('reads the version with --version', async () => {
    const cli = wrapper(program(path.join(dir, 'crg'), { stdout: 'code-review-graph 2.4.0.1\n' }));
    assert.strictEqual(await cli.isInstalled(), true);
    assert.strictEqual(await cli.getVersion(), 'code-review-graph 2.4.0.1');
    assert.deepStrictEqual(calls().filter((_, i) => i % 3 === 2), ['--version', '--version']);
  });

  // -- Watch --------------------------------------------------------------

  it('counts a watch stopped by the user as a success', async () => {
    const cli = wrapper(program(path.join(dir, 'crg'), { then: 'exec sleep 60' }));
    const ended = cli.watchGraph(dir);
    assert.strictEqual(cli.isWatching(), true);
    await until(() => calls().length === 3);
    cli.stopWatch();
    assert.strictEqual(cli.isWatching(), false);
    assert.strictEqual((await ended).success, true);
    cli.stopWatch(); // safe when none runs
  });

  it('reports a watch that ends by itself with an error, and its last words', async () => {
    const cli = wrapper(program(path.join(dir, 'crg'), {
      stderr: `${'x'.repeat(5_000)}Error: folder gone\n`, exit: 1,
    }));
    const result = await cli.watchGraph(dir);
    assert.strictEqual(result.success, false);
    assert.ok(result.stderr.endsWith('xError: folder gone'));
    assert.ok(result.stderr.length <= 2_000);
    assert.strictEqual(cli.isWatching(), false);
  });

  // -- Installers ---------------------------------------------------------

  const installers: Array<['uv' | 'pipx' | 'pip', string[]]> = [
    ['uv', ['uv', 'pip', 'install', 'code-review-graph']],
    ['pipx', ['pipx', 'install', 'code-review-graph']],
    ['pip', ['pip3', 'install', 'code-review-graph']],
  ];
  for (const [installer, [bin, ...args]] of installers) {
    it(`installs with ${installer} by running exactly "${[bin, ...args].join(' ')}"`, async () => {
      program(path.join(dir, 'bin', bin));
      process.env.PATH = path.join(dir, 'bin');
      const result = await wrapper('').installBackend(installer);
      assert.deepStrictEqual(result, { success: true, stdout: '', stderr: '' });
      assert.deepStrictEqual(calls(), [bin, fs.realpathSync(process.cwd()), ...args]);
    });
  }

  it('reports an install that fails', async () => {
    program(path.join(dir, 'bin', 'pip3'), { stderr: 'error: no network', exit: 1 });
    process.env.PATH = path.join(dir, 'bin');
    const cli = wrapper('');
    assert.deepStrictEqual(await cli.installBackend('pip'), {
      success: false, stdout: '', stderr: 'error: no network',
    });
    assert.strictEqual((await cli.installBackend('uv')).success, false);
  });

  it('picks the first installer that works: uv, then pipx, then pip3', async () => {
    const bin = path.join(dir, 'bin');
    fs.mkdirSync(bin);
    process.env.PATH = bin;
    const cli = wrapper('');
    assert.strictEqual(await cli.detectPythonInstaller(), null);
    program(path.join(bin, 'pip3'));
    assert.strictEqual(await cli.detectPythonInstaller(), 'pip');
    program(path.join(bin, 'pipx'));
    assert.strictEqual(await cli.detectPythonInstaller(), 'pipx');
    program(path.join(bin, 'uv'), { exit: 1 });
    assert.strictEqual(await cli.detectPythonInstaller(), 'pipx');
    program(path.join(bin, 'uv'));
    assert.strictEqual(await cli.detectPythonInstaller(), 'uv');
  });
});
