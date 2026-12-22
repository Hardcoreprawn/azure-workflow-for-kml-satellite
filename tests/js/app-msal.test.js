'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '../..');
const SCRIPT = fs.readFileSync(path.join(ROOT, 'website/js/app-msal.js'), 'utf8');

function loadAuth(ensureWorkspace) {
  const events = [];
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, { style: {}, textContent: '', hidden: false });
      return elements.get(id);
    },
  };
  const window = {
    CanopexCiam: {
      getCiamConfig: () => ({}),
      buildApiScopes: () => [],
      authEnabled: () => true,
      ensureMsalReady: async () => ({}),
      getAccount: () => ({ userId: 'tenant:user' }),
      getCurrentUser: () => ({ userId: 'tenant:user' }),
      getToken: async () => 'token',
      login() {},
      logout() {},
      reauthInPlace: async () => ({}),
    },
  };
  const sandbox = vm.createContext({ window, document, console, URL, Promise, setImmediate });
  vm.runInContext(SCRIPT, sandbox);
  window.CanopexAuth.init({
    getApiReady: () => Promise.resolve(),
    getAccount: () => ({ userId: 'tenant:user', name: 'Test User' }),
    loadBillingStatus: () => events.push('billing'),
    loadEudrUsage: () => events.push('eudr'),
    loadAnalysisHistory: () => events.push('history'),
    ensureWorkspace: async () => {
      events.push('workspace');
      return ensureWorkspace();
    },
  });
  return { auth: window.CanopexAuth, elements, events };
}

test('signed-in usage loads only after workspace setup succeeds', async () => {
  const { auth, events } = loadAuth(async () => ({ org_id: 'org-1' }));
  auth.updateAuthUI();
  await new Promise((resolve) => setImmediate(resolve));

  assert.deepEqual(events, ['workspace', 'billing', 'eudr', 'history']);
});

test('signed-in usage stays gated and shows setup guidance when workspace creation fails', async () => {
  const { auth, elements, events } = loadAuth(async () => {
    throw new Error('workspace unavailable');
  });
  auth.updateAuthUI();
  await new Promise((resolve) => setImmediate(resolve));

  assert.deepEqual(events, ['workspace']);
  assert.match(elements.get('app-account-note').textContent, /workspace could not be prepared/i);
});
