const MOST = 10;

export function clamp(count: number): number {
  return Math.min(count, MOST);
}

export function label(count: number): string {
  return `Clicked ${count} times`;
}
