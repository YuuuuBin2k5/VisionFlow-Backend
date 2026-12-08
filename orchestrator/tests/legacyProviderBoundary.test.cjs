const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');
const helper = require('../src/telegram/geminiHelper');

test('legacy helper never sends requests or rotates configured providers', async () => {
  const previous = global.fetch;
  let calls = 0;
  global.fetch = async () => { calls++; throw new Error('Network forbidden'); };
  try {
    await assert.rejects(helper.generateContentWithFallback('Fixture prompt'), error =>
      error.code === 'LEGACY_PROVIDER_MIGRATION_REQUIRED');
    assert.equal(calls, 0);
  } finally {
    global.fetch = previous;
  }
});

test('actual bot generation functions block AI while retaining explicit inputs/config', async () => {
  // Load only the actual pure function declarations, avoiding bot startup,
  // Prisma/Redis connections and Telegram messages in an offline test.
  const file = path.join(__dirname, '../src/telegram/bot.ts');
  const source = fs.readFileSync(file, 'utf8');
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
  const names = ['isAutoMusicValue', 'resolveConcreteMusicIdea', 'generateSingleVideoIdea', 'generateSmartSuggestions'];
  const declarations = tree.statements.filter(node => ts.isFunctionDeclaration(node) && names.includes(node.name?.text));
  assert.equal(declarations.length, names.length);
  const sandbox = { assertLegacyProviderMigrated: helper.assertLegacyProviderMigrated,
    fetch: async () => { throw new Error('Unmanaged network forbidden'); } };
  vm.createContext(sandbox);
  const js = ts.transpileModule(declarations.map(node => node.getText(tree)).join('\n'),
    { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText;
  vm.runInContext(js, sandbox);
  const actual = await sandbox.resolveConcreteMusicIdea('Explicit title', 'Explicit artist');
  assert.equal(actual.songTitle, 'Explicit title');
  assert.equal(actual.artistName, 'Explicit artist');
  for (const action of [() => sandbox.resolveConcreteMusicIdea('HOT TRENDING', 'AUTO DETECT'),
    () => sandbox.generateSingleVideoIdea('Topic', 'Audience')]) {
    await assert.rejects(action(), error => error.code === 'LEGACY_PROVIDER_MIGRATION_REQUIRED');
  }
  assert.equal(await sandbox.generateSmartSuggestions('Explicit title', 'Explicit artist'), null);
});

test('JSON parser remains usable for explicitly supplied content', () => {
  assert.deepEqual(helper.cleanAndParseJson('```json\n{"title":"Fixture"}\n```'), { title: 'Fixture' });
});
