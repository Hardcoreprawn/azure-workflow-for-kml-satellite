'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('shows actionable guidance when KML is rejected for a DOCTYPE', () => {
  const statuses = [];
  const window = {};
  const context = vm.createContext({
    window,
    document: { querySelector: () => null }
  });
  const source = fs.readFileSync(
    path.join(__dirname, '../../website/js/app-analysis-progress.js'),
    'utf8'
  );
  vm.runInContext(source, context);

  window.CanopexAnalysisProgress.init({
    setAnalysisStatus: (message, tone) => statuses.push({ message, tone }),
    getActiveProfile: () => ({}),
    getAnalysisPhases: () => ['submit', 'ingestion', 'acquisition', 'fulfilment', 'enrichment', 'complete'],
    getAnalysisPhaseDetails: () => ({}),
    summarizeRunTiming: () => ({})
  });
  window.CanopexAnalysisProgress.updateStory('ingestion', 'Failed', {
    customStatus: {
      failure_code: 'unsupported_kml_doctype',
      user_message: "We couldn't process this KML because it contains a DOCTYPE/DTD declaration."
    }
  });

  assert.deepEqual(statuses, [
    {
      message: "We couldn't process this KML because it contains a DOCTYPE/DTD declaration.",
      tone: 'error'
    }
  ]);
});
