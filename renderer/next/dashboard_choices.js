'use strict';

const { PHONE_WIDTH } = require('./layout');

// `hosted` is the host's catalog state ({ entries, failed }) or null when none is configured.
function dashboardChoices(width, visibleSlot, { foreclosure = false, hosted = null } = {}) {
  return [
    { name: 'Design', active: visibleSlot?.startsWith('design:') ?? false },
    { name: 'Forge', active: visibleSlot?.startsWith('forge:') ?? false },
    ...(foreclosure ? [{ name: 'Foreclosure', active: visibleSlot === 'foreclosure' }] : []),
    ...(width >= PHONE_WIDTH ? [{ name: 'Composer', active: visibleSlot === 'composer' }] : []),
    ...(hosted?.entries || []).map(entry => ({ name: entry.name, hostedId: entry.id, active: visibleSlot === 'hosted:' + entry.id })),
    ...(hosted?.failed ? [{ name: 'Hosted dashboards unavailable. Retry', retry: true, active: false }] : []),
  ];
}

module.exports = { dashboardChoices };
