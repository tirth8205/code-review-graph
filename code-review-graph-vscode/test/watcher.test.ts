/**
 * One build writes graph.db many times. The watcher waits for a quiet half
 * second and then asks for one refresh.
 */

import * as assert from 'assert';
import * as path from 'path';
import { afterEach, beforeEach, describe, it, mock } from 'node:test';
import { GraphWatcher } from '../src/backend/watcher';
import { knownGap } from './known-gap';
import { FakeFileSystemWatcher, recorded, reset, Uri } from './vscode-stub';

const DB = path.resolve('/repo/.code-review-graph/graph.db');
const QUIET_MS = 500;

describe('GraphWatcher', () => {
  let refreshes: number;
  let watcher: GraphWatcher;
  let disk: FakeFileSystemWatcher;

  beforeEach(() => {
    reset();
    mock.timers.enable({ apis: ['setTimeout'] });
    refreshes = 0;
    watcher = new GraphWatcher(DB, () => { refreshes += 1; });
    disk = recorded.fileWatchers[0];
  });
  afterEach(() => mock.timers.reset());

  /** Write to the database 50 times, 10 ms apart. */
  function burst(): void {
    for (let i = 0; i < 50; i++) {
      disk.changed.fire(Uri.file(DB));
      mock.timers.tick(10);
    }
  }

  it('watches only the graph database', () => {
    assert.strictEqual(recorded.fileWatchers.length, 1);
    assert.strictEqual(disk.pattern.baseUri.fsPath, path.dirname(DB));
    assert.strictEqual(disk.pattern.pattern, 'graph.db');
  });

  it('gives one refresh for many quick changes, once they stop', () => {
    burst();
    assert.strictEqual(refreshes, 0);
    mock.timers.tick(QUIET_MS - 10 - 1);
    assert.strictEqual(refreshes, 0, 'too early');
    mock.timers.tick(1);
    assert.strictEqual(refreshes, 1);
    mock.timers.tick(QUIET_MS * 10);
    assert.strictEqual(refreshes, 1, 'only once');
  });

  it('gives a refresh for each burst', () => {
    burst();
    mock.timers.tick(QUIET_MS);
    burst();
    mock.timers.tick(QUIET_MS);
    assert.strictEqual(refreshes, 2);
  });

  it('counts a new database and a change to it as one', () => {
    disk.created.fire(Uri.file(DB));
    disk.changed.fire(Uri.file(DB));
    mock.timers.tick(QUIET_MS);
    assert.strictEqual(refreshes, 1);
  });

  it('gives no refresh for a change after dispose, and lets go of the disk', () => {
    watcher.dispose();
    burst();
    disk.created.fire(Uri.file(DB));
    mock.timers.tick(QUIET_MS);
    assert.strictEqual(refreshes, 0);
    assert.strictEqual(disk.disposed, true);
    assert.strictEqual(disk.changed.listenerCount + disk.created.listenerCount, 0);
    watcher.dispose(); // safe twice
  });

  knownGap('a refresh already waiting still fires after dispose', () => {
    disk.changed.fire(Uri.file(DB));
    watcher.dispose();
    mock.timers.tick(QUIET_MS);
    assert.strictEqual(refreshes, 0);
  });
});
