export interface Item {
  id: number;
  title: string;
}

export class ItemStore {
  private items = new Map<number, Item>();
  private nextId = 1;

  create(title: string): Item {
    const item = { id: this.nextId++, title };
    this.items.set(item.id, item);
    return { ...item };
  }

  read(id: number): Item | undefined {
    const item = this.items.get(id);
    return item ? { ...item } : undefined;
  }

  update(id: number, title: string): Item | undefined {
    const item = this.items.get(id);
    if (!item) return undefined;
    item.title = title;
    return { ...item };
  }

  delete(id: number): boolean {
    return this.items.delete(id);
  }

  count(): number {
    return this.items.size;
  }
}
