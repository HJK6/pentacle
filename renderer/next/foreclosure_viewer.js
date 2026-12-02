'use strict';

const { boards } = require('../../vendor/dashboard-library');
const POLL_MS = 10_000;
const number = new Intl.NumberFormat();
const stageNames = {
  queued: 'Queued', scraping: 'Scraping', awaiting_propertyradar: 'Awaiting PropertyRadar',
  qualifying: 'Qualifying', verified: 'CSV verified', zero_eligible: 'Zero eligible leads', blocked: 'Blocked',
};
const stages = [
  { id: 'scrape', label: 'Scrape', panel: 'sources' },
  { id: 'match', label: 'PropertyRadar', panel: 'sources' },
  { id: 'qualify', label: 'Qualify', panel: 'counts' },
  { id: 'csv', label: 'CSV', panel: 'delivery' },
  { id: 'delivery', label: 'Delivery', panel: 'delivery' },
];
const counts = [
  ['Raw notices', 'raw'], ['Intake', 'intake'], ['Matched', 'matched'], ['Held', 'held'],
  ['Rejected', 'rejected'], ['Qualified', 'qualified'], ['Duplicates', 'duplicate'], ['Prior deliveries', 'prior_delivery'],
];
const sourceCounts = [
  ['Raw', 'raw_count'], ['Intake', 'intake_count'], ['Matched', 'matched_count'],
  ['Held', 'held_count'], ['Qualified', 'qualified_count'], ['Errors', 'error_count'],
];
const unknown = '—';
const count = value => Number.isSafeInteger(value) ? number.format(value) : unknown;
const label = value => typeof value === 'string' ? value.replaceAll('_', ' ').replace(/^./, c => c.toUpperCase()) : unknown;
const setting = value => typeof value === 'boolean' ? (value ? 'On' : 'Off') : unknown;
const percent = value => Number.isFinite(value) ? number.format(value) + '%' : unknown;
const countWith = (value, name, fallback) => Number.isSafeInteger(value) ? count(value) + ' ' + name : fallback;

function freshness(value, now) {
  const instant = Date.parse(value);
  if (!Number.isFinite(instant)) return unknown;
  const minutes = Math.floor(Math.max(0, now - instant) / 60_000);
  const age = minutes === 0 ? 'less than 1 min ago' : minutes < 60 ? minutes + ' min ago'
    : minutes < 1440 ? Math.floor(minutes / 60) + ' hr ago' : Math.floor(minutes / 1440) + ' days ago';
  return new Date(instant).toISOString().slice(0, 19).replace('T', ' ') + ' UTC · ' + age;
}

function stageRows(state) {
  const run = state.stage;
  const totals = state.counts ?? {};
  const csv = state.csv ?? {};
  const delivery = state.delivery ?? {};
  const passedScrape = ['awaiting_propertyradar', 'qualifying', 'verified', 'zero_eligible'].includes(run);
  const passedMatch = ['qualifying', 'verified', 'zero_eligible'].includes(run) && totals.intake > 0;
  const qualified = run === 'verified' || run === 'zero_eligible';
  const csvVerified = csv.state === 'verified';
  const deliveryState = {
    submitting: 'running', sent: 'complete', failed: 'failed',
    held: 'waiting_email', unchanged: 'complete',
  }[delivery.state] ?? (csvVerified && delivery.state === 'pending' ? 'awaiting' : 'waiting');
  const current = {
    queued: 'scrape', scraping: 'scrape', awaiting_propertyradar: 'match',
    qualifying: 'qualify', zero_eligible: 'qualify',
    verified: ['submitting', 'pending', 'held', 'failed', 'sent', 'unchanged'].includes(delivery.state) ? 'delivery' : 'csv',
  }[run];
  return [
    { id: 'scrape', state: passedScrape ? 'complete' : run === 'scraping' ? 'running' : 'waiting',
      detail: countWith(totals.raw, 'notices', run === 'queued' ? 'Queued' : 'Awaiting notices') },
    { id: 'match', state: passedMatch ? 'complete' : run === 'awaiting_propertyradar' ? 'awaiting' : 'waiting',
      detail: countWith(totals.matched, 'matched', 'Awaiting match') },
    { id: 'qualify', state: qualified ? 'complete' : run === 'qualifying' ? 'running' : 'waiting',
      detail: countWith(totals.qualified, 'qualified', 'Awaiting match') },
    { id: 'csv', state: csvVerified ? 'complete' : csv.state === 'failed' ? 'failed' : 'waiting',
      detail: csvVerified ? countWith(csv.row_count, 'rows verified', 'Verified')
        : run === 'zero_eligible' ? 'No eligible leads' : label(csv.state) },
    { id: 'delivery', state: deliveryState,
      detail: delivery.state === 'sent' ? countWith(delivery.row_count, 'rows sent', 'Sent') : label(delivery.state) },
  ].map(row => ({ ...row, current: row.id === current }));
}

function createForeclosureViewer(container, read, { now = Date.now } = {}) {
  const doc = container.ownerDocument;
  function add(parent, tag, value, className) {
    const element = doc.createElement(tag);
    if (value != null) element.textContent = value;
    if (className) element.className = className;
    parent.append(element);
    return element;
  }

  const status = add(container, 'p', '', 'pipeline-loading foreclosure-message');
  status.setAttribute('role', 'status');
  const content = add(container, 'div', null, 'foreclosure-content');
  content.hidden = true;
  const header = add(content, 'div', null, 'pipeline-header foreclosure-overview');
  const identity = add(header, 'div');
  const batch = add(identity, 'h2', null, 'pipeline-title');
  const batchAge = add(identity, 'p', null, 'pipeline-updated');
  const stage = add(header, 'span', null, 'pipeline-status');
  const flow = add(content, 'div', null, 'foreclosure-flow');
  const coverage = add(content, 'div', null, 'foreclosure-coverage');
  const coverageHeader = add(coverage, 'div');
  add(coverageHeader, 'strong', 'PropertyRadar coverage');
  const coverageText = add(coverageHeader, 'span');
  const progress = add(coverage, 'progress');
  progress.setAttribute('aria-label', 'PropertyRadar coverage');
  const summary = add(content, 'dl', null, 'foreclosure-totals');
  const totals = {};
  for (const [name, key] of [counts[1], counts[2], counts[3], counts[5]]) {
    const cell = add(summary, 'div');
    add(cell, 'dt', name);
    totals[key] = add(cell, 'dd');
  }

  const detailGroup = add(content, 'div', null, 'foreclosure-details');
  const panels = {};
  function panel(id, name) {
    const disclosure = add(detailGroup, 'details', null, 'pipeline-states-section');
    disclosure.id = 'foreclosure-' + id;
    const heading = add(disclosure, 'summary', name, 'pipeline-section-header');
    const body = add(disclosure, 'div', null, 'foreclosure-panel-body');
    panels[id] = { disclosure, heading };
    return body;
  }
  const sources = panel('sources', 'Source coverage');
  const countDetails = panel('counts', 'Batch counts');
  const policyDetails = panel('policy', 'Effective policy');
  const receiptDetails = panel('delivery', 'CSV & delivery');
  const freshnessDetails = panel('freshness', 'Data freshness');
  const rail = boards.foreclosure.mountStageFlow(flow, stages, id => {
    const panel = panels[stages.find(item => item.id === id).panel];
    panel.disclosure.open = true;
    panel.heading.focus();
    panel.disclosure.scrollIntoView({ block: 'nearest' });
  });
  for (const item of stages) {
    flow.querySelector('[data-stage-id="' + item.id + '"]').setAttribute('aria-controls', panels[item.panel].disclosure.id);
  }

  let timer;
  let generation = 0;
  let lastGood;

  function details(parent, rows) {
    const list = add(parent, 'dl');
    for (const [name, value] of rows) {
      const cell = add(list, 'div');
      add(cell, 'dt', name);
      add(cell, 'dd', value);
    }
  }

  function render(reply) {
    const state = reply?.state;
    content.hidden = !state;
    if (!state) return;

    const currentTime = now();
    batch.textContent = 'Batch ' + state.batch_id;
    batchAge.textContent = 'As of ' + (state.as_of ?? unknown) + ' · Updated ' + freshness(state.updated_at, currentTime);
    stage.textContent = stageNames[state.stage] ?? label(state.stage);
    stage.dataset.status = state.delivery?.state === 'sent' ? 'success' : state.stage;
    rail.update(stageRows(state));

    const values = state.counts ?? {};
    for (const [key, cell] of Object.entries(totals)) cell.textContent = count(values[key]);
    const canMeasure = Number.isSafeInteger(values.matched) && Number.isSafeInteger(values.intake) && values.intake > 0;
    progress.hidden = !canMeasure;
    coverageText.textContent = canMeasure ? count(values.matched) + ' of ' + count(values.intake) + ' intake matched'
      : 'Match totals pending';
    if (canMeasure) {
      progress.max = values.intake;
      progress.value = values.matched;
    }

    const policy = state.policy ?? {};
    const compare = { strictly_above: '>', gt: '>', gte: '≥', '>': '>', '>=': '≥' }[policy.equity_comparison];
    const min = percent(policy.minimum_equity_percent);
    policyDetails.replaceChildren();
    details(policyDetails, [
      ['Notice type', label(policy.notice_type)], ['Minimum days before sale', count(policy.minimum_days_ahead)],
      ['Equity', compare && min !== unknown ? compare + ' ' + min : unknown],
      ['Equity ceiling', policy.equity_ceiling_percent === null ? 'Unrestricted' : percent(policy.equity_ceiling_percent)],
      ['Year built', policy.year_built_gate === null ? 'Unrestricted' : unknown],
      ['Individual owner required', setting(policy.require_individual_owner)],
      ['Positive value required', setting(policy.require_positive_value)],
      ['Positive lien required', setting(policy.require_positive_lien)],
      ['Trust name recovery', setting(policy.trust_name_recovery)], ['Rural exclusion', setting(policy.rural_exclusion)],
      ['Texas appraisal exclusions', Array.isArray(policy.texas_appraisal_exclusions)
        ? policy.texas_appraisal_exclusions.join(', ') || 'None' : unknown],
    ]);

    countDetails.replaceChildren();
    details(countDetails, counts.map(([name, key]) => [name, count(values[key])]));
    sources.replaceChildren();
    if (state.sources?.length) {
      const table = add(add(sources, 'div', null, 'foreclosure-source-scroll'), 'table');
      const heading = add(add(table, 'thead'), 'tr');
      for (const title of ['Source', 'Status', ...sourceCounts.map(([name]) => name), 'Error details', 'Source updated']) {
        add(heading, 'th', title).scope = 'col';
      }
      const body = add(table, 'tbody');
      for (const source of state.sources) {
        const row = add(body, 'tr');
        add(row, 'th', source.source_id).scope = 'row';
        add(row, 'td', label(source.status));
        for (const [, key] of sourceCounts) add(row, 'td', count(source[key]));
        add(row, 'td', source.errors?.map(label).join(', ') || unknown);
        add(row, 'td', freshness(source.updated_at, currentTime));
      }
    } else {
      add(sources, 'p', 'No source counts reported.');
    }

    receiptDetails.replaceChildren();
    const csv = add(receiptDetails, 'section');
    add(csv, 'h3', 'CSV');
    details(csv, [
      ['State', label(state.csv?.state)], ['Rows', count(state.csv?.row_count)],
      ['SHA-256', state.csv?.sha256 ?? unknown], ['Verified', freshness(state.csv?.verified_at, currentTime)],
    ]);
    const delivery = add(receiptDetails, 'section');
    add(delivery, 'h3', 'Delivery receipt');
    details(delivery, [
      ['State', label(state.delivery?.state)], ['Rows', count(state.delivery?.row_count)],
      ['SHA-256', state.delivery?.sha256 ?? unknown], ['Sent', freshness(state.delivery?.sent_at, currentTime)],
    ]);
    freshnessDetails.replaceChildren();
    details(freshnessDetails, [
      ['As of', state.as_of ?? unknown], ['Run updated', freshness(state.updated_at, currentTime)],
      ['Dashboard published', freshness(reply.publishedAt, currentTime)],
    ]);
  }

  async function poll(current) {
    let reply;
    try { reply = await read(); } catch {}
    if (current !== generation) return;
    if (reply?.ok) {
      try {
        render(reply);
        lastGood = reply;
      } catch {
        // Rendering may already have changed the DOM when it encounters a malformed field.
        reply = null;
      }
    }
    if (!reply?.ok) render(lastGood);
    const message = reply?.ok
      ? (reply.stale ? 'Dashboard data is stale.' : reply.state ? '' : 'No foreclosure CSV batch has been published.')
      : (lastGood?.state ? 'Refresh failed. Showing the last available data.' : 'Foreclosure batch data is unavailable. Retrying…');
    if (status.textContent !== message) status.textContent = message;
    timer = setTimeout(() => void poll(current), POLL_MS);
  }

  return {
    show() {
      status.textContent = 'Loading foreclosure batch…';
      void poll(++generation);
    },
    hide() {
      generation++;
      clearTimeout(timer);
    },
  };
}

module.exports = { createForeclosureViewer, stageRows };
