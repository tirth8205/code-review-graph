/**
 * "Show Blast Radius" fills its tree with what a change to the open file
 * reaches, up to the depth in the settings.
 */

import * as assert from 'assert';
import { after, beforeEach, describe, it } from 'node:test';
import * as fs from 'fs';
import * as path from 'path';
import type { ExtensionContext } from 'vscode';
import { SqliteReader } from '../src/backend/sqlite';
import { registerBlastRadiusCommand } from '../src/features/blastRadius';
import type { SymbolTreeItem } from '../src/views/treeItems';
import { BlastRadiusTreeProvider } from '../src/views/treeView';
import { EMPTY_GRAPH, Graph, REAL_GRAPH, tempDir, writeGraph } from './graph-fixture';
import { commands, openEditor, recorded, reset, setSetting } from './vscode-stub';

const COMMAND = 'codeReviewGraph.showBlastRadius';
const FOCUS = 'codeReviewGraph.blastRadius.focus';

describe('Show Blast Radius', () => {
  const root = tempDir();
  const readers: SqliteReader[] = [];
  let tree: BlastRadiusTreeProvider;

  beforeEach(() => {
    reset();
    tree = new BlastRadiusTreeProvider();
  });
  after(() => {
    for (const reader of readers) { reader.close(); }
    fs.rmSync(root, { recursive: true, force: true });
  });

  function register(graph: Graph | undefined): void {
    let reader: SqliteReader | undefined;
    if (graph) {
      reader = new SqliteReader(writeGraph(root, graph, root));
      readers.push(reader);
    }
    const context = { subscriptions: [] } as unknown as ExtensionContext;
    registerBlastRadiusCommand(context, () => reader, tree, root);
    assert.strictEqual(context.subscriptions.length, 1);
  }

  /** The tree as `{ group label: sorted names from the root }`. */
  function shown(): Record<string, string[]> {
    const groups = tree.getChildren() as unknown as Array<{ label: string }>;
    return Object.fromEntries(groups.map((group) => {
      const items = tree.getChildren(group as never) as unknown as SymbolTreeItem[];
      return [group.label, items.map((i) => i.qualifiedName.replace(`${root}/`, '')).sort()];
    }));
  }

  const CHANGED = ['src/a.py', 'src/a.py::helper', 'src/a.py::inner', 'src/a.py::outer'];

  it('shows what the open file reaches in two steps', async () => {
    register(REAL_GRAPH);
    openEditor(path.join(root, 'src/a.py'), 1);
    await commands.executeCommand(COMMAND);

    assert.deepStrictEqual(shown(), {
      'Changed (4)': CHANGED,
      'Impacted (7)': [
        'src/b.py', 'src/b.py::Shop', 'src/b.py::Shop.use',
        'src/c.py', 'src/c.py::top',
        'tests/test_a.py', 'tests/test_a.py::test_outer',
      ],
    });
    assert.deepStrictEqual(recorded.messages, [
      { level: 'info', text: 'Blast radius: 7 nodes impacted across 3 files' },
    ]);
    assert.deepStrictEqual(recorded.executed, [[COMMAND], [FOCUS]]);
  });

  it('stops at the depth in the settings', async () => {
    setSetting('codeReviewGraph.blastRadiusDepth', 1);
    register(REAL_GRAPH);
    openEditor(path.join(root, 'src/a.py'), 1);
    await commands.executeCommand(COMMAND);

    assert.deepStrictEqual(shown(), {
      'Changed (4)': CHANGED,
      'Impacted (4)': [
        'src/b.py', 'src/b.py::Shop.use', 'tests/test_a.py', 'tests/test_a.py::test_outer',
      ],
    });
  });

  it('takes the whole file when the cursor is on no symbol', async () => {
    register(REAL_GRAPH);
    openEditor(path.join(root, 'src/a.py'), 999);
    await commands.executeCommand(COMMAND);
    assert.deepStrictEqual(shown()['Changed (4)'], CHANGED);
  });

  it('shows a file nothing depends on as changed, with nothing impacted', async () => {
    register(REAL_GRAPH);
    openEditor(path.join(root, 'src/d.py'), 1);
    await commands.executeCommand(COMMAND);
    assert.deepStrictEqual(shown(), { 'Changed (2)': ['src/d.py', 'src/d.py::alone'] });
    assert.deepStrictEqual(recorded.messages, [
      { level: 'info', text: 'Blast radius: 0 nodes impacted across 0 files' },
    ]);
  });

  for (const [name, graph, file] of [
    ['an empty graph', EMPTY_GRAPH, 'src/a.py'],
    ['a file the graph does not hold', REAL_GRAPH, 'src/new.py'],
  ] as const) {
    it(`clears the last results for ${name}`, async () => {
      register(REAL_GRAPH);
      openEditor(path.join(root, 'src/a.py'), 1);
      await commands.executeCommand(COMMAND);

      register(graph);
      openEditor(path.join(root, file), 1);
      await commands.executeCommand(COMMAND);
      assert.deepStrictEqual(shown(), {});
      assert.deepStrictEqual(recorded.messages.at(-1), {
        level: 'info', text: 'Blast radius: 0 nodes impacted across 0 files',
      });
    });
  }

  it('asks for a graph, then for an open file', async () => {
    register(undefined);
    await commands.executeCommand(COMMAND);
    register(REAL_GRAPH);
    await commands.executeCommand(COMMAND);
    assert.deepStrictEqual(recorded.messages, [
      { level: 'warning', text: 'Code Graph: No graph database loaded.' },
      { level: 'warning', text: 'Open a file first' },
    ]);
    assert.deepStrictEqual(shown(), {});
    assert.deepStrictEqual(recorded.executed, [[COMMAND], [COMMAND]]);
  });
});
