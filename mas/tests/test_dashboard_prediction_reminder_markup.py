"""The console's decision-ledger reminder: past-due predictions first, and a
past-due counter in the project list (GET /predictions/due-summary).

No JavaScript runtime is available here; like the other dashboard markup
tests, these check the extracted source of the render functions.
"""
import re
import unittest

from tests.test_dashboard_decision_surface_markup import HTML_PATH, _extract_function


class PredictionReminderMarkupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = HTML_PATH.read_text(encoding="utf-8")

    def test_pending_review_lists_past_due_first_by_due_date(self):
        body = _extract_function(self.html, "renderPendingPredictions")
        self.assertIn("const pastDue = pendingOnly.filter(r => r.overdue).concat(expired).sort(byDue);", body)
        self.assertIn("const upcoming = pendingOnly.filter(r => !r.overdue).sort(byDue);", body)
        self.assertIn("const pending = pastDue.concat(upcoming);", body)
        self.assertIn("String(a.due_date || '').localeCompare(String(b.due_date || ''))", body)
        self.assertIn("calib-pred-past-due", body)
        # Expired predictions keep their resolve buttons.
        self.assertIn("pending.map(r =>", body)

    def test_project_list_shows_the_past_due_counter(self):
        self.assertIn('id="projects-due-count"', self.html)
        load = _extract_function(self.html, "loadPredictionDueSummary")
        self.assertIn("apiGet('/predictions/due-summary')", load)
        self.assertIn("state.predictionDue = null", load)  # an error never blocks the list
        projects = _extract_function(self.html, "loadProjects")
        self.assertIn("loadPredictionDueSummary()", projects)
        render = _extract_function(self.html, "renderProjects")
        self.assertIn("renderPredictionDueCount();", render)
        self.assertIn("predictionDueFor(pid)", render)
        self.assertIn("project-pred-due", render)

    def test_reminder_render_paths_escape_and_never_write(self):
        for name in ("renderPredictionDueCount", "predictionDueFor", "loadPredictionDueSummary"):
            body = _extract_function(self.html, name)
            self.assertNotRegex(body, r"apiPost|apiPatch|method:\s*'(POST|PATCH|DELETE)'")
        render = _extract_function(self.html, "renderProjects")
        self.assertRegex(render, r"escapeHtml\(due\.oldest_due_date \|\| ''\)")

    def test_resolving_refreshes_the_counter(self):
        body = _extract_function(self.html, "onPredictionResolve")
        self.assertIn("loadPredictionDueSummary()", body)
        self.assertIn("renderProjects();", body)


if __name__ == "__main__":
    unittest.main()
