'use strict';

// Test-runner resolve hook for the shared lanes rules. Those files (`pentacle-chat-core/` in both apps, byte-identical)
// import their siblings without a suffix, which the phone's bundler and `tsc` need and plain node does not accept for
// `.ts`. This hook adds `.ts` to exactly those imports and nothing else: the importer must be one of the shared source
// files, the specifier relative and suffixless, and the sibling must exist. Anything else from those files fails here,
// naming importer and specifier, and every other import takes the normal path. The served web bundle needs no hook,
// since esbuild resolves the suffix itself.

const fs = require('node:fs');
const path = require('node:path');
const { fileURLToPath, pathToFileURL } = require('node:url');
const { registerHooks } = require('node:module');

const CORE = path.resolve(__dirname, '..', '..', 'pentacle-chat-core', 'src');
const SHARED_SOURCES = new Set(['services/laneProjects.ts', 'services/lanesMap.ts', 'services/readableLanes.ts', 'types/laneViewTypes.ts']
  .map(file => path.join(CORE, file)));

function sharedImporter(parentURL) {
  if (!parentURL || !parentURL.startsWith('file:')) return null;
  const file = fileURLToPath(parentURL);
  return SHARED_SOURCES.has(file) ? file : null;
}

function resolveShared(specifier, context, nextResolve) {
  const importer = sharedImporter(context.parentURL);
  if (!importer || !/^\.\.?\//.test(specifier) || path.extname(specifier)) return nextResolve(specifier, context);
  const sibling = path.resolve(path.dirname(importer), `${specifier}.ts`);
  if (!SHARED_SOURCES.has(sibling) || !fs.existsSync(sibling)) {
    throw new Error(`shared lanes resolve hook: cannot resolve '${specifier}' imported from ${importer}; only a sibling shared .ts file resolves here`);
  }
  return nextResolve(pathToFileURL(sibling).href, context);
}

registerHooks({ resolve: resolveShared });

module.exports = { resolveShared, SHARED_SOURCES };
