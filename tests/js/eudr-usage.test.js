'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadUsage({ account = null, authEnabled = false, usageOk = true } = {}) {
  const nodes = new Map();
  const requests = [];
  const window = {};
  const document = {
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, { textContent: 'Loading usage...', style: {} });
      return nodes.get(id);
    }
  };
  const context = vm.createContext({ window, document, console });
  const filename = path.resolve(__dirname, '../../website/js/app-eudr.js');
  vm.runInContext(fs.readFileSync(filename, 'utf8'), context, { filename });
  window.CanopexEudr.init({
    getApiReady: async () => {},
    getAccount: () => account,
    authEnabled: () => authEnabled,
    apiFetch: async url => {
      requests.push(url);
      return {
        ok: url === '/api/eudr/billing' || usageOk,
        json: async () => url === '/api/eudr/billing'
          ? { subscribed: true }
          : { current: { periodParcelsUsed: 3, includedParcels: 10 } }
      };
    }
  });
  return { nodes, requests, run: () => window.CanopexEudr.loadUsage() };
}

for (const authEnabled of [false, true]) {
  test(`missing account avoids usage requests with auth enabled=${authEnabled}`, async () => {
    const usage = loadUsage({ authEnabled });
    await usage.run();
    assert.deepEqual(usage.requests, []);
    assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Usage unavailable right now.');
    assert.notEqual(usage.nodes.get('eudr-parcels-used').textContent, 'Loading usage...');
  });
}

test('authenticated account fetches and renders actual usage', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, authEnabled: true });
  await usage.run();
  assert.deepEqual(usage.requests, ['/api/eudr/billing', '/api/eudr/usage']);
  assert.equal(usage.nodes.get('eudr-parcels-used').textContent, '3 / 10');
});

test('rejected authenticated usage stays unavailable rather than inventing quota', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, authEnabled: true, usageOk: false });
  await usage.run();
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Usage unavailable right now.');
});
