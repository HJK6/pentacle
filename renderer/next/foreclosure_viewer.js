'use strict';

const POLL_MS = 10_000;
const number = new Intl.NumberFormat();
const stageNames = {
  queued: 'Queued', scraping: 'Scraping', awaiting_propertyradar: 'Awaiting PropertyRadar',
  qualifying: 'Qualifying', verified: 'CSV verified', zero_eligible: 'Zero eligible leads', blocked: 'Blocked',
};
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

function freshness(value, now) {
  const instant = Date.parse(value);
  if (!Number.isFinite(instant)) return unknown;
  const minutes = Math.floor(Math.max(0, now - instant) / 60_000);
  const age = minutes === 0 ? 'less than 1 min ago' : minutes < 60 ? minutes + ' min ago'
    : minutes < 1440 ? Math.floor(minutes / 60) + ' hr ago' : Math.floor(minutes / 1440) + ' days ago';
  return new Date(instant).toISOString().slice(0, 19).replace('T', ' ') + ' UTC · ' + age;
}

function createForeclosureViewer(container, read, { now = Date.now } = {}) {
  const doc = container.ownerDocument;
  function add(parent, tag, value) {
    const element = doc.createElement(tag);
    if (value != null) element.textContent = value;
    parent.append(element);
    return element;
  }
  const status = add(container, 'p', '');
  status.setAttribute('role', 'status');
  const content = add(container, 'div');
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

  function section(title) {
    const block = add(content, 'section');
    add(block, 'h2', title);
    return block;
  }

  function render(reply) {
    const state = reply?.state;
    content.replaceChildren();
    if (!state) return;

    const currentTime = now();
    details(section('Batch'), [
      ['Batch ID', state.batch_id], ['Stage', stageNames[state.stage] ?? label(state.stage)],
      ['As of', state.as_of ?? unknown], ['Run updated', freshness(state.updated_at, currentTime)],
      ['Dashboard published', freshness(reply.publishedAt, currentTime)],
    ]);

    const policy = state.policy ?? {};
    const compare = { strictly_above: '>', gt: '>', gte: '≥', '>': '>', '>=': '≥' }[policy.equity_comparison];
    const min = percent(policy.minimum_equity_percent);
    details(section('Effective policy'), [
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

    details(section('Batch counts'), counts.map(([name, key]) => [name, count(state.counts?.[key])]));
    const sources = section('Source coverage');
    if (state.sources?.length) {
      const table = add(add(sources, 'div'), 'table');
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

    details(section('CSV'), [
      ['State', label(state.csv?.state)], ['Rows', count(state.csv?.row_count)],
      ['SHA-256', state.csv?.sha256 ?? unknown], ['Verified', freshness(state.csv?.verified_at, currentTime)],
    ]);
    details(section('Delivery receipt'), [
      ['State', label(state.delivery?.state)], ['Rows', count(state.delivery?.row_count)],
      ['SHA-256', state.delivery?.sha256 ?? unknown], ['Sent', freshness(state.delivery?.sent_at, currentTime)],
    ]);
  }

  async function poll(current) {
    let reply;
    try { reply = await read(); } catch {}
    if (current !== generation) return;
    if (reply?.ok) {
      lastGood = reply;
      status.textContent = reply.stale ? 'Dashboard data is stale.'
        : reply.state ? '' : 'No foreclosure CSV batch has been published.';
    } else {
      status.textContent = lastGood?.state
        ? 'Refresh failed. Showing the last available data.' : 'Foreclosure batch data is unavailable. Retrying…';
    }
    render(lastGood);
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

module.exports = { createForeclosureViewer };
