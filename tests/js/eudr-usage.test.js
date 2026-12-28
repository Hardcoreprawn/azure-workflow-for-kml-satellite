'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const FIXED_NOW = Date.parse('2026-12-15T12:00:00+00:00');

function loadUsage({
  account = null,
  authEnabled = false,
  billingOk = true,
  usageOk = true,
  billingPeriodParcelsUsed = 9,
  usagePeriodParcelsUsed = 12,
  billingPeriodStart = '2026-12-01T00:00:00+00:00',
  billingPeriodEnd = '2027-01-01T00:00:00+00:00',
  usageOrgId = 'org-1',
  usagePeriodStart = '2026-12-01T00:00:00+00:00',
  usagePeriodEnd = '2027-01-01T00:00:00+00:00',
  usageBillingMode = 'free_pilot',
  usageChargeable = false,
  apiFetch: customApiFetch = null,
} = {}) {
  const nodes = new Map();
  const requests = [];
  const verificationChanges = [];
  const window = {};
  const document = {
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, { textContent: 'Loading usage...', style: {} });
      return nodes.get(id);
    }
  };
  const context = vm.createContext({ window, document, console });
  context.Date = class extends Date {
    static now() { return FIXED_NOW; }
  };
  const timers = [];
  context.setTimeout = (callback, delay) => {
    timers.push({ callback, delay });
    return timers.length;
  };
  context.clearTimeout = () => {};
  const filename = path.resolve(__dirname, '../../website/js/app-eudr.js');
  vm.runInContext(fs.readFileSync(filename, 'utf8'), context, { filename });
  window.CanopexEudr.init({
    getApiReady: async () => {},
    getAccount: () => account,
    authEnabled: () => authEnabled,
    onVerificationChange: () => verificationChanges.push(true),
    apiFetch: customApiFetch || (async url => {
      requests.push(url);
      return {
        ok: url === '/api/eudr/billing' ? billingOk : usageOk,
        json: async () => url === '/api/eudr/billing'
          ? { org_id: 'org-1', period_start: billingPeriodStart, period_end: billingPeriodEnd, period_parcels_used: billingPeriodParcelsUsed, included_parcels: 10, billing_mode: 'free_pilot', chargeable: false }
            : { current: { orgId: usageOrgId, periodStart: usagePeriodStart, periodEnd: usagePeriodEnd, billingMode: usageBillingMode, chargeable: usageChargeable, periodParcelsUsed: usagePeriodParcelsUsed, includedParcels: 10, overageParcels: 2, quotaAllowance: 55, quotaRemaining: 48, quotaUsed: 7, estimatedSpendGbp: 6 } }
      };
    })
  });
  return {
    nodes,
    requests,
    timers,
    run: () => window.CanopexEudr.loadUsage(),
    getSnapshot: () => window.eudrBillingData(),
    verificationChanges,
    setBillingOk(value) { billingOk = value; },
    setUsageOk(value) { usageOk = value; },
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks() {
  for (let turn = 0; turn < 8; turn += 1) await Promise.resolve();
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

test('verified preflight snapshot uses tariff counts from the usage response', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, billingPeriodParcelsUsed: 9, usagePeriodParcelsUsed: 11 });
  await usage.run();

  assert.equal(usage.getSnapshot().period_parcels_used, 11);
  assert.equal(usage.getSnapshot().included_parcels, 10);
  assert.equal(usage.getSnapshot().usage_verified, true);
});

test('expired matching billing and usage responses do not verify no-charge status', async () => {
  const usage = loadUsage({
    account: { id: 'owner' },
    billingPeriodStart: '2026-11-01T00:00:00+00:00',
    billingPeriodEnd: '2026-12-01T00:00:00+00:00',
    usagePeriodStart: '2026-11-01T00:00:00+00:00',
    usagePeriodEnd: '2026-12-01T00:00:00+00:00',
  });
  await usage.run();

  assert.equal(usage.getSnapshot(), null);
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Billing status unavailable');
});

test('missing usage tariff counts do not verify no-charge status', async () => {
  const usage = loadUsage({ account: { id: 'owner' }, usagePeriodParcelsUsed: null });
  await usage.run();

  assert.equal(usage.getSnapshot(), null);
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Billing status unavailable');
});

test('verified usage schedules a refresh at the billing period boundary', async () => {
  const usage = loadUsage({ account: { id: 'owner' } });
  await usage.run();
  const requestCount = usage.requests.length;

  assert.equal(usage.timers.length, 1);
  assert.ok(usage.timers[0].delay > 0);
  assert.ok(usage.timers[0].delay <= 2147483647);
  await usage.timers[0].callback();

  assert.equal(usage.requests.length, requestCount + 2);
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
  const priorChangeCount = usage.verificationChanges.length;
  usage.setBillingOk(false);
  await usage.run();
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Billing status unavailable');
  assert.equal(usage.nodes.get('app-eudr-usage-spend').textContent, '—');
  assert.equal(usage.nodes.get('app-hero-plan-note').textContent, 'Billing status unavailable');
  assert.equal(usage.getSnapshot(), null);
  assert.ok(usage.verificationChanges.length > priorChangeCount);
});

test('failed usage refresh clears a previous no-charge status', async () => {
  const usage = loadUsage({ account: { id: 'owner' } });
  await usage.run();
  const priorChangeCount = usage.verificationChanges.length;
  usage.setUsageOk(false);
  await usage.run();

  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, 'Usage unavailable right now.');
  assert.equal(usage.nodes.get('app-eudr-usage-spend').textContent, '—');
  assert.equal(usage.getSnapshot(), null);
  assert.ok(usage.verificationChanges.length > priorChangeCount);
});

test('only the latest overlapping usage refresh can publish state after an older failure', async () => {
  const olderBilling = deferred();
  const staleBilling = deferred();
  const newerBilling = deferred();
  const olderUsage = deferred();
  const newerUsage = deferred();
  const billingResponses = [olderBilling, staleBilling, newerBilling];
  const usageResponses = [olderUsage, newerUsage];
  const requests = [];
  const usage = loadUsage({
    account: { id: 'owner' },
    apiFetch: url => {
      requests.push(url);
      if (url === '/api/eudr/billing') return billingResponses.shift().promise;
      return usageResponses.shift().promise;
    },
  });

  const olderRefresh = usage.run();
  await flushMicrotasks();
  assert.deepEqual(requests, ['/api/eudr/billing']);
  olderBilling.resolve({
    ok: true,
    json: async () => ({ org_id: 'org-1', period_start: '2026-12-01T00:00:00+00:00', period_end: '2027-01-01T00:00:00+00:00', billing_mode: 'free_pilot', chargeable: false }),
  });
  await flushMicrotasks();
  assert.deepEqual(requests, ['/api/eudr/billing', '/api/eudr/usage']);

  const staleBillingRefresh = usage.run();
  await flushMicrotasks();
  assert.deepEqual(requests, ['/api/eudr/billing', '/api/eudr/usage', '/api/eudr/billing']);

  const newerRefresh = usage.run();
  await flushMicrotasks();
  assert.deepEqual(requests, ['/api/eudr/billing', '/api/eudr/usage', '/api/eudr/billing', '/api/eudr/billing']);
  newerBilling.resolve({
    ok: true,
    json: async () => ({ org_id: 'org-1', period_start: '2026-12-01T00:00:00+00:00', period_end: '2027-01-01T00:00:00+00:00', billing_mode: 'free_pilot', chargeable: false }),
  });
  await flushMicrotasks();
  assert.deepEqual(requests, ['/api/eudr/billing', '/api/eudr/usage', '/api/eudr/billing', '/api/eudr/billing', '/api/eudr/usage']);
  newerUsage.resolve({
    ok: true,
    json: async () => ({ current: { orgId: 'org-1', periodStart: '2026-12-01T00:00:00+00:00', periodEnd: '2027-01-01T00:00:00+00:00', billingMode: 'free_pilot', chargeable: false, periodParcelsUsed: 42, includedParcels: 10, quotaAllowance: 55, quotaUsed: 7 } }),
  });
  await newerRefresh;

  olderUsage.reject(new Error('older usage request failed'));
  await olderRefresh;
  staleBilling.resolve({
    ok: true,
    json: async () => ({ org_id: 'org-stale', period_start: '2026-12-01T00:00:00+00:00', period_end: '2027-01-01T00:00:00+00:00', billing_mode: 'free_pilot', chargeable: false }),
  });
  await staleBillingRefresh;

  assert.equal(requests.length, 5);
  assert.equal(usage.getSnapshot().period_parcels_used, 42);
  assert.equal(usage.getSnapshot().usage_verified, true);
  assert.equal(usage.nodes.get('eudr-parcels-note').textContent, '42 EUDR parcels · no charge during pilot');
  assert.equal(usage.nodes.get('app-eudr-usage-included').textContent, '7 / 55');
});
