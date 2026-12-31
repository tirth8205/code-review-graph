import * as assert from 'assert';
import { it } from 'node:test';

/**
 * A test for something the extension gets wrong today.
 *
 * It passes while `check` fails, and fails once `check` passes. So whoever
 * mends the gap is told to turn it into a plain test.
 */
export function knownGap(gap: string, check: () => void | Promise<void>): void {
  it(`known gap: ${gap}`, async () => {
    try {
      await check();
    } catch (err) {
      if (err instanceof assert.AssertionError) { return; }
      throw err;
    }
    assert.fail('This gap is closed. Make it a plain it() test.');
  });
}
