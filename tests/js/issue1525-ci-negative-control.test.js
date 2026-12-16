const test = require('node:test');

test('issue 1525 CI negative control fails deliberately', () => {
  throw new Error('intentional CI negative control');
});
