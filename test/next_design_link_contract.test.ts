import assert from 'node:assert/strict';
import test from 'node:test';
import { buildDashboardEmbedPath, buildDesignPath, parseDashboardEmbedPath, parseDashboardLinkEvent } from 'pentacle-chat-core';
import fixture from '../pentacle-chat-core/tests/fixtures/dashboard_links_v2.json';

const { parseDesignRoute } = require('../lib/design_routes.cjs');

test('web Design routes round-trip the released shared contract in both presentations', () => {
  for (const item of fixture.event_cases) {
    const link = parseDashboardLinkEvent(item.event);
    assert.deepEqual(link, item.link, item.name);
    if (!link) continue;
    if (link.dashboard !== 'design') {
      assert.deepEqual(item.paths, { workspace: null, embed: null }, item.name);
      const embed = buildDashboardEmbedPath(link.dashboard, 'target' in link ? link.target : undefined);
      assert.equal(embed, (item as { embed_path?: string }).embed_path, item.name);
      assert.deepEqual(parseDashboardEmbedPath(embed), { dashboard: link.dashboard, ...('target' in link && link.target && { target: link.target }) }, item.name);
      continue;
    }
    for (const mode of ['workspace', 'embed'] as const) {
      const target = link.target && link.revision_id ? { ...link.target, revision_id: link.revision_id } : link.target;
      const address = buildDesignPath(target, mode);
      assert.equal(address, item.paths[mode], item.name);
      assert.deepEqual(parseDesignRoute(address), { mode, target: target ?? null }, item.name);
    }
  }
  for (const item of fixture.rejected_paths) {
    for (const mode of ['workspace', 'embed'] as const) {
      assert.equal(parseDesignRoute(item[mode]), null, item.name);
    }
  }
});

test('the builder writes the set the parser reads, and a chat link target cannot carry one', () => {
  const twelve = Array.from({ length: 12 }, (_, i) => 's' + i);
  for (const target of [
    { project_id: 'p', design_id: 'b', view_ids: ['x', 'y'] },
    { project_id: 'p', design_id: 'b', view_id: 'y', view_ids: ['y', 'x'] },
    { project_id: 'p', design_id: 'b', view_ids: twelve },
  ]) {
    for (const mode of ['workspace', 'embed'] as const) {
      const address = buildDesignPath(target, mode);
      assert.match(address ?? '', /\?set=[a-z0-9,-]+$/);
      assert.deepEqual(parseDesignRoute(address), { mode, target });
    }
  }
  assert.equal(buildDesignPath({ project_id: 'p', design_id: 'b', view_ids: ['x', 'y'] }, 'workspace'), '/next/design/p/b?set=x,y');
  for (const view_ids of [[], ['x', 'x'], ['Bad'], [...twelve, 's12'], 'x,y']) {
    assert.equal(buildDesignPath({ project_id: 'p', design_id: 'b', view_ids } as never, 'workspace'), null, JSON.stringify(view_ids));
  }
  const event = { raw: { dashboard_link: { dashboard: 'design', target: { project_id: 'p', design_id: 'b', view_ids: ['x'] } } } };
  assert.equal(parseDashboardLinkEvent(event), null);
});

test('revision addresses round-trip before the optional set without changing the wire target', () => {
  const revision_id = 'a'.repeat(64);
  const target = { project_id: 'p', design_id: 'b', view_id: 'screen', revision_id, view_ids: ['screen', 'other'] };
  for (const mode of ['workspace', 'embed'] as const) {
    const prefix = mode === 'workspace' ? '/next/design' : '/next/embed/design';
    const address = `${prefix}/p/b/screen?rev=${revision_id}&set=screen,other`;
    assert.equal(buildDesignPath(target, mode), address);
    assert.deepEqual(parseDesignRoute(address), { mode, target });
    assert.deepEqual(parseDesignRoute(`${prefix}/p/b?rev=${revision_id}`), { mode, target: { project_id: 'p', design_id: 'b', revision_id } });
    for (const query of [`rev=bad`, `rev=${revision_id.toUpperCase()}`, `rev=${revision_id}&rev=${revision_id}`, `set=screen&rev=${revision_id}`, `rev=${revision_id}&extra=x`]) {
      assert.equal(parseDesignRoute(`${prefix}/p/b?${query}`), null);
    }
    assert.equal(buildDesignPath({ ...target, revision_id: 'bad' }, mode), null);
  }
  assert.equal(parseDashboardLinkEvent({ raw: { dashboard_link: { dashboard: 'design', target: { project_id: 'p', design_id: 'b', revision_id } } } }), null);
});

test('catalog board embed addresses round-trip, and the parser reads only what the builder writes', () => {
  for (const item of fixture.embed_paths) {
    assert.equal(buildDashboardEmbedPath(item.dashboard, item.target), item.path, item.name);
    assert.deepEqual(parseDashboardEmbedPath(item.path), item.parsed, item.name);
  }
  for (const item of fixture.rejected_embed_builds) {
    assert.equal(buildDashboardEmbedPath(item.dashboard, (item as { target?: { path: string[] } }).target), null, item.name);
  }
  for (const item of fixture.rejected_embed_paths) {
    assert.equal(parseDashboardEmbedPath(item.path), null, item.name);
    assert.equal(parseDesignRoute(item.path), null, item.name);
  }
});

test('a generic link keeps Design rules untouched: Design paths never read a catalog link', () => {
  const link = parseDashboardLinkEvent({ raw: { dashboard_link: { dashboard: 'sample-adapter', target: { path: ['a'] } } } });
  assert.deepEqual(link, { dashboard: 'sample-adapter', target: { path: ['a'] } });
  assert.equal(parseDashboardLinkEvent({ raw: { dashboard_link: { dashboard: 'design', target: { path: ['a'] } } } }), null);
  assert.equal(buildDashboardEmbedPath('a'.repeat(64)), '/next/embed/dashboard/' + 'a'.repeat(64));
  assert.equal(buildDashboardEmbedPath('a'.repeat(65)), null);
  assert.equal(buildDashboardEmbedPath('sample-adapter', { path: ['a'.repeat(80)] }), '/next/embed/dashboard/sample-adapter/' + 'a'.repeat(80));
  assert.equal(buildDashboardEmbedPath('sample-adapter', { path: ['a'.repeat(81)] }), null);
  assert.equal(buildDashboardEmbedPath('sample-adapter', { path: ['a'], extra: 1 } as never), null);
});
