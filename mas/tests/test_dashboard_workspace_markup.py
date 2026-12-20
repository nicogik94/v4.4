"""Lightweight dashboard markup regression checks for the canonical workspace UI."""
import re
import shutil
import subprocess
import unittest
from pathlib import Path


_HERE = Path(__file__).resolve()
HTML_PATH = None
HTML_V5_PATH = None
DOC_V5_DASHBOARD_PATH = None
for root in (_HERE.parents[1], _HERE.parents[2]):
    candidate = root / "dashboards" / "index.html"
    if candidate.exists():
        HTML_PATH = candidate
    v5_candidate = root / "dashboards" / "index-v5.html"
    if v5_candidate.exists():
        HTML_V5_PATH = v5_candidate
    doc_candidate = root / "docs" / "v5-DASHBOARD-CANONICALIZATION.md"
    if doc_candidate.exists():
        DOC_V5_DASHBOARD_PATH = doc_candidate
    if HTML_PATH is not None and HTML_V5_PATH is not None and DOC_V5_DASHBOARD_PATH is not None:
        break
if HTML_PATH is None:
    HTML_PATH = _HERE.parents[1] / "dashboards" / "index.html"
if HTML_V5_PATH is None:
    HTML_V5_PATH = _HERE.parents[1] / "dashboards" / "index-v5.html"
if DOC_V5_DASHBOARD_PATH is None:
    DOC_V5_DASHBOARD_PATH = _HERE.parents[1] / "docs" / "v5-DASHBOARD-CANONICALIZATION.md"


class TestDashboardWorkspaceMarkup(unittest.TestCase):
    def test_canonical_dashboard_entrypoint_uses_v5_experience(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        self.assertIn("v5 canonical dashboard", html)
        self.assertIn("canonical operator workflow", html)
        self.assertIn("classify, hypotheses, gauntlet, audit, strategy, sqi, monitor, report", html)
        self.assertIn("Portfolio Operations", html)
        self.assertIn("command palette", html)
        self.assertIn("Operator review support", html)
        self.assertIn("Missing information for operator review", html)
        self.assertIn("renderClarificationMetrics", html)
        self.assertIn("renderClarificationReviewRows", html)
        self.assertIn("operatorReviewSupportNextAction", html)
        self.assertIn("Saved answer review", html)
        self.assertIn("Answer preview", html)
        self.assertIn("required open", html)
        self.assertIn("derived_summary", html)
        self.assertIn("review_rows", html)
        self.assertIn("Bayesian advisory", html)
        self.assertIn("Demo framing", html)
        self.assertIn("Framing label only", html)
        self.assertIn("does not create vertical runtime packs", html)
        self.assertIn('value="technology_readiness"', html)
        self.assertIn("Technology Readiness &amp; Transfer Audit", html)
        self.assertIn("Assess technology maturity, TRL, evidence gaps, IP/protection considerations, validation plan, transfer readiness, and next-level recommendations.", html)

        self.assertNotIn("controlled experimental dashboard", html)
        self.assertNotIn("controlled local demo", html)
        self.assertNotIn("canonical dashboard remains index.html", html)
        self.assertNotIn("v5 controlled local demo", html)
        self.assertNotIn("Portfolio / Operator summary", html)
        self.assertNotIn("Follow-up questions", html)
        self.assertNotIn("chatbot", html)
        self.assertNotIn("workflow gate", html)

    def test_canonical_dashboard_api_routes_and_workflow_controls_are_present(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        for route in (
            "/projects/queue",
            "/projects/${pid}/workspace",
            "/projects/${pid}/overview",
            "/projects/${pid}/policy-audit",
            "/projects/${pid}/files",
            "/projects/${pid}/knowledge",
            "/projects/${pid}/clarifications",
            "/projects/${pid}/report",
            "/projects/${pid}/outcomes",
            "/projects/${pid}/run",
            "/projects/${pid}/kill",
            "/projects/${pid}/input",
            "/calibration/priors",
            "/calibration/deltas",
            "/calibration/framework-performance?days=30",
        ):
            self.assertIn(route, html)

        self.assertIn("applyApiBaseInput", html)
        self.assertIn("normalizeApiBase", html)
        self.assertIn("API_BASE_STORAGE_KEY", html)
        self.assertIn("query-param", html)
        self.assertIn("localStorage", html)
        self.assertIn("apiUrl = () => API_BASE", html)
        self.assertIn("http://localhost:8000", html)

        for tab_value, label in (
            ("overview", "Overview"),
            ("workflow", "Workflow"),
            ("evidence", "Evidence & Risks"),
            ("trace", "Decision Trace"),
            ("report", "Report & Export"),
        ):
            self.assertIn(f"{tab_value}: '{label}'", html)
        self.assertIn("const WORKSPACE_TABS = ['overview', 'workflow', 'evidence', 'trace', 'report']", html)
        self.assertIn("const tabs = WORKSPACE_TABS", html)
        self.assertIn("normalizeWorkspaceTab", html)
        for legacy_tab, current_tab in (
            ("decide", "overview"),
            ("outcomes", "overview"),
            ("calibration", "overview"),
            ("bayesian", "trace"),
            ("audit", "trace"),
        ):
            self.assertIn(f"{legacy_tab}: '{current_tab}'", html)
        self.assertIn('data-tab="${t}"', html)
        self.assertIn("WORKSPACE_TABS.forEach(t =>", html)
        self.assertIn("title: `Go to ${TAB_LABELS[t]}`", html)
        self.assertNotIn("const tabs = ['decide', 'evidence', 'outcomes', 'calibration', 'report', 'audit']", html)

        for phase in ("classify", "hypotheses", "gauntlet", "audit", "strategy", "sqi", "monitor", "report"):
            self.assertIn(phase, html)
        self.assertIn(
            "['classify', 'hypotheses', 'gauntlet', 'audit', 'strategy', 'sqi', 'monitor', 'report']",
            html,
        )

    def test_canonical_runtime_readiness_details_are_present(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        self.assertIn("/health", html)
        self.assertIn("/runtime/preflight", html)
        self.assertIn("/runtime/release-readiness", html)
        self.assertIn("diagnosticPill", html)
        self.assertIn("runtime-readiness-panel", html)
        self.assertIn("Local runtime readiness only", html)
        self.assertIn("Release blockers", html)
        self.assertIn("Release warnings", html)
        self.assertIn("Preflight failed/degraded checks", html)
        self.assertIn("runtimePreflightItems", html)
        self.assertIn("runtimeReleaseItems", html)
        self.assertIn("renderRuntimeReadinessPanel", html)
        self.assertIn("renderRuntimeHealthPanel", html)
        self.assertIn("runtime-health-panel", html)
        self.assertIn("Runtime health", html)
        self.assertIn("Global runtime only. This is separate from project lifecycle state.", html)
        self.assertIn("Persistence / database", html)
        self.assertIn("Durable run-state", html)
        self.assertIn("Workflow queue", html)
        self.assertIn("Release gate", html)
        self.assertIn("Freshness", html)
        self.assertIn("runtimeHealthSummary", html)
        self.assertIn("syncRuntimeHealthPanel", html)
        self.assertGreaterEqual(html.count("${renderRuntimeHealthPanel()}"), 2)
        self.assertNotIn("Runtime readiness details", html)

    def test_portfolio_operations_landing_and_filters_are_present(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        for expected in (
            "#/                    → Portfolio Operations landing view",
            "renderPortfolioOverview",
            "Portfolio Operations",
            "Start from Portfolio signals on the left",
            "portfolio-landing-card",
            "Decision Attention Queue",
            "Showing the current project result set.",
        ):
            self.assertIn(expected, html)

        self.assertIn("const PORTFOLIO_FILTERS = [", html)
        for filter_key, label in (
            ("needs_attention", "Needs attention"),
            ("active", "Active"),
            ("complete", "Complete"),
            ("all", "All"),
        ):
            self.assertIn(f"key: '{filter_key}', label: '{label}'", html)
        self.assertIn("renderPortfolioFilterControl", html)
        self.assertIn("data-portfolio-filter", html)
        self.assertIn("portfolio-filter-btn", html)
        self.assertIn("filterPortfolioProjects", html)

        self.assertIn("function isCompletedProject(project)", html)
        self.assertIn("project_status || '').toLowerCase() === 'completed'", html)
        self.assertIn("if (isCompletedProject(project)) return [];", html)
        self.assertIn("if (filterKey === 'complete') return rows.filter(isCompletedProject);", html)
        self.assertIn("not complete and not attention", html)
        self.assertIn("project_status completed", html)
        self.assertIn("Open the project workspace to review report and exports.", html)

        self.assertIn("function projectAttentionReasons(project)", html)
        self.assertIn("function projectNeedsAttention(project)", html)
        self.assertIn("attention-row", html)
        self.assertIn("requires_approval", html)
        self.assertIn("has_stale_downstream", html)
        self.assertIn("active_risk_count", html)
        self.assertIn("No projects currently match attention signals from queue fields.", html)

    def test_portfolio_v3_visual_hooks_preserve_live_markup(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        for expected in (
            "--shell: #211F1B",
            "--surface-3: #ECE7DE",
            ".portfolio-filter-btn[data-portfolio-filter=\"needs_attention\"].active",
            ".portfolio-filter-btn[data-portfolio-filter=\"active\"].active",
            ".portfolio-filter-btn[data-portfolio-filter=\"complete\"].active",
            ".attention-row::before",
            ".attention-row.attention-blocked::before",
            ".attention-row.attention-approval::before",
            ".portfolio-project-row.completed::before",
            ".portfolio-project-row.review-required::before",
            ".portfolio-project-row.selected",
            ".project-row.completed .project-name",
            ".project-row.review-required .project-name",
            ".signal.warn",
            ".signal.bad",
            "function attentionToneClass(project)",
            "function projectRowStateClasses(project)",
        ):
            self.assertIn(expected, html)

        self.assertIn('button class="portfolio-project-row ${escapeHtml(projectRowStateClasses(p))}" type="button" data-pid=', html)
        self.assertIn('button class="attention-row ${escapeHtml(attentionToneClass(p))}', html)
        self.assertIn("document.querySelectorAll('.ops-list-item[data-pid], .attention-row[data-pid], .portfolio-project-row[data-pid]')", html)
        self.assertIn("routeTo(`project/${pid}`)", html)
        self.assertIn("if (filterKey === 'complete') return rows.filter(isCompletedProject);", html)
        self.assertIn("if (isCompletedProject(project)) return [];", html)

    def test_runtime_health_v3_visual_hooks_are_present(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        for expected in (
            ".runtime-health-panel",
            ".runtime-health-panel.ok",
            ".runtime-health-panel.warn",
            ".runtime-health-panel.err",
            '.runtime-health-panel[data-runtime-status="fetch_failed"]',
            ".runtime-health-head",
            ".runtime-health-grid",
            ".runtime-health-item",
            ".runtime-health-item.ok .value",
            ".runtime-health-item.warn .value",
            ".runtime-health-item.err .value",
            'data-runtime-status="${escapeHtml(summary.status)}"',
            "Runtime health",
            "Global runtime only. This is separate from project lifecycle state.",
            "fetch failed",
        ):
            self.assertIn(expected, html)

        self.assertNotIn("runtime retry", html.lower())
        self.assertNotIn("Retry runtime", html)

    def test_v3_prototype_only_controls_and_copy_are_absent(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        for forbidden in (
            "Review States",
            "All values illustrative",
            "Analysis Type",
            "illustrative mock",
            "api.decide.local:8800",
        ):
            self.assertNotIn(forbidden, html)

    def test_workspace_tabs_use_portfolio_operations_structure(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        for expected in (
            "activeTab: 'overview'",
            "const WORKSPACE_TABS = ['overview', 'workflow', 'evidence', 'trace', 'report']",
            "const tabs = WORKSPACE_TABS",
            "if (state.activeTab === 'overview') return renderDecide();",
            "if (state.activeTab === 'workflow') return renderOutcomesTab();",
            "if (state.activeTab === 'evidence') return renderEvidenceStub();",
            "if (state.activeTab === 'trace') return renderAuditStub();",
            "if (state.activeTab === 'report') return renderReportStub();",
            "if (state.activeTab === 'overview') sections = renderInspectorDecide();",
            "else if (state.activeTab === 'workflow') sections = renderInspectorCalibration();",
            "else if (state.activeTab === 'evidence') sections = renderInspectorEvidence();",
            "else if (state.activeTab === 'trace') sections = renderInspectorAudit();",
            "else if (state.activeTab === 'report') sections = renderInspectorReport();",
        ):
            self.assertIn(expected, html)

    def test_canonical_export_profile_controls_are_present(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        self.assertIn("renderExportProfileControl", html)
        self.assertIn("exportProjectProfile", html)
        self.assertIn("syncExportProfileFormatOptions", html)
        self.assertIn("export-profile-select", html)
        self.assertIn("export-format-select", html)
        self.assertIn("export-profile-submit", html)

        for label in (
            "Client-safe after review",
            "Operator-only",
            "Internal archive",
        ):
            self.assertIn(label, html)

        for profile in (
            "report",
            "decision_memo_pilot_plan",
            "client_dossier",
            "operator_dossier",
            "machine_archive",
            "client_monitoring_template",
            "operator_monitoring_template",
            "technology_readiness_workbook",
        ):
            self.assertIn(profile, html)

        for fmt in ("pdf", "docx", "zip", "xlsx"):
            self.assertIn(fmt, html)
        self.assertIn("/export?profile=", html)
        self.assertIn("reportProfileExportUrl", html)
        self.assertIn("profileExportUrl(pid, 'report', fmt)", html)
        self.assertIn("legacyExportUrl", html)
        self.assertIn("/export/${encodeURIComponent(fmt)}", html)
        self.assertIn("/projects/{id}/export?profile=report&format=docx", html)
        self.assertIn("/projects/{id}/export?profile=report&format=pdf", html)
        self.assertIn("Download DOCX", html)
        self.assertIn("Download PDF", html)
        self.assertIn("Download monitoring XLSX — Client", html)
        self.assertIn("Download monitoring XLSX — Operator", html)
        self.assertIn("data-profile-export=\"client_monitoring_template\"", html)
        self.assertIn("data-profile-export=\"operator_monitoring_template\"", html)
        self.assertIn("generatedReportMode", html)
        self.assertIn("generatedReportMetadataStatus", html)
        self.assertIn("decisionMemoExportSupported", html)
        self.assertIn("metadata_status", html)
        self.assertIn("report_output?.generated_report_mode", html)
        self.assertIn("renderReportRerunNotice", html)
        self.assertIn("renderReportQualityNotice", html)

        for old_label in (
            "Client dossier",
            "Operator dossier",
            "Machine archive",
            "Client monitoring template",
            "Operator monitoring template",
        ):
            self.assertNotIn(old_label, html)

    def test_late_project_load_cannot_replace_the_current_report_or_warning(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")
        loader = html.split("async function loadProject(pid) {", 1)[1].split("\n}", 1)[0]
        self.assertLess(loader.index("pid !== state.selectedProjectId"), loader.index("state.projectRequest = request"))
        self.assertIn("pid === state.selectedProjectId && state.projectRequest === request", loader)
        for branch in (loader.split("await Promise.all", 1)[1].split("} catch", 1)[0], loader.split("} catch", 1)[1]):
            self.assertLess(branch.index("if (!isCurrent()) return false;"), branch.index("state.project = "))
        router = html.split("async function onHashChange() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("if (projectChanged && !(await loadProject(projectId))) return;", router)
        self.assertLess(loader.index("state.project = {"), loader.index("const route = parseHash()"))
        self.assertIn("if (route.projectId === pid) state.activeTab = normalizeWorkspaceTab(route.tab)", loader)
        self.assertIn("if (!(await loadProject(state.selectedProjectId))) return;", html)

    def _exercise_dashboard(self, names, scenario):
        node = shutil.which("node")
        if not node or not HTML_PATH.exists():
            self.skipTest("requires Node and the dashboard bundle")
        html = HTML_PATH.read_text(encoding="utf-8")
        functions = []
        for name in names:
            match = re.search(rf"^(?:async )?function {name}\(.*?^\}}", html, re.MULTILINE | re.DOTALL)
            self.assertIsNotNone(match, name)
            functions.append(match.group())
        script = "\n".join(functions) + "\n" + scenario
        result = subprocess.run([node, "-"], input=script, capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "done")

    def test_refresh_winning_the_initial_request_preserves_roi_deep_link(self):
        self._exercise_dashboard((
            "parseHash", "normalizeWorkspaceTab", "classToken", "isAutomationRoiProject",
            "onHashChange", "loadProject", "refresh",
        ), """
const assert = require('assert').strict;
const state = {}, location = { hash: '#/project/example/automation_roi' };
const AUTOMATION_ROI_TAB = 'automation_roi', WORKSPACE_TABS = ['overview'], LEGACY_TAB_ALIASES = {};
const noop = () => {}, $ = () => ({}), freshRoiState = () => ({});
const renderProjects = noop, renderMain = noop, loadHealth = noop, loadProjects = noop;
const loadLearningEngine = noop, loadDecisionPlane = noop;
let releaseInitial, roiLoads = 0;
const loadAutomationRoiWorkspace = () => { roiLoads++; };
const apiGet = async path => {
  if (path.endsWith('/state') && !releaseInitial) {
    await new Promise(resolve => { releaseInitial = resolve; });
    return { project_id: 'example', project_type: 'strategic_audit' };
  }
  return { project_id: 'example', project_type: 'automation_roi' };
};
(async () => {
  const initial = onHashChange();
  await refresh();
  releaseInitial();
  await initial;
  assert.equal(state.project.fullState.project_type, 'automation_roi');
  assert.equal(state.activeTab, 'automation_roi');
  assert.equal(roiLoads, 1);
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_project_switch_retires_forms_and_slow_refresh_can_finish(self):
        self._exercise_dashboard((
            "onHashChange", "parseHash", "normalizeWorkspaceTab", "renderMain", "renderInspector",
            "refresh", "refreshNow", "loadProject", "formProjectId", "onBriefSave",
            "onRunProject", "openKillModal", "closeKillModal", "confirmKill", "syncStopIndicators", "killSwitchView", "workflowAction",
        ), r"""
const assert = require('node:assert/strict');
const location = {hash: '#/project/B/evidence'};
const state = {selectedProjectId:'A', activeTab:'evidence', projects:[{project_id:'B'}],
               project:{fullState:{project_id:'A'}}, roi:{}};
const AUTOMATION_ROI_TAB = 'automation_roi', WORKSPACE_TABS = ['evidence'], LEGACY_TAB_ALIASES = {};
const elements = {}, $ = id => elements[id] ??= {focus(){}, addEventListener(){}};
const noop = () => {}, freshRoiState = () => ({}), toast = noop;
const loadHealth = noop, loadProjects = noop, loadLearningEngine = noop, renderProjects = noop;
const blank = () => '', escapeHtml = String, TAB_LABELS = {};
const renderHero = p => p.project_name, renderRuntimeReadinessPanel = blank, renderRuntimeHealthPanel = blank;
const renderSanitizationAlert = blank, renderNextAction = blank, renderPhaseStrip = blank;
const renderBudget = blank, renderTabs = blank, renderTabContent = blank, renderInspectorEvidence = blank;
const wireHeroActions = noop, wireTabs = noop, wireEvidence = noop, wireInspector = noop;
const writes = [], pending = [];
const apiPatch = async (path, body) => { writes.push([path, body]); return {}; };
const apiPost = async path => writes.push(path);
const apiGet = async path => path.endsWith('/state') ? new Promise((resolve, reject) =>
  pending.push({resolve, reject})) : {};
const form = (pid, isConnected = true) => ({currentTarget:{closest: selector => {
  assert.equal(selector, '[data-workspace-project]');
  return {isConnected, dataset:{workspaceProject:pid}};
}}});
const projectB = {project_id:'B', project_name:'Beta', brief:'Brief B'};
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  $('main-pane').innerHTML = $('inspector').innerHTML = 'Private text A';
  $('ev-edit-name').value = 'Alpha';
  $('ev-edit-brief').value = 'Brief A';
  openKillModal(form('A'));
  assert.equal($('kill-modal').hidden, false);
  const initial = onHashChange();
  assert.match($('main-pane').innerHTML, /Loading project/);
  assert.match($('inspector').innerHTML, /Waiting for project data/);
  assert.equal($('kill-modal').hidden, true);
  $('kill-reason').value = 'stale';
  await confirmKill();
  await onBriefSave(form('A'));
  assert.deepEqual(writes, []);

  // A refresh can overtake the initial route. Leave the read pending across
  // three more timer ticks without incurring any real 15-second sleeps.
  const first = refresh();
  await tick();
  for (let n=0; n<3; ++n) { refresh(); await tick(); }
  assert.equal(pending.length, 2);
  pending[1].resolve(projectB);
  await first;
  assert.match($('main-pane').innerHTML, /data-workspace-project="B"/);
  pending[0].reject(Error('obsolete'));
  await initial;
  assert.equal(state.project.fullState.project_id, 'B');
  await onBriefSave(form('A'));
  await onBriefSave(form('B', false));
  await onRunProject(form('A'));
  openKillModal(form('A'));
  assert.equal($('kill-modal').hidden, true);
  assert.deepEqual(writes, []);

  // Explicit retry still works even when the previous request hangs.
  const late = refresh();
  await tick();
  const retry = refreshNow();
  await tick();
  pending[3].resolve(projectB);
  await retry;
  pending[2].resolve({...projectB, project_name:'obsolete'});
  await late;
  assert.equal(state.project.fullState.project_name, 'Beta');
  $('ev-edit-name').value = 'Beta';
  $('ev-edit-brief').value = 'Edited B';
  const save = onBriefSave(form('B'));
  await tick();
  assert.deepEqual(writes, [['/projects/B/input', {brief:'Edited B'}]]);
  pending[4].resolve({...projectB, brief:'Edited B'});
  await save;

  // A late success from another project cannot overwrite B or expose its data.
  location.hash = '#/project/A/evidence';
  const older = onHashChange();
  location.hash = '#/project/B/evidence';
  const newer = onHashChange();
  pending[6].resolve(projectB);
  await newer;
  pending[5].resolve({project_id:'A', project_name:'Private A'});
  await older;
  assert.equal(state.project.fullState.project_id, 'B');
  assert.doesNotMatch($('main-pane').innerHTML, /Private A/);
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_stalled_knowledge_cannot_hide_emergency_stop_or_block_refresh(self):
        self._exercise_dashboard((
            "apiGet", "loadProject", "renderMain", "formProjectId", "paletteBuildItems",
            "openKillModal", "closeKillModal", "confirmKill", "syncStopIndicators", "killSwitchView", "workflowAction",
        ), r"""
const assert = require('node:assert/strict');
const state = {selectedProjectId:'B', projects:[]};
const elements = {}, $ = id => elements[id] ??= {focus(){}, addEventListener(k, fn){ this[k] = fn; }};
Object.assign($('main-pane'), {querySelector:()=>null, querySelectorAll:()=>[]});
const toast = () => {}, renderInspector = () => {}, escapeHtml = String;
const parseHash = () => ({}), apiUrl = () => '';
const tick = () => new Promise(resolve => setImmediate(resolve));
const writes = [];
let deadline, signal, releaseRead, releasePost, responseId = 'B';
const setTimeout = (fn, ms) => { assert.ok(ms > 0 && ms < 15000); deadline = fn; };
const clearTimeout = () => {};
const apiPost = path => new Promise(resolve => { writes.push(path); releasePost = resolve; });
const fetch = async (path, options) => {
  if (path.endsWith('/knowledge')) {
    signal = options.signal;
    // Ignore cancellation to verify that even a late reply cannot revive this data.
    await new Promise(resolve => { releaseRead = resolve; });
  }
  return {ok:true, json:async () => ({project_id:responseId})};
};
(async () => {
  const load = loadProject('B');
  await tick();
  assert.equal(state.project.fullState.project_id, 'B');
  assert.ok(state.projectRequest);
  assert.match($('main-pane').innerHTML, /Emergency Stop/);
  assert.doesNotMatch($('main-pane').innerHTML, /btn-run|<form/);
  const actions = paletteBuildItems().map(item => item.title);
  assert.ok(actions.includes('Fire kill switch'));
  assert.ok(!actions.includes('Run project'));
  const click = id => $('btn-kill').click({currentTarget:{closest: () =>
      ({isConnected:true, dataset:{workspaceProject:id}})}});
  closeKillModal();
  click('A');
  assert.equal($('kill-modal').hidden, true);
  click('B');
  assert.equal($('kill-modal').hidden, false);
  $('kill-reason').value = 'Synthetic stop';
  const stopping = confirmKill();
  assert.deepEqual(writes, ['/projects/B/kill']);

  deadline();
  assert.equal(await load, true);
  assert.equal(signal.aborted, true);
  assert.equal(state.projectRequest, null);
  assert.ok(state.project.knowledgeError);
  assert.equal(state.project.workspace.project_id, 'B');
  releaseRead();
  await tick();
  assert.equal(state.project.knowledge, null);

  state.selectedProjectId = 'C';
  state.project = null;
  closeKillModal();
  releasePost();
  await stopping;
  // A mismatched /state must not enable the action on the new selection.
  await loadProject('C');
  assert.match(state.project.error, /identity mismatch/);
  openKillModal();
  assert.equal($('kill-modal').hidden, true);
  assert.deepEqual(writes, ['/projects/B/kill']);
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_kill_status_is_conservative_across_dashboard_and_run_handler(self):
        self._exercise_dashboard((
            "killSwitchView", "workflowAction", "renderHero", "renderInputContractTags", "renderNextAction",
            "renderInspectorAudit", "renderInspectorDecide", "renderAuditStub", "paletteBuildItems",
            "onRunProject", "openKillModal", "loadProject",
        ), r"""
const assert = require('node:assert/strict');
const state = {selectedProjectId:'A', projects:[], dp:{events:[],approvals:[],policyDecisions:[]}};
const elements = {}, $ = id => elements[id] ??= {focus(){}};
const escapeHtml = String, fmtInt = String, WORKSPACE_TABS = [];
const renderMain = () => {}, parseHash = () => ({}), toast = () => {};
const writes = [], confirm = () => true, apiPost = async path => writes.push(path);
let expire;
const setTimeout = fn => { expire = fn; }, clearTimeout = () => {};
const apiGet = async path => path.endsWith('/policy-audit') ? new Promise(()=>{}) :
  (path.endsWith('/state') ? {project_id:'A', kill_switch_active:true, kill_switch_reason:'Halted'} : {});
(async () => {
  const load = loadProject('A');
  expire();
  assert.equal(await load, true);
  assert.ok(state.project.auditError);
  assert.equal(state.project.audit, null);
  assert.match(renderInspectorAudit(), /Halted/);
  for (const [flag, audit, status] of [
    [true, null, 'active'], [true, false, 'active'], [false, true, 'active'],
    [undefined, null, 'unknown'], [false, null, 'inactive'],
  ]) {
    const project = {project_id:'A', kill_switch_active:flag};
    state.project = {fullState: project, audit:audit === null ? null :
      {project_id:'A',kill_switch_active:audit}};
    const hero = renderHero(project, null, state.project.audit);
    const disabled = status !== 'inactive';
    assert.equal(/id="btn-run"[^>]*disabled/.test(hero), disabled);
    assert.equal(/id="btn-kill"[^>]*disabled/.test(hero), status === 'active');
    for (const panel of [renderInspectorDecide(),renderInspectorAudit(),renderAuditStub()]) {
      assert.ok(panel.includes(status === 'active' ? 'ACTIVE' : status));
    }
    const actions = paletteBuildItems();
    assert.equal(actions.find(item => item.title.startsWith('Run project')).disabled, disabled);
    if (disabled) {
      // A stale enabled button or an earlier action suggestion cannot authorize a run.
      $('btn-run').disabled = false;
      await onRunProject();
      assert.deepEqual(writes, []);
      assert.doesNotMatch(renderNextAction(project,null,state.project.audit,
        {next_operator_action:'Proceed now'}), /Proceed now/);
    }
    if (status === 'active') {
      openKillModal();
      assert.ok(!state.killModal);
    }
  }
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_pending_kill_does_not_own_another_modal_or_another_project(self):
        self._exercise_dashboard((
            "killSwitchView", "workflowAction", "openKillModal", "closeKillModal", "confirmKill", "syncStopIndicators", "onRunProject",
        ), r"""
const assert = require('node:assert/strict');
const state = {}, elements = {}, $ = id => elements[id] ??= {focus(){}};
Object.assign($('main-pane'), {querySelector:()=>null, querySelectorAll:()=>[]});
const messages = [], toast = msg => messages.push(msg);
const writes = [], apiPost = path => new Promise((resolve,reject)=>writes.push({path,resolve,reject}));
const confirm = () => true;
function select(pid) {
  closeKillModal();
  state.selectedProjectId = pid;
  state.project = {fullState:{project_id:pid,kill_switch_active:false}};
}
function start() {
  openKillModal();
  assert.equal($('kill-confirm').disabled,false);
  $('kill-reason').value = 'Synthetic reason';
  return confirmKill();
}
(async () => {
  select('A');
  const first = start();
  await confirmKill();
  assert.equal(writes.length,1);
  $('btn-run').disabled = false;
  await onRunProject();
  assert.equal(writes.length,1);
  select('B');
  const second = start();
  assert.deepEqual(writes.map(w=>w.path),['/projects/A/kill','/projects/B/kill']);
  writes[0].resolve({project_id:'A', kill_switch_active:true});
  await first;
  assert.equal(state.killModal.pid,'B');
  assert.equal($('kill-confirm').disabled,true);
  assert.deepEqual(messages,[]);
  writes[1].reject(Error('simulated timeout'));
  await second;
  assert.equal($('kill-confirm').disabled,false);
  assert.equal(killSwitchView().status,'unknown');
  assert.equal(messages.length,1);
  const retry = confirmKill();
  assert.equal(writes.length,3);
  select('C');
  const third = start();
  select('B');
  writes[2].resolve({project_id:'B',kill_switch_active:true});
  await retry;
  assert.equal(killSwitchView().status, 'active');
  assert.equal($('btn-run').disabled,true);
  assert.equal(state.killModal,null);
  assert.equal(messages.length,1);
  select('D');
  openKillModal();
  writes[3].reject(Error('stale failure'));
  await third;
  assert.equal(state.killModal.pid,'D');
  assert.equal($('kill-confirm').disabled,false);
  assert.equal(messages.length,1);
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_refresh_expires_stalled_headers_and_bodies_then_discards_late_replies(self):
        self._exercise_dashboard((
            "refresh", "apiGet", "readWithDeadline", "fetchRuntimeDiagnostic", "loadLearningEngine",
            "loadProject", "loadReport", "loadCalibration",
        ), r"""
const assert = require('node:assert/strict');
const state = {selectedProjectId:'B', activeTab:'report'}, AUTOMATION_ROI_TAB = 'automation_roi';
const apiUrl = () => '', parseHash = () => ({}), $ = () => ({});
const renderMain = () => assert.ok(!state.roi?.busy), toast = () => {}, loadProjects = () => {};
const captureRoiFactDraft = () => {}, captureRoiFreezeDraft = () => {};
const tick = () => new Promise(resolve => setImmediate(resolve));
let health, priors, stalled, release, blockedSignal;
const loadHealth = async () => { health = await fetchRuntimeDiagnostic('/health'); };
const renderLearningEngineFallback = p => { priors = p; };
const timers = new Set();
const setTimeout = (fn,ms) => { assert.ok(ms > 0 && ms < 15000); timers.add(fn); return fn; };
const clearTimeout = fn => timers.delete(fn);
const fresh = {project_id:'B', project_name:'fresh', report:'fresh'};
const fetch = async (path,{signal}) => {
  if (path !== stalled) return {ok:true, json:async()=>fresh};
  stalled = null;
  blockedSignal = signal;
  // Deliberately ignore cancellation both before and after headers arrive.
  const deferred = new Promise(resolve=>{release=resolve;});
  if (path.endsWith('/state')) await deferred;
  return {ok:true, json:async()=>{ await deferred; return {...fresh,project_name:'old',report:'old'}; }};
};
(async () => {
  for (const path of ['/projects/B/state','/projects/B/report','/calibration/priors','/health',
                      '/projects/B/calibration']) {
    state.activeTab = path.endsWith('/calibration') ? 'workflow' : 'report';
    stalled = path;
    const first = refresh();
    await tick();
    assert.equal(stalled,null);
    assert.ok(state.refreshRequest);
    await refresh();
    assert.ok(state.refreshRequest);
    [...timers].forEach(expire => expire());
    await first;
    assert.ok(blockedSignal.aborted);
    assert.equal(state.refreshRequest,null);
    assert.equal(state.projectRequest,null);
    assert.equal(timers.size,0);
    if (path.endsWith('/state')) assert.match(state.project.error,/timed out/);
    if (path.endsWith('/report')) assert.equal(state.project.reportStatus,'unavailable');
    if (path === '/health') assert.equal(health.ok,false);
    if (path.endsWith('/priors')) assert.equal(priors,null);
    if (path.endsWith('/calibration')) assert.ok(state.project.calibration.projectCalibError);
    await refresh();
    release();
    await tick();
    assert.equal(health.body,fresh);
    assert.equal(priors,fresh);
    assert.equal(state.project.fullState.project_name,'fresh');
    if (state.activeTab === 'report') assert.equal(state.project.report,'fresh');
    else assert.equal(state.project.calibration.projectCalib,fresh);
  }
  // A freeze can start after the refresh check. Even a timed-out /state
  // must leave the active editor and its current project mounted.
  state.activeTab = AUTOMATION_ROI_TAB;
  state.roi = {busy:false};
  const previous = state.project;
  stalled = '/projects/B/state';
  const pending = refresh();
  await tick();
  state.roi.busy = true;
  [...timers].forEach(expire=>expire());
  await pending;
  assert.equal(state.project,previous);
  assert.equal(state.projectRequest,null);
  assert.equal(state.refreshRequest,null);
  release();
  await tick();
  assert.equal(state.project,previous);
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_stop_outcome_syncs_buttons_trace_and_inspector_across_dismissal(self):
        self._exercise_dashboard((
            "killSwitchView", "workflowAction", "openKillModal", "closeKillModal", "confirmKill",
            "syncStopIndicators", "renderNextAction", "renderInspectorAudit",
        ), r"""
const assert = require('node:assert/strict');
const state = {selectedProjectId:'A', activeTab:'trace', palette:{open:true},
               project:{fullState:{project_id:'A',kill_switch_active:false}},
               dp:{events:[],approvals:[],policyDecisions:[]}};
const elements = {}, $ = id => elements[id] ??= {focus(){}};
const toast = () => {}, escapeHtml = String, fmtInt = String;
const next = {}, badges = [{},{}], requests = [];
Object.assign($('main-pane'), {querySelector:()=>next, querySelectorAll:()=>badges});
const renderInspector = () => { $('inspector').innerHTML = renderInspectorAudit(); };
let palette;
const renderPalette = () => { palette = killSwitchView().status; };
const apiPost = () => new Promise((resolve,reject)=>requests.push({resolve,reject}));
function start() {
  openKillModal();
  $('kill-reason').value = 'Synthetic stop';
  return confirmKill();
}
(async () => {
  const first = start();
  assert.match($('btn-kill').textContent,/Stop pending/);
  assert.equal(palette,'pending');
  // Simulate a refresh replacing the controls while the POST is pending.
  elements['btn-kill'] = {textContent:'Stop pending', disabled:true};
  requests[0].reject(Error('simulated timeout'));
  await first;
  assert.equal($('kill-confirm').textContent,'Retry stop');
  closeKillModal();
  assert.equal($('btn-kill').disabled,false);
  assert.match($('btn-kill').textContent,/Emergency Stop/);
  assert.equal($('btn-run').disabled,true);
  assert.equal(palette,'unknown');
  assert.match($('inspector').innerHTML,/unknown/);
  assert.match(next.outerHTML,/Stop status unavailable/);
  for (const badge of badges) assert.equal(badge.innerHTML,'unknown');

  const second = start();
  closeKillModal();
  requests[1].resolve({project_id:'A',kill_switch_active:true});
  await second;
  assert.equal(state.killModal,null);
  assert.equal($('btn-kill').disabled,true);
  assert.equal($('btn-run').disabled,true);
  assert.equal(palette,'active');
  assert.match($('inspector').innerHTML,/ACTIVE/);
  assert.match(next.outerHTML,/Kill switch active/);
  for (const badge of badges) assert.match(badge.innerHTML,/ACTIVE/);
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_report_conflict_is_not_missing_and_an_explicit_acceptance_reloads_the_report(self):
        self._exercise_dashboard((
            "apiGet", "handleApiError", "readWithDeadline", "loadProject", "loadReport",
            "renderReportStub", "renderInspectorReport", "renderNextAction", "renderHero",
            "renderInputContractTags", "killSwitchView", "workflowAction", "onRunProject", "formProjectId",
        ), r"""
const assert = require('node:assert/strict');
const state = {selectedProjectId:'A',activeTab:'report'};
const escapeHtml = String, apiUrl = () => '', parseHash = () => ({}), toast = () => {};
const healthPassing = true, updateConnStatus = () => {}, loadDecisionPlane = () => {};
const run = {}, $ = () => run, prompts = [], writes = [];
let status = 409, summaryBlocked = false, outcome, approved = false, reads = 0, retryable = false;
const confirm = msg => { prompts.push(msg); return approved; };
const apiPost = async path => {
  writes.push(path);
  if (outcome === 'refuse') throw Object.assign(Error('changed'),{status:409});
  status = 200;
  return {status:outcome};
};
const renderMain = () => {};
const fetch = async path => {
  if (path.endsWith('/state')) return {ok:true, json:async()=>({
    project_id:'A', kill_switch_active:false, phase_status:{report:'completed'},
    report_awaiting_acceptance:summaryBlocked, report_acceptance_retryable:retryable, report:'Cached draft'
  })};
  if (!path.endsWith('/report')) return {ok:true, json:async()=>({})};
  ++reads;
  if (status !== 200) return {ok:false, status, text:async()=>'Synthetic error'};
  return {ok:true, json:async()=>({report:'Newly accepted'})};
};
(async () => {
  await loadProject('A');
  await loadReport('A');
  assert.equal(state.project.fullState.report,null);
  assert.match(renderReportStub(),/Report awaiting acceptance/);
  assert.doesNotMatch(renderReportStub(),/not generated|Run the project/);
  assert.doesNotMatch(renderInspectorReport(),/data-export|data-profile-export/);
  assert.match(renderHero(state.project.fullState),/id="btn-export"[^>]*disabled/);
  assert.doesNotMatch(renderNextAction(state.project.fullState,null,null,
    {next_operator_action:'Proceed to delivery'}),/Proceed to delivery/);
  await onRunProject();
  assert.equal(prompts.length,0);
  assert.equal(workflowAction().disabled,true);
  assert.deepEqual(writes,[]);
  status = 503;
  await loadReport('A');
  assert.match(renderReportStub(),/awaiting acceptance/);
  status = 404;
  await loadReport('A');
  assert.match(renderReportStub(),/Report not generated yet/);
  status = 503;
  await loadReport('A');
  assert.match(renderReportStub(),/Report unavailable/);
  summaryBlocked = retryable = true;
  await loadProject('A');
  await onRunProject();
  assert.match(prompts[0],/cannot start phases/);
  assert.deepEqual(writes,[]);
  approved = true;
  outcome = 'refuse';
  await onRunProject();
  assert.equal(workflowAction().disabled,true);
  run.disabled = false;
  await onRunProject();
  assert.deepEqual(writes,['/projects/A/run?accept_only=true']);
  for (outcome of ['accepted','already_complete']) {
    // Simulate an older /state still showing the hold after server acceptance.
    await loadProject('A');
    assert.match(renderReportStub(),/awaiting acceptance/);
    run.disabled = false;
    const count = reads;
    await onRunProject();
    assert.equal(reads,count+1);
    assert.equal(state.project.reportStatus,'ready');
    assert.equal(state.project.report,'Newly accepted');
  }
  assert.deepEqual(writes,Array(3).fill('/projects/A/run?accept_only=true'));
  // A stale report cannot be accepted and a generic Run click cannot launch
  // work. Only the explicit reviewed-phases button offers a paid confirmation.
  await loadProject('A');
  state.project.fullState.phase_status.report = 'stale';
  run.disabled = false;
  await onRunProject();
  assert.match(renderReportStub(),/Run reviewed phases/);
  const reviewed = {currentTarget:{id:'btn-run-reviewed',closest:()=>
    ({isConnected:true,dataset:{workspaceProject:'A'}})}};
  approved = false;
  await onRunProject(reviewed);
  assert.match(prompts.at(-1),/reviewed.*incur provider charges/);
  assert.equal(writes.length,3);
  approved = true;
  outcome = 'started';
  await onRunProject(reviewed);
  assert.equal(writes.length,4);
  assert.equal(writes.at(-1),'/projects/A/run');
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_manual_server_change_keeps_old_forms_on_the_original_origin(self):
        self._exercise_dashboard(("applyApiBaseInput",), r"""
const assert = require('node:assert/strict');
let API_BASE='https://old.invalid', apiConfig={}, reloads=0;
const input = {value:'https://new.invalid'}, $ = () => input;
const API_BASE_STORAGE_KEY = 'test', normalizeApiBase = String;
const saved = {}, localStorage = {setItem(k,v){saved[k]=v;}};
const window={location:{href:'https://ui.invalid/?api=old#/project/A',reload(){reloads++;}},
  history:{replaceState(a,b,url){window.location.href=url;}}};
const state = {killModal:{pid:'A'}, killRequests:new Map([['B',{status:'pending'}]])};
let accepted = false, prompts = 0;
const confirm = message => {
  prompts++;
  assert.match(message,/discards unsaved drafts/);
  assert.equal(input.value, 'https://new.invalid');
  assert.deepEqual(saved, {});
  return accepted;
};
applyApiBaseInput();
assert.equal(input.value, API_BASE);
assert.equal(state.killModal.pid, 'A');
assert.equal(state.killRequests.get('B').status, 'pending');
assert.deepEqual(saved, {});
assert.equal(window.location.href,'https://ui.invalid/?api=old#/project/A');
assert.equal(reloads,0);
accepted = true;
input.value = 'https://new.invalid';
applyApiBaseInput();
applyApiBaseInput(); // blur after Enter, while the new page is loading
assert.equal(prompts,2);
assert.equal(API_BASE,'https://old.invalid');
assert.equal(reloads,1);
assert.equal(saved.test,'https://new.invalid');
assert.equal(window.location.href,'https://ui.invalid/#/project/A');
console.log('done');
""")

    def test_late_responses_cannot_cross_projects_or_replace_a_newer_report(self):
        self._exercise_dashboard((
            "loadCalibration", "loadReport", "loadAutomationRoiWorkspace", "loadRoiResult", "roiMutate",
        ), r"""
const assert = require('node:assert/strict');
const state = {selectedProjectId:'A', project:{}, roi:{}};
const requests = [];
const renderMain = () => {}, pruneRoiDrafts = () => {};
const defer = path => new Promise(resolve => requests.push({path, resolve}));
const apiGet = async path => path.startsWith('/projects/A/') || path.endsWith('/report') ? defer(path) : {};
const apiPost = defer;
(async () => {
  const stale = [loadReport('A'), loadCalibration('A'), loadAutomationRoiWorkspace('A'),
                 loadRoiResult('record'), roiMutate({path:'/projects/A/update'})];
  const b = {project_id:'B'};
  state.selectedProjectId = 'B';
  state.project = {fullState:b};
  state.roi = {workspace:b, busy:true};
  for (const request of requests.splice(0)) request.resolve({project_id:'A', report:'A'});
  await Promise.all(stale);
  assert.deepEqual(state.project, {fullState:b});
  assert.deepEqual(state.roi, {workspace:b, busy:true});
  assert.equal(requests.length, 0);
  const early = loadReport('B'), late = loadReport('B');
  requests[1].resolve({report:'latest', report_freshness:{warning:'latest warning'}});
  await late;
  requests[0].resolve({report:'old'});
  await early;
  assert.equal(state.project.report, 'latest');
  assert.equal(state.project.reportFreshnessWarning, 'latest warning');
  console.log('done');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_report_freshness_warning_is_escaped_and_scoped_to_the_current_load(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")
        loader = html.split("async function loadReport(pid) {", 1)[1].split("\n}", 1)[0]
        self.assertIn("project === state.project", loader)
        self.assertIn("pid === state.selectedProjectId", loader)
        self.assertIn("project.reportRequest === request", loader)
        self.assertEqual(loader.count("if (!isCurrent()) return;"), 2)
        self.assertIn("project.reportFreshnessWarning = res?.report_freshness?.warning || ''", loader)
        self.assertIn("project.reportFreshnessWarning = ''", loader)
        view = html.split("function renderReportStub() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("state.project?.reportFreshnessWarning", view)
        self.assertIn("${escapeHtml(warning)}", view)

    def test_export_profile_selector_renders_unique_supported_options(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        standard_keys_match = re.search(r"const STANDARD_EXPORT_PROFILE_KEYS = \[(.*?)\];", html)
        self.assertIsNotNone(standard_keys_match)
        standard_keys = re.findall(r"'([^']+)'", standard_keys_match.group(1))
        self.assertEqual(standard_keys, ["report", "operator_dossier", "machine_archive"])

        labels = []
        for key in standard_keys:
            profile_match = re.search(rf"\n  {re.escape(key)}: \{{(.*?)\n  \}},", html, re.DOTALL)
            self.assertIsNotNone(profile_match, key)
            label_match = re.search(r"label: '([^']+)'", profile_match.group(1))
            self.assertIsNotNone(label_match, key)
            labels.append(label_match.group(1))

        self.assertEqual(labels.count("Client-safe after review"), 1)
        self.assertEqual(labels.count("Operator-only"), 1)
        self.assertEqual(labels.count("Internal archive"), 1)
        self.assertIn("const profiles = exportProfilesForProject();", html)
        self.assertIn("profiles.map(([value, config])", html)
        self.assertNotIn("Object.entries(EXPORT_PROFILES).map", html)

        self.assertIn("function isTechnologyReadinessProject(project)", html)
        self.assertIn("function technologyReadinessWorkbookExportSupported()", html)
        self.assertIn("isTechnologyReadinessProject(project) && technologyReadinessWorkbookExportSupported()", html)
        self.assertIn("keys.push(TECHNOLOGY_READINESS_EXPORT_PROFILE_KEY)", html)
        self.assertIn("keys.splice(1, 0, 'decision_memo_pilot_plan')", html)

    def test_dashboard_surfaces_supported_input_contract_labels_only(self):
        if not HTML_PATH.exists():
            self.skipTest("dashboard bundle is not mounted in this execution environment")
        html = HTML_PATH.read_text(encoding="utf-8")

        self.assertIn("renderInputContractTags", html)
        self.assertIn("workspace?.input_contract", html)
        self.assertIn("Input contract:", html)
        self.assertNotIn("Request ID:", html)
        self.assertNotIn("Run ID:", html)

    def test_index_v5_is_compatibility_entrypoint(self):
        if not HTML_V5_PATH.exists():
            self.skipTest("dashboard v5 compatibility entrypoint is not mounted")
        html = HTML_V5_PATH.read_text(encoding="utf-8")

        self.assertIn("compatibility entry point", html)
        self.assertIn("canonical/default operator dashboard", html)
        self.assertIn("dashboards/index.html", html)
        self.assertIn("window.location.replace", html)
        self.assertIn("index.html", html)
        self.assertNotIn("controlled experimental", html)
        self.assertNotIn("not promoted", html)
        self.assertNotIn("canonical dashboard remains", html)

    def test_v5_dashboard_canonicalization_doc_is_updated(self):
        if not DOC_V5_DASHBOARD_PATH.exists():
            self.skipTest("v5 dashboard canonicalization doc is not mounted in this execution environment")
        doc = DOC_V5_DASHBOARD_PATH.read_text(encoding="utf-8")

        self.assertIn("`dashboards/index.html` is the canonical/default", doc)
        self.assertIn("`dashboards/index-v5.html` remains as a compatibility", doc)
        self.assertIn("Runtime Readiness", doc)
        self.assertIn("/runtime/preflight", doc)
        self.assertIn("/runtime/release-readiness", doc)
        self.assertIn("client monitoring XLSX", doc)
        self.assertIn("operator monitoring XLSX", doc)
        self.assertIn("docker compose port app 8000", doc)
        self.assertIn("`http://localhost:8000` may work as a fallback", doc)
        self.assertNotIn("controlled experimental local demo dashboard", doc)
        self.assertNotIn("Do not describe it as canonical", doc)
