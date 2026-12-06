'use strict';

const { PHONE_WIDTH } = require('./layout');

function dashboardChoices(width, visibleSlot, { foreclosure = false } = {}) {
  return [
    { name: 'Design', active: visibleSlot?.startsWith('design:') ?? false },
    { name: 'Forge', active: visibleSlot?.startsWith('forge:') ?? false },
    ...(foreclosure ? [{ name: 'Foreclosure', active: visibleSlot === 'foreclosure' }] : []),
    ...(width >= PHONE_WIDTH ? [{ name: 'Composer', active: visibleSlot === 'composer' }] : []),
  ];
}

module.exports = { dashboardChoices };
