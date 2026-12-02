// Read the composed selection without booting plugins or evaluating !!js.
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';

try {
  const [cli, ...overlays] = process.argv.slice(2);
  const require = createRequire(cli);
  const yaml = require('js-yaml');
  const schema = yaml.JSON_SCHEMA.extend(new yaml.Type('tag:yaml.org,2002:js', {
    kind: 'scalar', construct: source => ({ __jsExpr: source }),
  }));
  const dumped = spawnSync(process.execPath, [cli, '--profile', 'headless',
    ...overlays.flatMap(path => ['--patch', path]), '--dump-config'], {
    encoding: 'utf8', maxBuffer: 16 * 1024 * 1024, windowsHide: true,
    env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' },
  });
  if (dumped.error || dumped.status !== 0) throw new Error('dump failed');
  const rows = yaml.load(dumped.stdout, { schema });
  function find(entries) {
    if (!Array.isArray(entries)) return;
    for (const entry of entries) {
      if (entry.id === 'agent-default-model') return entry.config;
      const nested = entry.group && find(entry.config);
      if (nested) return nested;
    }
  }
  const config = find(rows);
  if (!config || !config.provider || !config.model) throw new Error('model selection missing');
  // Never return provider credentials or the rest of the profile dump.
  process.stdout.write(JSON.stringify(Object.fromEntries(
    ['provider', 'model', 'reasoningEffort'].filter(key => key in config).map(key => [key, config[key]]))));
} catch {
  process.stderr.write('Cannot read the composed DSH default model configuration.');
  process.exitCode = 1;
}
