const TARGET_PAGE = __TARGET_PAGE_JSON__;
const envVersion = eda.sys_Environment.getEditorCurrentVersion();
const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
if (!projInfo) {
  throw new Error('No active project open in this JLCEDA Pro session.');
}

const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
if (!schs || schs.length === 0 || !schs[0].page || schs[0].page.length === 0) {
  throw new Error('Active project has no schematic pages.');
}

const allPages = [];
for (const s of schs) {
  for (const p of (s.page || [])) {
    allPages.push({ schName: s.name, schUuid: s.uuid, name: p.name, uuid: p.uuid });
  }
}

let chosen = allPages[0];
if (TARGET_PAGE && String(TARGET_PAGE).toLowerCase() !== 'all') {
  const needle = String(TARGET_PAGE).trim().toLowerCase();
  const exact = allPages.find(p => String(p.name || '').trim().toLowerCase() === needle);
  const partial = allPages.find(p => String(p.name || '').trim().toLowerCase().includes(needle));
  chosen = exact || partial;
  if (!chosen) {
    throw new Error(`Schematic page '${TARGET_PAGE}' not found. Available pages: ${allPages.map(p => p.name).join(', ')}`);
  }
}

const tabId = await eda.dmt_EditorControl.openDocument(chosen.uuid);
if (tabId) {
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
}
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });

const nf = await eda.sch_ManufactureData.getNetlistFile('pinsync_live_export', 'Protel2');
const netlistText = nf && typeof nf.text === 'function' ? await nf.text() : String(nf || '');

let drcViolations = [];
try {
  const res = await eda.sch_Drc.check(true, false, true);
  if (Array.isArray(res)) drcViolations = res;
} catch (e) {
  drcViolations = [{ type: 'warn', rule: 'DRC_UNAVAILABLE', message: String(e) }];
}

return {
  edaVersion: envVersion,
  projectName: projInfo.friendlyName || projInfo.name || projInfo.uuid,
  projectUuid: projInfo.uuid,
  schematicName: chosen.schName,
  pageName: chosen.name,
  pages: allPages.map(p => p.name),
  pageCount: allPages.length,
  consistent,
  drcCount: drcViolations.length,
  drcViolations,
  netlistText,
};
