import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { plan, nextVersion } from '../plan.mjs';
import { prepare } from '../prepare.mjs';

test('SemVer uses the highest relevant change and resets lower components', () => {
  assert.equal(nextVersion('1.2.3', ['fix(glasses): retry']), '1.2.4');
  assert.equal(nextVersion('1.2.3', ['docs: update', 'feat(glasses): camera']), '1.3.0');
  assert.equal(nextVersion('1.2.3', ['feat: camera', 'fix(glasses)!: change input']), '2.0.0');
  assert.equal(nextVersion('1.2.3', ['refactor: input\n\nBREAKING CHANGE: removed mode']), '2.0.0');
  assert.throws(() => nextVersion('01.2.3', []));
});

test('real history scopes versions to app inputs, handles retries and batches missed changes', async () => {
  const cwd = await mkdtemp(join(tmpdir(), 'aiui-history-'));
  const git = (...args) => execFileSync('git', args, { cwd, encoding: 'utf8' }).trim();
  const commit = async (path, content, message) => {
    await writeFile(join(cwd, path), content);
    git('add', path); git('commit', '-qm', message);
  };
  try {
    git('init', '-q'); git('config', 'user.name', 'Release Test'); git('config', 'user.email', 'test@example.com');
    await mkdir(join(cwd, 'apps/glasses'), { recursive: true });
    await commit('apps/glasses/package.json', '{"version":"1.0.0"}', 'feat: initial app');
    assert.equal(plan(cwd).version, '1.0.0');
    git('tag', 'glasses-v1.0.0');
    assert.equal(plan(cwd).alreadyTagged, true);
    assert.equal(plan(cwd).version, '1.0.0');
    await commit('unrelated.txt', 'feature', 'feat!: unrelated breaking change');
    assert.equal(plan(cwd).changed, false);
    await commit('apps/glasses/app.js', 'first', 'fix(glasses): retry');
    assert.equal(plan(cwd).version, '1.0.1');
    await commit('apps/glasses/app.js', 'second', 'feat(glasses): camera');
    assert.equal(plan(cwd).version, '1.1.0');
    const earlier = git('rev-parse', 'HEAD~1');
    git('tag', 'glasses-v1.1.0');
    assert.equal(plan(cwd, earlier).superseded, true);
    assert.equal(plan(cwd, earlier).changed, false);
    await commit('apps/glasses/app.js', 'third', 'chore: rebuild');
    assert.equal(plan(cwd).version, '1.1.1');
    await commit('apps/glasses/app.js', 'fourth', 'feat!: change input');
    assert.equal(plan(cwd).version, '2.0.0');
  } finally { await rm(cwd, { recursive: true, force: true }); }
});

test('release project has its own version and endpoint and preserves runtime settings', async () => {
  const cwd = await mkdtemp(join(tmpdir(), 'aiui-package-'));
  const output = join(cwd, 'agent');
  try {
    await prepare(output, '2.3.4', 'wss://example.com/ws/session');
    assert.equal(JSON.parse(await readFile(join(output, 'package.json'), 'utf8')).version, '2.3.4');
    const config = await readFile(join(output, 'config.js'), 'utf8');
    assert.match(config, /CORE_WS = "wss:\/\/example.com\/ws\/session"/);
    // All config other than the deployment address is copied verbatim.
    const source = await readFile(new URL('../../../apps/glasses/config.js', import.meta.url), 'utf8');
    assert.equal(config.replace(/^export const CORE_WS = .*;$/m, ''), source.replace(/^export const CORE_WS = .*;$/m, ''));
    assert.equal(await readFile(join(output, 'lib/core-session.js'), 'utf8'),
      await readFile(new URL('../../../modules/core-session-js/core-session.js', import.meta.url), 'utf8'));
    await assert.rejects(prepare(output, '2.3.4', 'wss://example.com/ws/session'), /EEXIST/);
    await assert.rejects(prepare(join(cwd, 'bad'), '2.3.4', 'https://example.com'));
    await assert.rejects(prepare(join(cwd, 'secret'), '2.3.4', 'wss://user:pass@example.com'));
  } finally { await rm(cwd, { recursive: true, force: true }); }
});
