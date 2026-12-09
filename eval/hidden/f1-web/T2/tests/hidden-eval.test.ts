// Hidden acceptance for f1-web T2 (copied in after the run; fails on the base fixture).
import assert from 'node:assert/strict';
import test from 'node:test';
import { ItemStore } from '../src/items.ts';

test('hidden: list returns items in insertion order without deleted ones', () => {
  const store = new ItemStore();
  assert.deepEqual(store.list(), []);
  const a = store.create('A');
  const b = store.create('B');
  const c = store.create('C');
  store.delete(b.id);
  assert.deepEqual(store.list(), [{ id: a.id, title: 'A' }, { id: c.id, title: 'C' }]);
});

test('hidden: mutating the returned array or items does not change the store', () => {
  const store = new ItemStore();
  const a = store.create('A');
  const listed = store.list();
  listed.push({ id: 99, title: 'X' });
  listed[0].title = 'changed';
  assert.deepEqual(store.list(), [{ id: a.id, title: 'A' }]);
});
