'use strict';

// esbuild entry for the browser bundle. window.cc must exist before app.js runs
// (app.js reads it at module scope), and app.js is the only script that needs
// bundling — the rest of renderer/index.html's scripts are UMD/classic files
// that publish window globals and stay <script src> tags (see
// test/e2e/lib/fixture_web.js EXTERNAL_SCRIPTS).
//
// test/web_bundle.test.js pins this against index.html, so a script added to
// the source page cannot silently go missing from the served page.

require('./web_cc').installWebCc({ browserPopouts: require('./browser_popouts') });
require('./app.js');
