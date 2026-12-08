export function createShadowMonitor({ projects, get, request, archive, now = Date.now }) {
  let lastArchive = 0, pendingOff = false;
  return async function sampleShadow() {
    const samples = {}, failures = [], rates = {}, modes = {};
    for (const project of projects) {
      try {
        const value = await get(`/router/pool-shadow?project=${encodeURIComponent(project)}`);
        samples[project] = value;
        modes[project] = value.mode;
        const active = value.mode === 'on' || value.mode === 'drain';
        const pool = active ? await get(`/router/pools?project=${encodeURIComponent(project)}`) : null;
        const rate = active ? pool?.snapshot?.rateRemaining : value?.latest?.snapshot?.rateRemaining;
        rates[project] = Number.isFinite(rate) ? rate : null;
      } catch { failures.push(`${project}:read`); }
    }
    if (Object.values(samples).some(value => value.mode === 'shadow') && Object.values(rates).some(rate => rate !== null && rate < 1500)) pendingOff = true;
    const rollback = [];
    if (Object.values(modes).some(mode => mode === 'on' || mode === 'drain')) pendingOff = false;
    if (pendingOff) {
      for (const project of projects) {
        try {
          const response = await request(`/router/pool-shadow?project=${encodeURIComponent(project)}&mode=off`, 'POST');
          rollback.push({ project, status: response.status });
          if (!response.ok) failures.push(`${project}:off:${response.status}`);
        } catch { failures.push(`${project}:off`); }
      }
      if (rollback.length === projects.length && rollback.every(result => result.status === 200)) pendingOff = false;
    }
    let archived = false;
    if (now() - lastArchive >= 600000 && Object.keys(samples).length) {
      try { await archive({ at: new Date(now()).toISOString(), projects: samples }); lastArchive = now(); archived = true; }
      catch { failures.push('archive'); }
    }
    const rateAlerts = Object.entries(rates).filter(([, rate]) => rate !== null && rate < 1500).map(([project]) => project);
    return { modes, rates, rollback, failures, archived, pendingOff, rateAlerts };
  };
}
