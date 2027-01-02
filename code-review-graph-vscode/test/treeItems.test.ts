/**
 * The rows of the extension's trees: their text, their icons, where a click
 * leads and the order they come in.
 */

import * as assert from 'assert';
import { after, beforeEach, describe, it } from 'node:test';
import * as fs from 'fs';
import type { GraphNode } from '../src/backend/sqlite';
import { SqliteReader } from '../src/backend/sqlite';
import {
  BlastRadiusGroupItem,
  EdgeTreeItem,
  FileTreeItem,
  StatsItem,
  SymbolTreeItem,
} from '../src/views/treeItems';
import {
  BlastRadiusTreeProvider,
  CodeGraphTreeProvider,
  StatsTreeProvider,
} from '../src/views/treeView';
import { EMPTY_GRAPH, Graph, REAL_GRAPH, tempDir, writeGraph } from './graph-fixture';
import { reset, TreeItem, TreeItemCollapsibleState } from './vscode-stub';

const { None, Collapsed, Expanded } = TreeItemCollapsibleState;

/** The parts of a row a user sees, and the value its menu is chosen by. */
function look(item: unknown): Record<string, unknown> {
  const { label, description, iconPath, contextValue, collapsibleState } = item as TreeItem;
  return { label, description, icon: iconPath?.id, contextValue, collapsibleState };
}

/** The file and 0-based line a click on a row opens. */
function target(item: unknown): unknown {
  const command = (item as TreeItem).command;
  assert.strictEqual(command?.command, 'vscode.open');
  const [uri, options] = command.arguments as [
    { fsPath: string }, { selection: { start: { line: number } } } | undefined,
  ];
  return [uri.fsPath, options?.selection.start.line];
}

describe('a file row', () => {
  it('shows the file name, with its path from the root beside it', () => {
    const item = new FileTreeItem('/repo/src/a.py', '/repo');
    assert.deepStrictEqual(look(item), {
      label: 'a.py', description: 'src/a.py', icon: 'file', contextValue: 'node-file',
      collapsibleState: Collapsed,
    });
    assert.strictEqual(item.tooltip, '/repo/src/a.py');
    assert.deepStrictEqual(target(item), ['/repo/src/a.py', undefined]);
  });

  it('does not repeat the name of a file at the root', () => {
    assert.strictEqual(new FileTreeItem('/repo/setup.py', '/repo').description, '');
  });
});

describe('a symbol row', () => {
  for (const [kind, label, icon, contextValue] of [
    ['Function', 'pay()', 'symbol-method', 'node-function'],
    ['Test', 'pay()', 'testing-run-icon', 'node-test'],
    ['Class', 'pay', 'symbol-class', 'node-class'],
    ['Type', 'pay', 'symbol-interface', 'node-type'],
    ['DocSection', 'pay', 'symbol-misc', 'node-function'],
  ]) {
    it(`shows a ${kind} as "${label}" with the icon ${icon}`, () => {
      const item = new SymbolTreeItem('/r/a.py::pay', 'pay', kind, '/r/a.py', 5, 8);
      assert.deepStrictEqual(look(item), {
        label, description: `${kind.toLowerCase()} \u00b7 L5\u20138`, icon, contextValue,
        collapsibleState: Collapsed,
      });
      assert.strictEqual(item.tooltip, '/r/a.py::pay');
      assert.deepStrictEqual(target(item), ['/r/a.py', 4]);
    });
  }

  it('shows only the lines it knows', () => {
    const start = new SymbolTreeItem('a::f', 'f', 'Function', '/r/a.py', 5, null);
    assert.strictEqual(start.description, 'function \u00b7 L5');
    const none = new SymbolTreeItem('a::f', 'f', 'Function', '/r/a.py', null, null);
    assert.strictEqual(none.description, 'function');
    assert.deepStrictEqual(target(none), ['/r/a.py', 0]);
  });
});

describe('an edge row', () => {
  for (const [kind, out, outIcon, into, intoIcon] of [
    ['CALLS', 'calls', 'arrow-right', 'called by', 'arrow-left'],
    ['IMPORTS_FROM', 'imports', 'package', 'imported by', 'package'],
    ['INHERITS', 'inherits from', 'type-hierarchy', 'inherited by', 'type-hierarchy'],
    ['IMPLEMENTS', 'implements', 'symbol-interface', 'implemented by', 'symbol-interface'],
    ['TESTED_BY', 'tested by', 'testing-run-icon', 'tests', 'testing-run-icon'],
    ['CONTAINS', 'contains', 'symbol-namespace', 'contained in', 'symbol-namespace'],
    ['DEPENDS_ON', 'depends on', 'references', 'depended on by', 'references'],
  ]) {
    it(`reads "${out}" one way and "${into}" the other for ${kind}`, () => {
      const outgoing = new EdgeTreeItem(kind, 'outgoing', '/r/b.py::Shop.use', '/r/b.py', 5);
      assert.deepStrictEqual(look(outgoing), {
        label: `\u2192 ${out} Shop.use`, description: undefined, icon: outIcon,
        contextValue: 'edge', collapsibleState: None,
      });
      assert.strictEqual(outgoing.tooltip, `\u2192 ${out} /r/b.py::Shop.use`);
      assert.deepStrictEqual(target(outgoing), ['/r/b.py', 4]);

      const incoming = new EdgeTreeItem(kind, 'incoming', '/r/b.py', '/r/b.py', 0);
      assert.deepStrictEqual(look(incoming), {
        label: `\u2190 ${into} b.py`, description: undefined, icon: intoIcon,
        contextValue: 'edge', collapsibleState: None,
      });
      assert.deepStrictEqual(target(incoming), ['/r/b.py', 0]);
    });
  }

  it('reads as the kind itself when the kind is new', () => {
    const item = new EdgeTreeItem('REFERENCES', 'outgoing', '/r/b.py::x', '/r/b.py', 1);
    assert.strictEqual(item.label, '\u2192 references x');
  });
});

describe('the trees over a graph', () => {
  const root = tempDir();
  const readers: SqliteReader[] = [];

  beforeEach(reset);
  after(() => {
    for (const reader of readers) { reader.close(); }
    fs.rmSync(root, { recursive: true, force: true });
  });

  function open(graph: Graph): SqliteReader {
    const reader = new SqliteReader(writeGraph(root, graph, root));
    readers.push(reader);
    return reader;
  }

  function labels(items: unknown): unknown[] {
    return (items as TreeItem[]).map((item) => item.label);
  }

  it('lists files by path, whatever the case of their letters', () => {
    const file = (name: string) => ({ kind: 'File', file: name, symbol: '', start: 1, end: 1 });
    const graph = { nodes: ['src/b.py', 'src/C.py', 'lib/z.py', 'src/a.py'].map(file), edges: [] };
    const tree = new CodeGraphTreeProvider(open(graph), root);
    const paths = (tree.getChildren() as unknown as TreeItem[]).map((item) => item.description);
    assert.deepStrictEqual(paths, ['lib/z.py', 'src/a.py', 'src/b.py', 'src/C.py']);
  });

  it('lists the symbols of a file by line, without the file itself', () => {
    const tree = new CodeGraphTreeProvider(open(REAL_GRAPH), root);
    const [a, b] = tree.getChildren() as never[];
    assert.deepStrictEqual(labels(tree.getChildren(a)), ['helper()', 'outer()', 'inner()']);
    assert.deepStrictEqual(labels(tree.getChildren(b)), ['Shop', 'use()']);
  });

  it('lists what a symbol uses, then what uses it, without who contains it', () => {
    const tree = new CodeGraphTreeProvider(open(REAL_GRAPH), root);
    const [a] = tree.getChildren() as never[];
    const outer = (tree.getChildren(a) as never[])[1];
    const edges = tree.getChildren(outer) as never[];
    assert.deepStrictEqual(labels(edges), [
      '\u2192 calls inner',
      '\u2192 tested by test_outer',
      '\u2190 called by Shop.use',
      '\u2190 called by test_outer',
    ]);
    // A click goes to where the other symbol starts, not to the call.
    assert.deepStrictEqual(edges.map(target), [
      [`${root}/src/a.py`, 5],
      [`${root}/tests/test_a.py`, 3],
      [`${root}/src/b.py`, 4],
      [`${root}/tests/test_a.py`, 3],
    ]);
    assert.deepStrictEqual(tree.getChildren(edges[0]), []);
  });

  it('shows changed nodes before impacted ones, and hides an empty group', () => {
    const node = (name: string): GraphNode => ({
      id: 1, kind: 'Function', name, qualifiedName: `/r/a.py::${name}`, filePath: '/r/a.py',
      lineStart: 1, lineEnd: 2, language: 'python', parentName: null, params: null,
      returnType: null, modifiers: null, isTest: false, fileHash: null,
    });
    const tree = new BlastRadiusTreeProvider();
    let refreshes = 0;
    tree.onDidChangeTreeData(() => { refreshes += 1; });
    assert.deepStrictEqual(tree.getChildren(), []);

    tree.setResults([node('one')], [node('three'), node('two')]);
    const groups = tree.getChildren() as never[];
    assert.deepStrictEqual(groups.map(look), [
      {
        label: 'Changed (1)', description: undefined, icon: 'flame',
        contextValue: 'blast-radius-changed', collapsibleState: Expanded,
      },
      {
        label: 'Impacted (2)', description: undefined, icon: 'broadcast',
        contextValue: 'blast-radius-impacted', collapsibleState: Expanded,
      },
    ]);
    assert.deepStrictEqual(groups.map((g) => labels(tree.getChildren(g))), [
      ['one()'], ['three()', 'two()'],
    ]);

    tree.setResults([], [node('two')]);
    assert.deepStrictEqual(labels(tree.getChildren()), ['Impacted (1)']);
    tree.clear();
    assert.deepStrictEqual(tree.getChildren(), []);
    assert.strictEqual(refreshes, 3);
    assert.strictEqual(
      new BlastRadiusGroupItem('impacted', 3).tooltip, '3 transitively impacted node(s)',
    );
  });

  it('lists the figures of a graph in a fixed order', () => {
    const rows = (graph: Graph) => (new StatsTreeProvider(open(graph)).getChildren() as TreeItem[])
      .map((item) => [item.label, item.description]);
    assert.deepStrictEqual(rows(REAL_GRAPH), [
      ['Files', '5'],
      ['Total Nodes', '13'],
      ['Total Edges', '18'],
      ['Languages', 'python'],
      ['Last Updated', '2026-12-30T19:11:59'],
      ['Embeddings', 'none'],
    ]);
    assert.deepStrictEqual(rows(EMPTY_GRAPH).slice(0, 4), [
      ['Files', '0'], ['Total Nodes', '0'], ['Total Edges', '0'], ['Languages', 'none'],
    ]);
    assert.strictEqual(new StatsItem('Files', '5').tooltip, 'Files: 5');
  });
});
