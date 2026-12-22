// See shapes.js: here with types.
interface Item { id: number; name: string }

function okTyped(values: readonly number[]): number[] {
  const keys: number[] = [];
  const output: number[] = [];
  for (const value of values) {
    if (keys.includes(value)) continue;
    keys.push(value);
    output.push(value);
  }
  return output;
}

export function okGeneric<T>(values: T[]): T[] {
  const seen: Array<T> = [];
  for (const v of values) {
    if (seen.indexOf(v) < 0) seen.push(v);
  }
  return seen;
}

const okCast = (items: Item[]): string[] => {
  const names = [] as string[];
  items.forEach((item) => {
    if (names.indexOf(item.name) === -1) names.push(item.name);
  });
  return names;
};

function okBothKinds(values: string[]): string[] {
  const seen: string[] = [];
  for (const v of values) {
    if (!seen.includes(v) && seen.indexOf(v) === -1) seen.push(v);
  }
  return seen;
}

export function okAllowed(ids: readonly number[], allowed: readonly number[]) {
  return ids.filter(id => allowed.includes(id));
}

export function okEither(ids: string[], allowed: string | string[]): string[] {
  return ids.filter((id: string) => allowed.includes(id));
}

class Store {
  private items: Item[] = [];
  okMethod(values: Item[]): number {
    const seen: number[] = [];
    for (const { id } of values) {
      if (!seen.includes(id)) {
        seen.push(id);
        this.items.push({ id, name: String(id) });
      }
    }
    return this.items.length;
  }
  noField(values: Item[]): number {
    for (const v of values) if (!this.items.includes(v)) this.items.push(v);
    return this.items.length;
  }
}

function noText(ids: string[], text: string): string[] {
  return ids.filter((id) => text.includes(id));
}

function noUnknown(values: number[], drop: (list: number[]) => void): number[] {
  const seen: number[] = [];
  for (const v of values) {
    if (!seen.includes(v)) seen.push(v);
    drop(seen);
  }
  return seen;
}

const items: Item[] = [{ id: 2, name: "b" }, { id: 1, name: "a" }, { id: 2, name: "b" }];
console.log(okTyped([3, NaN, 1, 3, NaN, -0, 0]), okGeneric([1, "1", NaN, NaN, 1]), okCast(items), okBothKinds(["a", "b", "a"]));
console.log(okAllowed([1, 2, 3, NaN], [3, NaN]), okEither(["a", "b"], ["b"]), okEither(["a", "bc"], "abc"));
const store = new Store();
console.log(store.okMethod(items), store.noField(items), noText(["a", "x"], "abc"), noUnknown([1, 2, 1], (l) => { if (l.length > 1) l.pop(); }));
