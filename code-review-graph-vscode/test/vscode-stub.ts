/**
 * A small stand-in for the `vscode` module, which exists only inside the
 * editor. esbuild.test.mjs puts it in place of `vscode` in every test bundle.
 *
 * It holds just what the tested code uses. Each call that would show or open
 * something is written down in `recorded`, so a test can read it back.
 */

import * as path from 'path';

// ---------------------------------------------------------------------------
// Values
// ---------------------------------------------------------------------------

export interface Disposable {
  dispose(): void;
}

export enum TreeItemCollapsibleState { None = 0, Collapsed = 1, Expanded = 2 }
export enum ProgressLocation { SourceControl = 1, Window = 10, Notification = 15 }
export enum ViewColumn { Active = -1, Beside = -2, One = 1, Two = 2 }
export enum ColorThemeKind { Light = 1, Dark = 2, HighContrast = 3, HighContrastLight = 4 }

export class Uri {
  private constructor(readonly scheme: string, readonly fsPath: string) {}

  static file(fsPath: string): Uri {
    return new Uri('file', fsPath);
  }

  static joinPath(base: Uri, ...parts: string[]): Uri {
    return new Uri(base.scheme, path.join(base.fsPath, ...parts));
  }

  toString(): string {
    return `${this.scheme}://${this.fsPath}`;
  }
}

export class Position {
  constructor(readonly line: number, readonly character: number) {}
}

export class Range {
  readonly start: Position;
  readonly end: Position;

  constructor(startLine: number, startCharacter: number, endLine: number, endCharacter: number) {
    this.start = new Position(startLine, startCharacter);
    this.end = new Position(endLine, endCharacter);
  }
}

export class RelativePattern {
  constructor(readonly baseUri: Uri, readonly pattern: string) {}
}

export class ThemeIcon {
  constructor(readonly id: string) {}
}

export class TreeItem {
  description?: string;
  iconPath?: ThemeIcon;
  contextValue?: string;
  tooltip?: string;
  command?: { title: string; command: string; arguments?: unknown[] };

  constructor(readonly label: string, readonly collapsibleState: TreeItemCollapsibleState) {}
}

type Listener<T> = (event: T) => unknown;

export class EventEmitter<T> {
  private readonly listeners = new Set<Listener<T>>();

  readonly event = (
    listener: Listener<T>,
    thisArg?: unknown,
    disposables?: Disposable[],
  ): Disposable => {
    const bound: Listener<T> = (event) => listener.call(thisArg, event);
    this.listeners.add(bound);
    const disposable = { dispose: () => { this.listeners.delete(bound); } };
    disposables?.push(disposable);
    return disposable;
  };

  get listenerCount(): number {
    return this.listeners.size;
  }

  fire(event: T): void {
    for (const listener of [...this.listeners]) { listener(event); }
  }
}

// ---------------------------------------------------------------------------
// What the code under test did
// ---------------------------------------------------------------------------

/** A file watcher the code under test made. Fire its events to act as the disk. */
export class FakeFileSystemWatcher {
  readonly changed = new EventEmitter<Uri>();
  readonly created = new EventEmitter<Uri>();
  readonly deleted = new EventEmitter<Uri>();
  readonly onDidChange = this.changed.event;
  readonly onDidCreate = this.created.event;
  readonly onDidDelete = this.deleted.event;
  disposed = false;

  constructor(readonly pattern: RelativePattern) {}

  dispose(): void {
    this.disposed = true;
  }
}

/** A web view panel the code under test opened. */
export class FakeWebviewPanel {
  private readonly closed = new EventEmitter<void>();
  private readonly fromPage = new EventEmitter<unknown>();
  private isClosed = false;
  /** Messages sent to the page, in order. */
  readonly posted: Array<Record<string, unknown>> = [];
  readonly onDidDispose = this.closed.event;

  readonly webview = {
    html: '',
    cspSource: 'https://webview.example',
    asWebviewUri: (uri: Uri): string => `https://webview.example${uri.fsPath}`,
    onDidReceiveMessage: this.fromPage.event,
    postMessage: async (message: Record<string, unknown>): Promise<boolean> => {
      this.posted.push(message);
      return true;
    },
  };

  constructor(
    readonly viewType: string,
    readonly title: string,
    readonly column: ViewColumn,
    readonly options: { enableScripts?: boolean; localResourceRoots?: Uri[] },
  ) {}

  /** Act as the page: send a message to the extension. */
  receive(message: unknown): void {
    this.fromPage.fire(message);
  }

  reveal(): void {}

  dispose(): void {
    if (this.isClosed) { return; }
    this.isClosed = true;
    this.closed.fire();
  }
}

interface Message { level: 'info' | 'warning' | 'error'; text: string }
interface Opened { path: string; line: number | undefined }

export const recorded = {
  messages: [] as Message[],
  /** Commands run with executeCommand, with their arguments. */
  executed: [] as unknown[][],
  /** Titles of the progress notices shown. */
  progress: [] as string[],
  /** Files shown in an editor, with the 0-based line selected. */
  opened: [] as Opened[],
  clipboard: [] as string[],
  fileWatchers: [] as FakeFileSystemWatcher[],
  webviewPanels: [] as FakeWebviewPanel[],
};

const settings = new Map<string, unknown>();
const commandHandlers = new Map<string, (...args: unknown[]) => unknown>();

/** Set a value the extension reads from its settings. */
export function setSetting(key: string, value: unknown): void {
  settings.set(key, value);
}

/** Open a file in the fake editor with the cursor on a 1-based line. */
export function openEditor(fsPath: string, line: number): void {
  window.activeTextEditor = {
    document: { uri: Uri.file(fsPath) },
    selection: { active: new Position(line - 1, 0) },
  };
}

/** Open a folder as the workspace, or none. */
export function openWorkspace(root: string | undefined): void {
  workspace.workspaceFolders = root === undefined ? undefined : [{ uri: Uri.file(root) }];
}

/** Forget everything recorded, set, opened and registered. */
export function reset(): void {
  for (const list of Object.values(recorded)) { list.length = 0; }
  settings.clear();
  commandHandlers.clear();
  window.activeTextEditor = undefined;
  workspace.workspaceFolders = undefined;
}

// ---------------------------------------------------------------------------
// Namespaces
// ---------------------------------------------------------------------------

interface TextEditor {
  document: { uri: Uri };
  selection: { active: Position };
}

function showMessage(level: Message['level']) {
  return async (text: string): Promise<undefined> => {
    recorded.messages.push({ level, text });
    return undefined;
  };
}

export const window = {
  activeTextEditor: undefined as TextEditor | undefined,
  activeColorTheme: { kind: ColorThemeKind.Dark },
  onDidChangeActiveColorTheme: new EventEmitter<{ kind: ColorThemeKind }>().event,
  showInformationMessage: showMessage('info'),
  showWarningMessage: showMessage('warning'),
  showErrorMessage: showMessage('error'),

  async withProgress<T>(options: { title: string }, task: () => Promise<T>): Promise<T> {
    recorded.progress.push(options.title);
    return task();
  },

  async showTextDocument(
    document: { uri: Uri },
    options?: { selection?: Range },
  ): Promise<void> {
    recorded.opened.push({
      path: document.uri.fsPath,
      line: options?.selection?.start.line,
    });
  },

  createWebviewPanel(
    viewType: string,
    title: string,
    column: ViewColumn,
    options: { enableScripts?: boolean; localResourceRoots?: Uri[] },
  ): FakeWebviewPanel {
    const panel = new FakeWebviewPanel(viewType, title, column, options);
    recorded.webviewPanels.push(panel);
    return panel;
  },
};

export const workspace = {
  workspaceFolders: undefined as Array<{ uri: Uri }> | undefined,

  getConfiguration(section: string) {
    return {
      get<T>(key: string, fallback: T): T {
        const name = `${section}.${key}`;
        return settings.has(name) ? (settings.get(name) as T) : fallback;
      },
    };
  },

  async openTextDocument(target: Uri | string): Promise<{ uri: Uri }> {
    return { uri: typeof target === 'string' ? Uri.file(target) : target };
  },

  createFileSystemWatcher(pattern: RelativePattern): FakeFileSystemWatcher {
    const watcher = new FakeFileSystemWatcher(pattern);
    recorded.fileWatchers.push(watcher);
    return watcher;
  },
};

export const env = {
  clipboard: {
    async writeText(text: string): Promise<void> {
      recorded.clipboard.push(text);
    },
  },
};

export const commands = {
  registerCommand(name: string, handler: (...args: unknown[]) => unknown): Disposable {
    commandHandlers.set(name, handler);
    return { dispose: () => { commandHandlers.delete(name); } };
  },

  /** Runs the handler when the code under test registered one. */
  async executeCommand(name: string, ...args: unknown[]): Promise<unknown> {
    recorded.executed.push([name, ...args]);
    return commandHandlers.get(name)?.(...args);
  },
};
