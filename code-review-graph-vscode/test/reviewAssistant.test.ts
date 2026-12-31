/**
 * The review command in reviewAssistant.ts asks Git which files changed and
 * fills the blast radius tree with what they reach. The repository is real.
 */

import * as assert from 'assert';
import { execFileSync } from 'child_process';
import { after, before, beforeEach, describe, it } from 'node:test';
import * as fs from 'fs';
import * as path from 'path';
import type { ExtensionContext } from 'vscode';
import { SqliteReader } from '../src/backend/sqlite';
import { registerReviewCommand } from '../src/features/reviewAssistant';
import type { SymbolTreeItem } from '../src/views/treeItems';
import { BlastRadiusTreeProvider } from '../src/views/treeView';
import { EMPTY_GRAPH, Graph, REAL_GRAPH, tempDir, writeGraph, writeSources } from './graph-fixture';
import { knownGap } from './known-gap';
import { commands, openWorkspace, recorded, reset, setSetting } from './vscode-stub';

const COMMAND = 'codeReviewGraph.reviewChanges';
const FOCUS = 'codeReviewGraph.blastRadius.focus';

describe('review of the changed files', () => {
  const top = tempDir();
  const root = path.join(top, 'repo');
  const graphs = path.join(top, 'graphs');
  const readers: SqliteReader[] = [];
  let tree: BlastRadiusTreeProvider;

  function git(...args: string[]): void {
    execFileSync('git', args, { cwd: root, stdio: 'pipe' });
  }

  function edit(file: string): void {
    fs.appendFileSync(path.join(root, file), '\nEDITED = True\n');
  }

  before(() => {
    // Git reads only this repository, not the settings of whoever runs this.
    for (const name of Object.keys(process.env)) {
      if (name.startsWith('GIT_')) { delete process.env[name]; }
    }
    process.env.GIT_CONFIG_NOSYSTEM = '1';
    process.env.GIT_CONFIG_GLOBAL = path.join(top, 'no-git-config');

    fs.mkdirSync(graphs);
    writeSources(root);
    git('init', '--quiet');
    git('config', 'user.name', 'Test');
    git('config', 'user.email', 'test@example.com');
    git('config', 'core.autocrlf', 'false');
    git('add', '--all');
    git('commit', '--quiet', '--message', 'first');
  });
  beforeEach(() => {
    git('reset', '--quiet', '--hard');
    reset();
    openWorkspace(root);
    tree = new BlastRadiusTreeProvider();
  });
  after(() => {
    for (const reader of readers) { reader.close(); }
    fs.rmSync(top, { recursive: true, force: true });
  });

  /**
   * Register the command on a graph and run it. The graph stores paths as Git
   * prints them, from the top folder, unless `graphRoot` is given.
   */
  async function review(graph: Graph, graphRoot = ''): Promise<void> {
    const reader = new SqliteReader(writeGraph(graphs, graph, graphRoot));
    readers.push(reader);
    const context = { subscriptions: [] } as unknown as ExtensionContext;
    registerReviewCommand(context, reader, tree);
    assert.strictEqual(context.subscriptions.length, 1);
    await commands.executeCommand(COMMAND);
  }

  /** The tree as `{ group label: sorted names from the root }`. */
  function shown(): Record<string, string[]> {
    const groups = tree.getChildren() as unknown as Array<{ label: string }>;
    return Object.fromEntries(groups.map((group) => {
      const items = tree.getChildren(group as never) as unknown as SymbolTreeItem[];
      return [group.label, items.map((i) => i.qualifiedName.replace(`${root}/`, '')).sort()];
    }));
  }

  // What changing src/b.py and src/d.py reaches in one step.
  const B_AND_D = {
    'Changed (5)': [
      'src/b.py', 'src/b.py::Shop', 'src/b.py::Shop.use', 'src/d.py', 'src/d.py::alone',
    ],
    'Impacted (4)': ['src/a.py', 'src/a.py::outer', 'src/c.py', 'src/c.py::top'],
  };

  it('shows what staged and unstaged files reach, each file once', async () => {
    setSetting('codeReviewGraph.blastRadiusDepth', 1);
    edit('src/b.py');
    git('add', 'src/b.py');
    edit('src/b.py');
    edit('src/d.py');
    await review(REAL_GRAPH);

    assert.deepStrictEqual(shown(), B_AND_D);
    assert.strictEqual(recorded.messages.length, 1);
    assert.match(recorded.messages[0].text, /^Review: 2 changed file\(s\) impact /);
    assert.deepStrictEqual(recorded.progress, ['Code Graph: Analyzing changes...']);
    assert.deepStrictEqual(recorded.executed, [[COMMAND], [FOCUS]]);
  });

  it('goes two steps when no depth is set', async () => {
    edit('src/a.py');
    await review(REAL_GRAPH);
    assert.deepStrictEqual(shown(), {
      'Changed (4)': ['src/a.py', 'src/a.py::helper', 'src/a.py::inner', 'src/a.py::outer'],
      'Impacted (7)': [
        'src/b.py', 'src/b.py::Shop', 'src/b.py::Shop.use',
        'src/c.py', 'src/c.py::top',
        'tests/test_a.py', 'tests/test_a.py::test_outer',
      ],
    });
  });

  it('clears the last results for an empty graph', async () => {
    edit('src/a.py');
    await review(REAL_GRAPH);
    await review(EMPTY_GRAPH);
    assert.deepStrictEqual(shown(), {});
    assert.deepStrictEqual(recorded.messages.at(-1), {
      level: 'info', text: 'Review: 1 changed file(s) impact 0 additional file(s).',
    });
  });

  it('shows nothing for a changed file the graph does not hold', async () => {
    fs.writeFileSync(path.join(root, 'src', 'new.py'), 'NEW = 1\n');
    git('add', 'src/new.py');
    await review(REAL_GRAPH);
    assert.deepStrictEqual(shown(), {});
    assert.deepStrictEqual(recorded.messages, [
      { level: 'info', text: 'Review: 1 changed file(s) impact 0 additional file(s).' },
    ]);
  });

  it('says so when nothing changed, or the folder is not a repository', async () => {
    await review(REAL_GRAPH);
    openWorkspace(graphs);
    await review(REAL_GRAPH);
    const nothing = { level: 'info', text: 'No changes detected.' };
    assert.deepStrictEqual(recorded.messages, [nothing, nothing]);
    assert.deepStrictEqual(recorded.executed, [[COMMAND], [COMMAND]]);
  });

  it('needs an open folder', async () => {
    openWorkspace(undefined);
    await review(REAL_GRAPH);
    assert.deepStrictEqual(recorded.messages, [
      { level: 'error', text: 'No workspace folder is open.' },
    ]);
    assert.deepStrictEqual(recorded.progress, []);
  });

  // The CLI stores whole paths, and this command looks up the paths Git prints.
  // The review command in extension.ts, the one users run, joins the two. Once
  // this one does, give every test here a graph with whole paths.
  knownGap('a graph that stores whole paths gives no results', async () => {
    setSetting('codeReviewGraph.blastRadiusDepth', 1);
    edit('src/b.py');
    edit('src/d.py');
    await review(REAL_GRAPH, root);
    assert.deepStrictEqual(shown(), B_AND_D);
  });

  knownGap('the message counts nodes and calls them files', async () => {
    setSetting('codeReviewGraph.blastRadiusDepth', 1);
    edit('src/b.py');
    edit('src/d.py');
    await review(REAL_GRAPH);
    assert.strictEqual(
      recorded.messages[0].text,
      'Review: 2 changed file(s) impact 2 additional file(s).',
    );
  });
});
