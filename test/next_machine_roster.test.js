'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {streamHost, showMachineIcons, hostSigil} = require('../renderer/host_presentation');

test('known host aliases count once and an observed second host enables marks', () => {
  const config = {chatStream:{localHost:'primary',hostMap:{local:'primary',alias:'primary'}},hostColors:{primary:'forest-green',other:'red'}};
  assert.equal(streamHost(config,'alias'),'primary');
  assert.equal(showMachineIcons(config,['local'],['alias']),false);
  assert.equal(showMachineIcons(config,['local'],['alias','other']),true);
  assert.equal(showMachineIcons(config,['local','other'],[]),true);
  assert.equal(hostSigil(config,'local',['local','other']),'djinni');
  assert.equal(hostSigil(config,'other',['local','other']),'sun');
});
