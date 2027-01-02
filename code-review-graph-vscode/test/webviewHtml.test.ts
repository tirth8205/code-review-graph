/**
 * Names in a graph come from other people's code. The graph view must show
 * them as text, never as markup, and its page must let no other script run.
 *
 * The page and the script are the real ones: the test opens the panel, runs
 * the script on the panel's page and passes messages between the two.
 */

import * as assert from 'assert';
import { after, afterEach, before, beforeEach, describe, it } from 'node:test';
import * as fs from 'fs';
import * as path from 'path';
import { buildSync } from 'esbuild';
import type { Uri as VsCodeUri } from 'vscode';
import { SqliteReader } from '../src/backend/sqlite';
import { GraphWebviewPanel } from '../src/views/graphWebview';
import { EMPTY_GRAPH, Graph, REAL_GRAPH, tempDir, writeGraph } from './graph-fixture';
import { knownGap } from './known-gap';
import { Page, PageElement } from './page-stub';
import {
  FakeWebviewPanel, openWorkspace, recorded, reset, setSetting, Uri, ViewColumn,
} from './vscode-stub';

const EXTENSION = path.resolve('/extension');
const SCRIPT_URI = `https://webview.example${path.join(EXTENSION, 'dist', 'webview', 'graph.js')}`;

/** A name that would run a script if the page took it as markup. */
const HOSTILE = '</script><script>alert(1)</script><img src=x onerror="alert(\'a&b\')">';
const HOSTILE_ESCAPED = '&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;'
  + '&lt;img src=x onerror="alert(\'a&amp;b\')"&gt;';

const HOSTILE_GRAPH: Graph = {
  nodes: [
    { kind: 'File', file: 'src/a.py', symbol: '', start: 1, end: 9 },
    { kind: 'File', file: `src/${HOSTILE}.py`, symbol: '', start: 1, end: 5 },
    {
      kind: `Kind${HOSTILE}`, file: `src/${HOSTILE}.py`, symbol: HOSTILE, start: 2, end: 4,
      params: `(p=${HOSTILE})`, returnType: `list[${HOSTILE}]`,
    },
  ],
  edges: [{ kind: 'CALLS', source: 'src/a.py', target: `src/${HOSTILE}.py::${HOSTILE}`, line: 1 }],
};

describe('the graph web view', () => {
  const dir = tempDir();
  const readers: SqliteReader[] = [];
  let script: string;

  before(() => {
    // The page script as esbuild.mjs bundles it.
    script = buildSync({
      entryPoints: [path.join('src', 'webview', 'graph.ts')],
      bundle: true, format: 'iife', platform: 'browser', target: 'es2022', write: false,
    }).outputFiles[0].text;
  });
  beforeEach(reset);
  afterEach(() => {
    for (const panel of recorded.webviewPanels) { panel.dispose(); }
  });
  after(() => {
    for (const reader of readers) { reader.close(); }
    fs.rmSync(dir, { recursive: true, force: true });
  });

  function openPanel(graph: Graph, root = ''): FakeWebviewPanel {
    const reader = new SqliteReader(writeGraph(dir, graph, root));
    readers.push(reader);
    GraphWebviewPanel.createOrShow(Uri.file(EXTENSION) as unknown as VsCodeUri, reader);
    return recorded.webviewPanels[recorded.webviewPanels.length - 1];
  }

  /** Open the panel, load its page and let the two exchange their messages. */
  function openPage(graph: Graph, root = ''): Page {
    const panel = openPanel(graph, root);
    const page = new Page(panel.webview.html);
    page.run(script, (message) => panel.receive(message));
    for (const message of panel.posted) { page.message(message); }
    return page;
  }

  /** The shape drawn for a node, found by the label a screen reader reads. */
  function shape(page: Page, label: string): PageElement {
    const shapes = page.element('graph-area').querySelectorAll('path.node-shape');
    const found = shapes.filter((s) => s.getAttribute('aria-label') === label);
    assert.strictEqual(found.length, 1, `one shape labelled ${label}`);
    return found[0];
  }

  // -- Escaping -----------------------------------------------------------

  it('escapes every name in the box shown over a node', () => {
    const page = openPage(HOSTILE_GRAPH);
    const node = shape(page, `Kind${HOSTILE}: ${HOSTILE}`);
    const box = `<strong>${HOSTILE_ESCAPED}</strong><br/>`
      + `<span class="tooltip-kind">Kind${HOSTILE_ESCAPED}</span><br/>`
      + `<span class="tooltip-path">src/${HOSTILE_ESCAPED}.py</span>`
      + '<br/>Lines 2-4'
      + `<br/><span class="tooltip-params">(p=${HOSTILE_ESCAPED})</span>`
      + ` <span class="tooltip-return">&rarr; list[${HOSTILE_ESCAPED}]</span>`;

    node.fire('mouseenter');
    assert.deepStrictEqual(page.markup, [box]);
    node.fire('mouseleave');
    node.fire('focus');
    assert.deepStrictEqual(page.markup, [box, box]);
  });

  it('draws names as text, and gives the page no other markup', () => {
    const page = openPage(HOSTILE_GRAPH);
    const area = page.element('graph-area');
    assert.deepStrictEqual(
      area.querySelectorAll('text').map((label) => label.textContent),
      [`src/${HOSTILE}.py`, HOSTILE, 'src/a.py'],
    );
    assert.strictEqual(page.element('node-count').textContent, '3 nodes, 1 edges');
    shape(page, `Kind${HOSTILE}: ${HOSTILE}`).fire('click');
    page.message({ command: 'highlightNode', qualifiedName: `src/${HOSTILE}.py::${HOSTILE}` });
    page.message({ command: 'setTheme', theme: 'light' });
    assert.deepStrictEqual(page.markup, []);
  });

  it('puts no name from the graph in the HTML of the page', () => {
    const withoutNonce = (html: string) => html.replace(/[0-9a-f]{32}/g, 'NONCE');
    const hostile = openPanel(HOSTILE_GRAPH);
    hostile.receive({ command: 'ready' });
    hostile.dispose();
    const empty = openPanel(EMPTY_GRAPH);
    assert.strictEqual(withoutNonce(hostile.webview.html), withoutNonce(empty.webview.html));
    assert.strictEqual(hostile.posted[0].command, 'setData');
  });

  // -- Content security policy --------------------------------------------

  it('has a policy that lets only its own script run', () => {
    const { webview, options } = openPanel(REAL_GRAPH);
    const { html } = webview;
    const metas = [...html.matchAll(
      /<meta http-equiv="Content-Security-Policy" content="([^"]*)">/g,
    )];
    assert.strictEqual(metas.length, 1);
    const policy = Object.fromEntries(metas[0][1].split(';').map((rule) => rule.trim())
      .filter(Boolean).map((rule) => {
        const [name, ...sources] = rule.split(/\s+/);
        return [name, sources];
      }));
    const nonce = /^'nonce-([0-9a-f]{32})'$/.exec(policy['script-src'].join(' '))?.[1];
    assert.ok(nonce, 'scripts need a nonce of 128 random bits');
    assert.deepStrictEqual(policy, {
      'default-src': ["'none'"],
      'script-src': [`'nonce-${nonce}'`],
      'style-src': ["'unsafe-inline'"],
      'img-src': [webview.cspSource],
    });

    // It comes before anything it must control, and the page breaks no rule.
    assert.ok(html.indexOf(metas[0][0]) < html.search(/<(style|script|link|img|body)\b/));
    assert.deepStrictEqual(html.match(/<script\b.*/g), [
      `<script nonce="${nonce}" src="${SCRIPT_URI}"></script>`,
    ]);
    assert.doesNotMatch(html, /\son\w+\s*=|javascript:/i);

    assert.strictEqual(options.enableScripts, true);
    assert.deepStrictEqual(
      options.localResourceRoots?.map((uri) => uri.fsPath), [path.join(EXTENSION, 'dist')],
    );
  });

  it('uses a new nonce for each page', () => {
    const nonces = [1, 2, 3].map(() => {
      const panel = openPanel(REAL_GRAPH);
      panel.dispose();
      return /nonce="([^"]+)"/.exec(panel.webview.html)?.[1];
    });
    assert.strictEqual(new Set(nonces).size, 3);
  });

  // -- The graph it shows -------------------------------------------------

  it('sends the whole graph, or the first nodes up to the limit in the settings', () => {
    const panel = openPanel(REAL_GRAPH);
    panel.receive({ command: 'ready' });
    const sent = panel.posted[0] as { nodes: unknown[]; edges: unknown[]; truncated: boolean };
    assert.deepStrictEqual(
      [sent.nodes.length, sent.edges.length, sent.truncated], [13, 18, false],
    );
    assert.deepStrictEqual(panel.posted[1], { command: 'setTheme', theme: 'dark' });
    panel.dispose();

    setSetting('codeReviewGraph.graph.maxNodes', 4);
    const page = openPage(REAL_GRAPH);
    // The four nodes of src/a.py, with three edges that hold and two that call.
    assert.strictEqual(page.element('node-count').textContent, '4 nodes, 5 edges');
    assert.match(page.element('truncation-warning').textContent, /Showing 4 of more nodes/);
  });

  it('shows a note in place of an empty graph', () => {
    const page = openPage(EMPTY_GRAPH);
    assert.strictEqual(page.element('empty-state').style.display, 'block');
    assert.strictEqual(page.element('graph-area').querySelector('svg')?.style.display, 'none');
  });

  it('copies the drawing the page sends for Export SVG', async () => {
    openPanel(REAL_GRAPH).receive({ command: 'exportSvg', svg: '<svg></svg>' });
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepStrictEqual(recorded.clipboard, ['<svg></svg>']);
    assert.deepStrictEqual(recorded.messages, [
      { level: 'info', text: 'Code Graph: SVG copied to clipboard.' },
    ]);
  });

  /** Click a node of the real graph and return the files that open. */
  async function click(label: string): Promise<typeof recorded.opened> {
    openWorkspace(dir);
    shape(openPage(REAL_GRAPH, dir), label).fire('click');
    await new Promise((resolve) => setImmediate(resolve));
    return recorded.opened;
  }

  it('opens one file, at the line of the node, for a click', async () => {
    const opened = await click('Function: inner');
    assert.deepStrictEqual(opened.map((o) => [path.basename(o.path), o.line]), [['a.py', 5]]);
    assert.strictEqual(recorded.webviewPanels[0].column, ViewColumn.Beside);
  });

  // The CLI stores whole paths, and the panel puts the workspace in front.
  knownGap('a click opens the wrong path when the graph stores whole paths', async () => {
    const opened = await click('Function: inner');
    assert.deepStrictEqual(opened.map((o) => o.path), [path.join(dir, 'src', 'a.py')]);
  });
});
