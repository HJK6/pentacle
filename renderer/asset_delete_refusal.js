'use strict';

// Closing a report's tab deletes it, unless a question card is open on it: the daemon refuses with
// report_card_open and the question's title, the tab stays and this line says why.
function assetDeleteRefusal(reply) {
  if (!reply || reply.ok !== false || reply.error !== 'report_card_open') return null;
  const title = String(reply.title || '').trim();
  return title
    ? `This report has an open question, “${title}”. Answer it first, then close the report.`
    : 'This report has an open question. Answer it first, then close the report.';
}

module.exports = { assetDeleteRefusal };
