import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { siteFile, readSiteEnrolled } from './site-enrolled.mjs';

test('the enrollment is read from COMPUTE_SITE_CONFIG first, without note keys', () => {
  const file = join(mkdtempSync(join(tmpdir(), 'site-')), 'site.json');
  writeFileSync(file, JSON.stringify({ enrolled: { _doc: 'note', app: { github: 'example/app', repo_id: 1, branch: 'main' } } }));
  assert.equal(siteFile({ COMPUTE_SITE_CONFIG: file }), file);
  assert.deepEqual(readSiteEnrolled(file), { app: { github: 'example/app', repo_id: 1, branch: 'main' } });
});

test('a site file without the enrollment is an error that names it', () => {
  const file = join(mkdtempSync(join(tmpdir(), 'site-')), 'site.json');
  writeFileSync(file, JSON.stringify({ hosts: {} }));
  assert.throws(() => readSiteEnrolled(file), /site setting enrolled is missing/);
});


test('a site file without the enrollment takes the projects of the system file beside it', () => {
  const folder = mkdtempSync(join(tmpdir(), 'site-'));
  writeFileSync(join(folder, 'site.json'), JSON.stringify({ hosts: {} }));
  writeFileSync(join(folder, 'system.json'), JSON.stringify({ projects: { app: { repo: 'example/app', repo_id: 1, branch: 'main', gate: 'own' } } }));
  assert.deepEqual(readSiteEnrolled(join(folder, 'site.json')),
    { app: { github: 'example/app', repo_id: 1, branch: 'main', gate: 'own' } });
  writeFileSync(join(folder, 'site.json'), JSON.stringify({ enrolled: { old: { github: 'example/old', repo_id: 2, branch: 'main' } } }));
  assert.deepEqual(Object.keys(readSiteEnrolled(join(folder, 'site.json'))), ['old']);
});
