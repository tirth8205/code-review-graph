/**
 * The symbol under the cursor is the innermost one whose lines hold it.
 */

import * as assert from 'assert';
import { after, before, beforeEach, describe, it } from 'node:test';
import * as fs from 'fs';
import * as path from 'path';
import { SqliteReader } from '../src/backend/sqlite';
import { navigateToNode, resolveNodeAtCursor } from '../src/features/cursorResolver';
import { REAL_GRAPH, tempDir, writeGraph } from './graph-fixture';
import { openEditor, recorded, reset } from './vscode-stub';

describe('the symbol under the cursor', () => {
  const dir = tempDir();
  const file = path.join(dir, 'src', 'a.py');
  let reader: SqliteReader;

  before(() => { reader = new SqliteReader(writeGraph(dir, REAL_GRAPH, dir)); });
  beforeEach(reset);
  after(() => {
    reader.close();
    fs.rmSync(dir, { recursive: true, force: true });
  });

  /** Name of the symbol found with the cursor on a 1-based line of src/a.py. */
  function symbolAt(line: number): string | undefined {
    openEditor(file, line);
    return resolveNodeAtCursor(reader)?.qualifiedName;
  }

  it('is found on the first and the last line of a function', () => {
    assert.strictEqual(symbolAt(1), `${file}::helper`);
    assert.strictEqual(symbolAt(2), `${file}::helper`);
    assert.strictEqual(symbolAt(5), `${file}::outer`);
    assert.strictEqual(symbolAt(8), `${file}::outer`);
  });

  it('is the file between functions and on the last line of the file', () => {
    assert.strictEqual(symbolAt(3), file);
    assert.strictEqual(symbolAt(4), file);
    assert.strictEqual(symbolAt(9), file);
  });

  it('is the nested function, not the one around it', () => {
    assert.strictEqual(symbolAt(6), `${file}::inner`);
    assert.strictEqual(symbolAt(7), `${file}::inner`);
  });

  it('is nothing past the end, in a file the graph does not hold, or with no editor', () => {
    assert.strictEqual(symbolAt(10), undefined);
    openEditor(path.join(dir, 'src', 'other.py'), 1);
    assert.strictEqual(resolveNodeAtCursor(reader), undefined);
    reset();
    assert.strictEqual(resolveNodeAtCursor(reader), undefined);
  });

  it('opens in the editor at its first line', async () => {
    const inner = reader.getNode(`${file}::inner`);
    assert.ok(inner);
    await navigateToNode(inner);
    await navigateToNode({ ...inner, lineStart: null });
    assert.deepStrictEqual(recorded.opened, [{ path: file, line: 5 }, { path: file, line: 0 }]);
  });
});
