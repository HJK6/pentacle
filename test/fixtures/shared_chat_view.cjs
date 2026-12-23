'use strict';
const path = require('node:path');
let bundled;
function installSharedChatView(env) {
  if (env.PentacleChatView) return env.PentacleChatView;
  if (env.chatView) return env.PentacleChatView = env.chatView;
  bundled ??= require('esbuild').buildSync({
    entryPoints: [path.resolve(__dirname, '../../renderer/src/shared_transcript_view.ts')],
    bundle: true, format: 'iife', globalName: 'chatView', write: false,
  }).outputFiles[0].text;
  return env.PentacleChatView = new Function('window', 'document', `${bundled}\nreturn chatView;`)(env, env.document);
}
module.exports = { installSharedChatView };
