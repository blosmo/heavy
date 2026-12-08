export function localOnlyLabels(config) {
  if (!Array.isArray(config?.projects)) throw new Error('local_agent_projects_missing');
  const result = new Map();
  for (const project of config.projects) {
    if (project.miniOnly !== true) continue;
    if (typeof project.project !== 'string' || !Array.isArray(project.labels) || project.labels.some(label => typeof label !== 'string')) throw new Error('local_agent_project_invalid');
    if (!result.has(project.project)) result.set(project.project, new Set());
    for (const label of project.labels) result.get(project.project).add(label);
  }
  return result;
}
export function cloudJobs(jobs, labels = new Set()) {
  return jobs.filter(job => !job.labels?.some(label => labels.has(label)));
}
