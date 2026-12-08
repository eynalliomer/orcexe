import assert from 'node:assert/strict';
import test from 'node:test';
import { ItemStore } from '../src/items.ts';

test('creates and reads distinct items', () => {
  const store = new ItemStore();
  const first = store.create('Draft');
  const second = store.create('Review');
  assert.notEqual(first.id, second.id);
  assert.deepEqual(store.read(first.id), { id: first.id, title: 'Draft' });
  assert.deepEqual(store.read(second.id), { id: second.id, title: 'Review' });
});

test('updates an existing item', () => {
  const store = new ItemStore();
  const item = store.create('Draft');
  assert.deepEqual(store.update(item.id, 'Ready'), { id: item.id, title: 'Ready' });
  assert.deepEqual(store.read(item.id), { id: item.id, title: 'Ready' });
});

test('deletes an item and handles missing items', () => {
  const store = new ItemStore();
  const item = store.create('Draft');
  assert.equal(store.delete(item.id), true);
  assert.equal(store.read(item.id), undefined);
  assert.equal(store.update(item.id, 'Ready'), undefined);
  assert.equal(store.delete(item.id), false);
});

test('returned items cannot mutate stored data', () => {
  const store = new ItemStore();
  const item = store.create('Draft');
  item.title = 'Changed';
  const read = store.read(item.id)!;
  read.title = 'Changed again';
  const updated = store.update(item.id, 'Ready')!;
  updated.title = 'Changed once more';
  assert.equal(store.read(item.id)?.title, 'Ready');
  assert.equal(new ItemStore().read(item.id), undefined);
});

test('counts stored items', () => {
  const store = new ItemStore();
  store.create('Draft');
  assert.equal(store.count(), 1);
});
