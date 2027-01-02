/**
 * A small stand-in for the browser page the graph script runs in.
 *
 * It holds the parts of the DOM the script and D3 use, with one job: to tell
 * text from markup. Text set on an element reads back escaped, as in a
 * browser, and every string handed to the page as markup is written down.
 */

import * as vm from 'vm';

type Handler = (event: unknown) => unknown;

/** Text as a browser writes it out inside an element. */
function escapeText(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/\u00a0/g, '&nbsp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

export class PageElement {
  parentNode: PageElement | null = null;
  readonly children: PageElement[] = [];
  readonly attributes = new Map<string, string>();
  readonly style: Record<string, unknown> = { setProperty(): void {} };
  readonly classList = { add(): void {}, remove(): void {}, toggle(): void {} };
  readonly clientWidth = 800;
  readonly clientHeight = 600;
  readonly namespaceURI = 'http://www.w3.org/2000/svg';
  value = '';
  disabled = false;
  private readonly handlers = new Map<string, Set<Handler>>();
  private content = '';

  constructor(readonly ownerDocument: Page, readonly tagName: string) {}

  // -- Text and markup ----------------------------------------------------

  get textContent(): string {
    return this.content + this.children.map((child) => child.textContent).join('');
  }

  set textContent(text: string) {
    this.children.length = 0;
    this.content = String(text);
  }

  get innerHTML(): string {
    if (this.children.length > 0) { throw new Error('page stub: only text can be read back'); }
    return escapeText(this.content);
  }

  set innerHTML(markup: string) {
    this.ownerDocument.markup.push(markup);
  }

  set outerHTML(markup: string) {
    this.ownerDocument.markup.push(markup);
  }

  insertAdjacentHTML(_where: string, markup: string): void {
    this.ownerDocument.markup.push(markup);
  }

  // -- Tree ---------------------------------------------------------------

  insertBefore(child: PageElement, next: PageElement | null): PageElement {
    child.remove();
    const at = next ? this.children.indexOf(next) : this.children.length;
    this.children.splice(at, 0, child);
    child.parentNode = this;
    return child;
  }

  appendChild(child: PageElement): PageElement {
    return this.insertBefore(child, null);
  }

  remove(): void {
    this.parentNode?.removeChild(this);
  }

  removeChild(child: PageElement): PageElement {
    this.children.splice(this.children.indexOf(child), 1);
    child.parentNode = null;
    return child;
  }

  /** 4, "follows", keeps D3 from moving elements that are in order. */
  compareDocumentPosition(): number {
    return 4;
  }

  /** Finds by tag, or by tag and one class. */
  querySelectorAll(selector: string): PageElement[] {
    const [tag, className] = selector.split('.');
    return this.children.flatMap((child) => [
      ...(child.tagName === tag && (!className || child.attributes.get('class') === className)
        ? [child] : []),
      ...child.querySelectorAll(selector),
    ]);
  }

  querySelector(selector: string): PageElement | null {
    return this.querySelectorAll(selector)[0] ?? null;
  }

  // -- Attributes and events ----------------------------------------------

  setAttribute(name: string, value: unknown): void {
    this.attributes.set(name, String(value));
  }

  getAttribute(name: string): string | null {
    return this.attributes.get(name) ?? null;
  }

  removeAttribute(name: string): void {
    this.attributes.delete(name);
  }

  addEventListener(type: string, handler: Handler): void {
    if (!this.handlers.has(type)) { this.handlers.set(type, new Set()); }
    this.handlers.get(type)?.add(handler);
  }

  removeEventListener(type: string, handler: Handler): void {
    this.handlers.get(type)?.delete(handler);
  }

  /** Act as the user: fire an event on this element. */
  fire(type: string, event: Record<string, unknown> = {}): void {
    for (const handler of this.handlers.get(type) ?? []) {
      handler.call(this, { type, target: this, ...event });
    }
  }
}

/** The page: `document` and `window` for one script. */
export class Page {
  /** Every string given to the page as markup, in order. */
  readonly markup: string[] = [];
  readonly documentElement = new PageElement(this, 'html');
  private readonly byId = new Map<string, PageElement>();
  private readonly window = new PageElement(this, 'window');

  /** Make a page with an element for each id in `html`. */
  constructor(html: string) {
    for (const [, tag, id] of html.matchAll(/<(\w+)[^>]*?\sid="([^"]+)"/g)) {
      const element = new PageElement(this, tag);
      this.byId.set(id, this.documentElement.appendChild(element));
    }
  }

  element(id: string): PageElement {
    const element = this.byId.get(id);
    if (!element) { throw new Error(`the page has no element with id "${id}"`); }
    return element;
  }

  getElementById(id: string): PageElement | null {
    return this.byId.get(id) ?? null;
  }

  createElement(tag: string): PageElement {
    return new PageElement(this, tag);
  }

  createElementNS(_namespace: string, tag: string): PageElement {
    return new PageElement(this, tag);
  }

  addEventListener(): void {}
  removeEventListener(): void {}

  /** Send the page a message from the extension, as JSON would carry it. */
  message(data: unknown): void {
    this.window.fire('message', { data: JSON.parse(JSON.stringify(data)) });
  }

  /**
   * Run a script in the page. `toExtension` gets the messages it posts.
   * Timers never fire, so nothing moves and nothing keeps the test alive.
   */
  run(script: string, toExtension: (message: unknown) => void): void {
    vm.runInNewContext(script, {
      document: this,
      navigator: { maxTouchPoints: 0 },
      window: Object.assign(this.window, { innerWidth: 800, innerHeight: 600 }),
      ResizeObserver: class { observe(): void {} },
      acquireVsCodeApi: () => ({
        postMessage: (message: unknown) => toExtension(JSON.parse(JSON.stringify(message))),
      }),
      setTimeout: () => 0,
      clearTimeout: () => undefined,
      setInterval: () => 0,
      clearInterval: () => undefined,
    });
  }
}
