import { test } from 'node:test';
import assert from 'node:assert/strict';
import { resultContent } from './content.js';

test('screenshot becomes an image block plus metadata', () => {
  const c = resultContent({ image: 'UklGRiQAAABXRUJQ', width: 1456, height: 819 });
  assert.equal(c.length, 2);
  assert.deepEqual(c[0], { type: 'image', data: 'UklGRiQAAABXRUJQ', mimeType: 'image/webp' });
  assert.equal(c[1].type, 'text');
  assert.deepEqual(JSON.parse((c[1] as { text: string }).text), { width: 1456, height: 819 });
});

test('image-only result has no text block', () => {
  const c = resultContent({ image: 'iVBORw0KGgoAAAANSUhEUg' });
  assert.equal(c.length, 1);
  assert.deepEqual(c[0], { type: 'image', data: 'iVBORw0KGgoAAAANSUhEUg', mimeType: 'image/png' });
});

test('non-image results stay text', () => {
  for (const r of [{ text: 'hi' }, { image: '' }, undefined, 'ok']) {
    const c = resultContent(r);
    assert.equal(c.length, 1);
    assert.equal(c[0].type, 'text');
  }
});
