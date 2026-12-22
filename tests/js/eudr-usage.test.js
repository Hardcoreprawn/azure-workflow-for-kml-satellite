'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadUsage({
  account = null,
  authEnabled = false,
  billingOk = true,
  usageOk = true,
  usageOrgId = 'org-1',
  usagePeriodStart = '2026-12-01T00:00:00+00:00',
  usagePeriodEnd = '2027-01-01T00:00:00+00:00',
  usageBillingMode = 'free_pilot',
  usageChargeable = false,
} = {}) {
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
        ok: url === '/api/eudr/billing' ? billingOk : usageOk,
        json: async () => url === '/api/eudr/billing'
          ? { org_id: 'org-1', period_start: '2026-12-01T00:00:00+00:00', period_end: '2027-01-01T00:00:00+00:00', billing_mode: 'free_pilot', chargeable: false }
            : { current: { orgId: usageOrgId, periodStart: usagePeriodStart, periodEnd: usagePeriodEnd, billingMode: usageBillingMode, chargeable: usageChargeable, periodParcelsUsed: 12, includedParcels: 10, overageParcels: 2, quotaAllowance: 55, quotaRemaining: 48, quotaUsed: 7, estimatedSpendGbp: 6 } }
      };
    }
  });
  return {
    nodes,
    requests,
    run: () => window.CanopexEudr.loadUsage(),
    setBillingOk(value) { billingOk = value; },
  };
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

test('authenticated account renders quota and no-charge pilot state', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, authEnabled: true });
  await usage.run();
  assert.deepEqual(usage.requests, ['/api/eudr/billing', '/api/eudr/usage']);
  assert.equal(usage.nodes.get('eudr-parcels-used').textContent, '7 / 55');
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, '12 EUDR parcels · 2 shadow-priced · no charge during pilot');
  assert.equal(usage.nodes.get('app-eudr-usage-spend').textContent, '£6.00 · shadow only');
});

test('rejected authenticated usage stays unavailable rather than inventing quota', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, authEnabled: true, usageOk: false });
  await usage.run();
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Usage unavailable right now.');
});

test('mismatched chargeability does not show a no-charge claim', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, usageChargeable: true });
  await usage.run();
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Billing status unavailable');
  assert.equal(usage.nodes.get('app-eudr-usage-spend').textContent, '—');
  assert.equal(usage.nodes.get('app-hero-plan-note').textContent, 'Billing status unavailable');
});

test('missing usage billing mode does not show a no-charge claim', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, usageBillingMode: null });
  await usage.run();
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Billing status unavailable');
  assert.equal(usage.nodes.get('app-eudr-usage-spend').textContent, '—');
});

test('billing status from a different org does not show a no-charge claim', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, usageOrgId: 'org-2' });
  await usage.run();
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Billing status unavailable');
  assert.equal(usage.nodes.get('app-eudr-usage-spend').textContent, '—');
});

test('billing status from a different period does not show a no-charge claim', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, usagePeriodStart: '2026-11-01T00:00:00+00:00' });
  await usage.run();
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Billing status unavailable');
  assert.equal(usage.nodes.get('app-eudr-usage-spend').textContent, '—');
});

test('failed billing refresh clears a previous no-charge status', async () => {
  const usage = loadUsage({ account: { id: 'owner' } });
  await usage.run();
  usage.setBillingOk(false);
  await usage.run();
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Billing status unavailable');
  assert.equal(usage.nodes.get('app-eudr-usage-spend').textContent, '—');
  assert.equal(usage.nodes.get('app-hero-plan-note').textContent, 'Billing status unavailable');
});
