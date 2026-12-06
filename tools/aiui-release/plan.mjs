import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

// Keep the workflow's push/PR path filters in sync with these build inputs.
export const inputs = [
  'apps/glasses', 'modules/audio-input-js', 'modules/audio-output-js',
  'modules/core-session-js', 'modules/vision-capture-js',
  'tools/aiui-probe/build-stt-agent.mjs', 'tools/aiui-release',
  '.github/workflows/aiui-release.yml', '.node-version',
];
const versionPattern = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;

export function nextVersion(version, messages) {
  if (!versionPattern.test(version)) throw new Error(`Invalid version: ${version}`);
  const [major, minor, patch] = version.split('.').map(Number);
  if (messages.some(message => /^[\w-]+(?:\([^\n]*\))?!:/m.test(message) || /^BREAKING[ -]CHANGE:/m.test(message))) {
    return `${major + 1}.0.0`;
  }
  if (messages.some(message => /^feat(?:\([^\n]*\))?:/m.test(message))) return `${major}.${minor + 1}.0`;
  return `${major}.${minor}.${patch + 1}`;
}

export function plan(cwd = process.cwd(), ref = 'HEAD') {
  const git = (...args) => execFileSync('git', args, { cwd, encoding: 'utf8' }).trim();
  const sourceSha = git('rev-parse', '--verify', `${ref}^{commit}`);
  const allTags = git('tag', '--list', 'glasses-v*').split('\n')
    .filter(tag => versionPattern.test(tag.slice('glasses-v'.length)))
    .sort((a, b) => {
      const av = a.slice(9).split('.').map(Number), bv = b.slice(9).split('.').map(Number);
      return bv[0] - av[0] || bv[1] - av[1] || bv[2] - av[2];
    });
  const mergedTags = new Set(git('tag', '--merged', sourceSha, '--list', 'glasses-v*').split('\n'));
  const previousTag = allTags.find(tag => mergedTags.has(tag)) ?? null;
  // Actions concurrency does not guarantee FIFO ordering. An older queued run
  // must not publish over a release that already contains its source commit.
  const superseded = allTags.some(tag => git('rev-parse', `${tag}^{commit}`) !== sourceSha &&
    git('merge-base', sourceSha, tag) === sourceSha);
  const alreadyTagged = previousTag !== null && git('rev-parse', `${previousTag}^{commit}`) === sourceSha;
  const changed = !superseded && (!previousTag || alreadyTagged || git('diff', '--name-only', previousTag, sourceSha, '--', ...inputs) !== '');
  const messages = git('log', '--first-parent', '--format=%B%x00', previousTag ? `${previousTag}..${sourceSha}` : sourceSha,
    '--', ...inputs).split('\0').map(message => message.trim()).filter(Boolean);
  const initialVersion = JSON.parse(readFileSync(`${cwd}/apps/glasses/package.json`, 'utf8')).version;
  if (!versionPattern.test(initialVersion)) throw new Error('apps/glasses/package.json must declare a stable SemVer version');
  const version = alreadyTagged ? previousTag.slice(9)
    : previousTag ? nextVersion(previousTag.slice(9), messages) : initialVersion;
  return { sourceSha, previousTag, version, tag: `glasses-v${version}`, changed, alreadyTagged, superseded };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  console.log(JSON.stringify(plan(process.cwd(), process.argv[2] ?? 'HEAD')));
}
