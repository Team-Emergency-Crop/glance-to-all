import { cp, mkdir, readFile, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { syncRuntime } from '../aiui-probe/build-stt-agent.mjs';

export async function prepare(output, version, coreWs) {
  if (!/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.test(version)) throw new Error('Invalid SemVer version');
  const url = new URL(coreWs);
  if (!['ws:', 'wss:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error('Core must be a ws/wss URL without credentials, query or fragment');
  }
  await mkdir(output); // Never overwrite an existing build or local project.
  await cp(new URL('../../apps/glasses/', import.meta.url), output, { recursive: true });
  await syncRuntime(output);
  const packagePath = resolve(output, 'package.json');
  const pkg = JSON.parse(await readFile(packagePath, 'utf8'));
  pkg.version = version;
  await writeFile(packagePath, JSON.stringify(pkg, null, 2) + '\n');
  const configPath = resolve(output, 'config.js');
  const config = await readFile(configPath, 'utf8');
  const declaration = /^export const CORE_WS = .*;$/m;
  if (!declaration.test(config)) throw new Error('Missing CORE_WS declaration in config.js');
  // Preserve all other checked-in settings, including camera and timing options.
  await writeFile(configPath, config.replace(declaration, () => `export const CORE_WS = ${JSON.stringify(coreWs)};`));
  const ignorePath = resolve(output, '.aixignore');
  const existingIgnore = await readFile(ignorePath, 'utf8').catch(error => {
    if (error.code === 'ENOENT') return '';
    throw error;
  });
  await writeFile(ignorePath, `${existingIgnore}\nAGENTS.md\nREADME.md\nnode_modules/\n.git/\n.env\n.env.*\n`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  await prepare(resolve(process.argv[2]), process.argv[3], process.env.AIUI_CORE_WS);
}
