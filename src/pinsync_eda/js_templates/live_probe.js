let projectName = '';
try {
  const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
  if (projInfo) {
    projectName = String(projInfo.friendlyName || projInfo.name || projInfo.uuid || '');
  }
} catch (e) {
  projectName = '';
}
return { ok: true, projectName };
