import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const root = dirname(dirname(fileURLToPath(import.meta.url)));
let failed = false;

for (const directory of ['src', 'tests', 'scripts']) {
  for (const entry of readdirSync(join(root, directory)).sort()) {
    if (!/\.(ts|mjs)$/.test(entry)) continue;
    const path = join(root, directory, entry);
    const source = readFileSync(path, 'utf8');
    if (/[\t ]+$/m.test(source) || !source.endsWith('\n')) {
      console.error(`${directory}/${entry}: trailing whitespace or missing final newline`);
      failed = true;
    }
    const result = spawnSync(process.execPath, ['--check', path], { encoding: 'utf8' });
    if (result.error || result.status !== 0) {
      console.error(result.error?.message ?? result.stderr);
      failed = true;
    }
  }
}

process.exitCode = failed ? 1 : 0;
