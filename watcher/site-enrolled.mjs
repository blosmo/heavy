// The enrollment ({project: {github, repo_id, branch, ...}}) of the site file that router/site_config.py finds, or
// of the system file beside it: COMPUTE_SITE_CONFIG, config/site.json of this checkout, ~/.config/compute/site.json.
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { userInfo } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

export function siteFile(env = process.env) {
  const candidates = [env.COMPUTE_SITE_CONFIG, fileURLToPath(new URL('../config/site.json', import.meta.url)),
    join(userInfo().homedir, '.config/compute/site.json')].filter(Boolean);
  const found = candidates.find(path => existsSync(path));
  if (!found) throw new Error(`no site file: ${candidates.join(', ')}`);
  return found;
}

export function systemProjects(path) {
  const real = realpathSync(path);
  const system = join(dirname(real), basename(real).endsWith('.example.json') ? 'system.example.json' : 'system.json');
  if (!existsSync(system)) return undefined;
  const projects = JSON.parse(readFileSync(system, 'utf8')).projects;
  return projects && Object.fromEntries(Object.entries(projects)
    .map(([name, { repo, ...row }]) => [name, { github: repo, ...row }]));
}

export function readSiteEnrolled(path = siteFile()) {
  const enrolled = JSON.parse(readFileSync(path, 'utf8')).enrolled ?? systemProjects(path);
  if (!enrolled || typeof enrolled !== 'object' || Array.isArray(enrolled)) throw new Error(`${path}: site setting enrolled is missing`);
  return Object.fromEntries(Object.entries(enrolled).filter(([name]) => !name.startsWith('_')));
}
