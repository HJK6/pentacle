'use strict';

// The report viewer's styles for the new web client: the marked part of renderer/styles.css, with
// its font URLs pointed at the shared /assets folder from /next/report.css.
const START = '/* report-viewer:start';
const END = '/* report-viewer:end */';

function reportStyles(css) {
  const from = css.indexOf(START);
  const to = css.indexOf(END);
  if (from < 0 || to < from) throw new Error('renderer/styles.css has no report-viewer markers');
  return css.slice(css.indexOf('*/', from) + 2, to).replace(/url\('assets\//g, "url('../assets/").trim() + '\n';
}

module.exports = { reportStyles };
