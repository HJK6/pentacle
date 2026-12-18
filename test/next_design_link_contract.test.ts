import assert from 'node:assert/strict';
import test from 'node:test';
import { buildDesignPath, parseDashboardLinkEvent } from 'pentacle-chat-core';
import fixture from '../pentacle-chat-core/tests/fixtures/dashboard_links_v1.json';

const { parseDesignRoute } = require('../lib/design_routes.cjs');

test('web Design routes round-trip the released shared contract in both presentations', () => {
  for (const item of fixture.event_cases) {
    const link = parseDashboardLinkEvent(item.event);
    assert.deepEqual(link, item.link, item.name);
    if (!link) continue;
    for (const mode of ['workspace', 'embed'] as const) {
      const address = buildDesignPath(link.target, mode);
      assert.equal(address, item.paths[mode], item.name);
      assert.deepEqual(parseDesignRoute(address), { mode, target: link.target ?? null }, item.name);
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
