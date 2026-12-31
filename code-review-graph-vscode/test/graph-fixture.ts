/**
 * A small real graph for the tests: the nodes and edges `code-review-graph
 * build` writes for the sources below, in the tables and indexes it makes.
 */

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import Database from 'better-sqlite3';

/** The sources the rows below were built from. */
export const SOURCES: Record<string, string> = {
  'src/a.py':
    'def helper():\n    return 1\n\n\n'
    + 'def outer():\n    def inner():\n        return helper()\n    return inner()\n',
  'src/b.py':
    'from src.a import outer\n\n\n'
    + 'class Shop:\n    def use(self):\n        return outer()\n',
  'src/c.py':
    'from src.b import Shop\n\n\n'
    + 'def top():\n    return Shop().use()\n',
  'src/d.py': 'def alone():\n    return 2\n',
  'tests/test_a.py':
    'from src.a import outer\n\n\n'
    + 'def test_outer():\n    assert outer() == 1\n',
};

export interface NodeRow {
  kind: string;
  /** Path from the root of the repository. */
  file: string;
  /** Name after the `::`, such as `Shop.use`. Empty for a File node. */
  symbol: string;
  start: number;
  end: number;
  params?: string;
  returnType?: string;
}

export interface EdgeRow {
  kind: string;
  source: string;
  target: string;
  line: number;
}

export interface Graph {
  nodes: NodeRow[];
  edges: EdgeRow[];
}

export const EMPTY_GRAPH: Graph = { nodes: [], edges: [] };

export const REAL_GRAPH: Graph = {
  nodes: [
    { kind: 'File', file: 'src/a.py', symbol: '', start: 1, end: 9 },
    { kind: 'Function', file: 'src/a.py', symbol: 'helper', start: 1, end: 2, params: '()' },
    { kind: 'Function', file: 'src/a.py', symbol: 'outer', start: 5, end: 8, params: '()' },
    { kind: 'Function', file: 'src/a.py', symbol: 'inner', start: 6, end: 7, params: '()' },
    { kind: 'File', file: 'src/b.py', symbol: '', start: 1, end: 7 },
    { kind: 'Class', file: 'src/b.py', symbol: 'Shop', start: 4, end: 6 },
    { kind: 'Function', file: 'src/b.py', symbol: 'Shop.use', start: 5, end: 6, params: '(self)' },
    { kind: 'File', file: 'src/c.py', symbol: '', start: 1, end: 6 },
    { kind: 'Function', file: 'src/c.py', symbol: 'top', start: 4, end: 5, params: '()' },
    { kind: 'File', file: 'src/d.py', symbol: '', start: 1, end: 3 },
    { kind: 'Function', file: 'src/d.py', symbol: 'alone', start: 1, end: 2, params: '()' },
    { kind: 'File', file: 'tests/test_a.py', symbol: '', start: 1, end: 6 },
    { kind: 'Test', file: 'tests/test_a.py', symbol: 'test_outer', start: 4, end: 5, params: '()' },
  ],
  edges: [
    { kind: 'CONTAINS', source: 'src/a.py', target: 'src/a.py::helper', line: 1 },
    { kind: 'CONTAINS', source: 'src/a.py', target: 'src/a.py::outer', line: 5 },
    { kind: 'CONTAINS', source: 'src/a.py', target: 'src/a.py::inner', line: 6 },
    { kind: 'CALLS', source: 'src/a.py::inner', target: 'src/a.py::helper', line: 7 },
    { kind: 'CALLS', source: 'src/a.py::outer', target: 'src/a.py::inner', line: 8 },
    { kind: 'IMPORTS_FROM', source: 'src/b.py', target: 'src/a.py', line: 1 },
    { kind: 'CONTAINS', source: 'src/b.py', target: 'src/b.py::Shop', line: 4 },
    { kind: 'CONTAINS', source: 'src/b.py::Shop', target: 'src/b.py::Shop.use', line: 5 },
    { kind: 'CALLS', source: 'src/b.py::Shop.use', target: 'src/a.py::outer', line: 6 },
    { kind: 'IMPORTS_FROM', source: 'src/c.py', target: 'src/b.py', line: 1 },
    { kind: 'CONTAINS', source: 'src/c.py', target: 'src/c.py::top', line: 4 },
    { kind: 'CALLS', source: 'src/c.py::top', target: 'src/b.py::Shop.use', line: 5 },
    { kind: 'CALLS', source: 'src/c.py::top', target: 'src/b.py::Shop', line: 5 },
    { kind: 'CONTAINS', source: 'src/d.py', target: 'src/d.py::alone', line: 1 },
    { kind: 'IMPORTS_FROM', source: 'tests/test_a.py', target: 'src/a.py', line: 1 },
    { kind: 'CONTAINS', source: 'tests/test_a.py', target: 'tests/test_a.py::test_outer', line: 4 },
    { kind: 'CALLS', source: 'tests/test_a.py::test_outer', target: 'src/a.py::outer', line: 5 },
    {
      kind: 'TESTED_BY', source: 'src/a.py::outer', target: 'tests/test_a.py::test_outer',
      line: 5,
    },
  ],
};

const SCHEMA_SQL = `
CREATE TABLE nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL UNIQUE,
    file_path TEXT NOT NULL,
    line_start INTEGER,
    line_end INTEGER,
    language TEXT,
    parent_name TEXT,
    params TEXT,
    return_type TEXT,
    modifiers TEXT,
    is_test INTEGER DEFAULT 0,
    file_hash TEXT,
    extra TEXT DEFAULT '{}',
    updated_at REAL NOT NULL
);
CREATE INDEX idx_nodes_file ON nodes(file_path);
CREATE TABLE edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    source_qualified TEXT NOT NULL,
    target_qualified TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line INTEGER DEFAULT 0,
    extra TEXT DEFAULT '{}',
    updated_at REAL NOT NULL
);
CREATE INDEX idx_edges_source_kind ON edges(source_qualified, kind);
CREATE INDEX idx_edges_target_kind ON edges(target_qualified, kind);
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO metadata VALUES ('schema_version', '15'), ('last_updated', '2026-12-30T19:11:59');
`;

/** A new temporary folder, by its real path (macOS links its own). */
export function tempDir(): string {
  return fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'crg-test-')));
}

/** Write each source file under `root`. */
export function writeSources(root: string): void {
  for (const [file, text] of Object.entries(SOURCES)) {
    const target = path.join(root, file);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, text);
  }
}

/**
 * Write `graph` to a new database in `dir` and return its path.
 *
 * The CLI stores whole paths, so every path starts with `root`. Pass an empty
 * `root` to store them as they stand above.
 */
export function writeGraph(dir: string, graph: Graph, root: string): string {
  const full = (name: string): string => (root ? `${root}/${name}` : name);
  const dbPath = path.join(dir, `graph-${fs.readdirSync(dir).length}.db`);
  const db = new Database(dbPath);
  db.exec(SCHEMA_SQL);

  const addNode = db.prepare(`
    INSERT INTO nodes (kind, name, qualified_name, file_path, line_start, line_end,
      language, params, return_type, is_test, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, 'python', ?, ?, ?, 0)
  `);
  for (const n of graph.nodes) {
    const isFile = n.kind === 'File';
    addNode.run(
      n.kind,
      isFile ? full(n.file) : n.symbol.slice(n.symbol.lastIndexOf('.') + 1),
      isFile ? full(n.file) : `${full(n.file)}::${n.symbol}`,
      full(n.file),
      n.start,
      n.end,
      n.params ?? null,
      n.returnType ?? null,
      n.kind === 'Test' ? 1 : 0,
    );
  }

  const addEdge = db.prepare(`
    INSERT INTO edges (kind, source_qualified, target_qualified, file_path, line, updated_at)
    VALUES (?, ?, ?, ?, ?, 0)
  `);
  for (const e of graph.edges) {
    addEdge.run(e.kind, full(e.source), full(e.target), full(e.source.split('::')[0]), e.line);
  }

  db.close();
  return dbPath;
}
