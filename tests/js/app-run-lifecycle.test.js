'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '../..');
const SCRIPT = fs.readFileSync(path.join(ROOT, 'website/js/app-run-lifecycle.js'), 'utf8');

function loadLifecycle(apiFetch) {
  const window = {};
  const sandbox = vm.createContext({ window, console });
  vm.runInContext(SCRIPT, sandbox);
  window.CanopexRunLifecycle.init({ apiFetch });
  return window.CanopexRunLifecycle;
}

test('workspace preflight reuses the authenticated active organization', async () => {
  const requests = [];
  const lifecycle = loadLifecycle(async (url, options) => {
    requests.push({ url, options });
    return { status: 200, json: async () => ({ org: { org_id: 'org-1' } }) };
  });

  const org = await lifecycle.ensureWorkspaceBeforeUpload();

  assert.equal(org.org_id, 'org-1');
  assert.deepEqual(requests.map((request) => request.options.method), ['GET']);
});

test('workspace preflight creates a one-person workspace after successful empty lookup', async () => {
  const requests = [];
  const lifecycle = loadLifecycle(async (url, options) => {
    requests.push({ url, options });
    if (options.method === 'GET') {
      return { status: 200, json: async () => ({ org: null }) };
    }
    return { status: 201, json: async () => ({ org: { org_id: 'new-org' } }) };
  });

  const org = await lifecycle.ensureWorkspaceBeforeUpload();

  assert.equal(org.org_id, 'new-org');
  assert.equal(requests.length, 2);
  assert.equal(requests[1].url, '/api/org');
  assert.equal(requests[1].options.method, 'POST');
  assert.deepEqual(JSON.parse(requests[1].options.body), { name: 'My Workspace' });
});

test('workspace preflight does not create an organization when lookup fails', async () => {
  const requests = [];
  const lifecycle = loadLifecycle(async (url, options) => {
    requests.push({ url, options });
    return { status: 503, json: async () => ({ error: 'Organization lookup unavailable' }) };
  });

  await assert.rejects(lifecycle.ensureWorkspaceBeforeUpload(), /Unable to verify organization access/);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].options.method, 'GET');
});

test('workspace preflight preserves the sign-in message for rejected 401 responses', async () => {
  const unauthorized = new Error('Authentication required');
  unauthorized.status = 401;
  const lifecycle = loadLifecycle(async () => {
    throw unauthorized;
  });

  await assert.rejects(
    lifecycle.ensureWorkspaceBeforeUpload(),
    /Sign in before creating a workspace and uploading an analysis/
  );
});
