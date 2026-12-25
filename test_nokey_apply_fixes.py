"""Regression tests for no-API-key apply fallbacks (location + resume upload)."""
from unittest.mock import MagicMock

import bot_optimizer as bo


class _FillLoc:
    def __init__(self, value="", events=None):
        self._value = value
        self.events = events if events is not None else []
        self._marked = False

    def count(self):
        return 1

    def is_visible(self, timeout=0):
        return True

    def is_disabled(self):
        return False

    def click(self, delay=0):
        pass

    def fill(self, v):
        self._value = v
        self.events.append(("fill", v))

    def get_attribute(self, k):
        return "1" if k == "data-myjob-prefilled" and self._marked else None

    def evaluate(self, js, arg=None):
        self._marked = True
        return None


class _FileInput:
    def __init__(self, meta):
        self.meta = meta

    def evaluate(self, js, arg=None):
        return self.meta


class _FileLocator:
    def __init__(self, metas):
        self.metas = metas

    def count(self):
        return len(self.metas)

    def nth(self, i):
        return _FileInput(self.metas[i])


class _Scope:
    def __init__(self, metas):
        self.metas = metas

    def locator(self, sel):
        return _FileLocator(self.metas)


class _Page:
    def __init__(self, metas, frames=()):
        self._scope = _Scope(metas)
        self.main_frame = self
        self.frames = list(frames)

    def locator(self, sel):
        return self._scope.locator(sel)


class TestLocationFallback:
    def test_location_map_uses_profile_not_hardcoded_bengaluru(self):
        loc_fields = [f for f in bo.STANDARD_FIELD_MAP if f.get("profile_key") == "location"]
        assert loc_fields, "location mapping must exist"
        assert not any(f.get("static_value") for f in loc_fields)
        assert not any("Bengaluru" in str(f) for f in loc_fields)

    def test_regex_fallback_fills_profile_location(self, monkeypatch):
        monkeypatch.setattr(bo.time, "sleep", lambda *_: None)
        monkeypatch.setattr(bo, "STANDARD_FIELD_MAP", [{"selectors": ["#location"], "profile_key": "location"}])
        loc = _FillLoc()
        page = MagicMock()
        page.frames = []
        page.locator.return_value.first = loc

        filled = bo.apply_regex_fallback(page, {"full_name": "Manoj", "location": "Chennai, Tamil Nadu"})
        assert filled == [("#location", "Chennai, Tamil Nadu")]
        assert loc._value == "Chennai, Tamil Nadu"

    def test_regex_fallback_location_falls_back_to_city_state(self, monkeypatch):
        monkeypatch.setattr(bo.time, "sleep", lambda *_: None)
        monkeypatch.setattr(bo, "STANDARD_FIELD_MAP", [{"selectors": ["#location"], "profile_key": "location"}])
        loc = _FillLoc()
        page = MagicMock()
        page.frames = []
        page.locator.return_value.first = loc

        filled = bo.apply_regex_fallback(page, {"full_name": "Manoj", "city": "Chennai", "state": "Tamil Nadu"})
        assert filled == [("#location", "Chennai, Tamil Nadu")]


class TestResumeFileDetection:
    def test_prefers_resume_over_cover_letter(self):
        page = _Page([
            {"name": "cover_letter", "id": "", "accept": ".pdf", "aria": "", "label": "Cover Letter"},
            {"name": "resume", "id": "resume", "accept": ".pdf,.doc", "aria": "", "label": "Resume"},
        ])
        fields = bo.detect_resume_file_fields(page)
        assert fields == [{"selector": "#resume", "file_type": "Resume"}]

    def test_detects_resume_inside_child_frame(self):
        child = _Scope([{"name": "cv_file", "id": "", "accept": ".pdf", "aria": "", "label": "Upload CV"}])
        page = _Page([], frames=[child])
        fields = bo.detect_resume_file_fields(page)
        assert fields == [{"selector": 'input[type="file"][name="cv_file"]', "file_type": "Resume"}]

    def test_returns_empty_when_only_cover_letter_or_no_file_input(self):
        page = _Page([{"name": "cover_letter", "id": "", "accept": "", "aria": "", "label": "Cover Letter"}])
        assert bo.detect_resume_file_fields(page) == []
        assert bo.detect_resume_file_fields(_Page([])) == []


class TestRagProfileConsistency:
    def test_profile_values_override_stale_qa_memory(self, monkeypatch):
        monkeypatch.setattr(bo.time, "sleep", lambda *_: None)
        values = {}
        locs = {}

        def make_loc(sel):
            class _Loc:
                def __init__(self):
                    self._marked = False
                def count(self): return 1
                def is_visible(self, timeout=0): return True
                def is_disabled(self): return False
                def click(self, delay=0): pass
                def fill(self, v): values[sel] = v
                def get_attribute(self, k): return "1" if self._marked else None
                def evaluate(self, js, arg=None):
                    if arg is not None:
                        values[sel] = arg
                    self._marked = True
            return _Loc()

        items = [
            {"question": "What is your expected CTC?", "selector": "#exp_ctc", "tag": "input", "type": "text"},
            {"question": "Aggregate CGPA / Percentage", "selector": "#cgpa", "tag": "input", "type": "text"},
            {"question": "Highest Education Qualification", "selector": "#degree", "tag": "input", "type": "text"},
            {"question": "Year of graduation", "selector": "#grad", "tag": "input", "type": "text"},
        ]
        page = MagicMock()
        page.frames = []
        page.evaluate.return_value = items

        def _locator(sel):
            loc = locs.setdefault(sel, make_loc(sel))
            return type("FirstWrap", (), {"first": loc})()

        page.locator.side_effect = _locator

        qa = {
            "What are your salary expectations?": "30000",
            "Expected CTC / Expected Salary": "4.5 LPA",
            "Aggregate CGPA / Percentage": "8.2 CGPA",
            "What is your highest level of education?": "Bachelor's Degree in Information Technology",
            "Year of graduation / Passing out batch": "2025",
        }
        prof = {
            "expected_salary": "₹5.5 - 7.0 LPA",
            "cgpa": "8.6 CGPA",
            "degree": "B.E. Computer Science & Engineering",
            "batch": "2025 Batch",
        }
        filled = bo.apply_rag_memory_fallback(page, qa, prof)
        got = dict(filled)
        assert got["#exp_ctc"] == "₹5.5 - 7.0 LPA"
        assert got["#cgpa"] == "8.6 CGPA"
        assert got["#degree"] == "B.E. Computer Science & Engineering"
        assert got["#grad"] == "2025"


class TestBackgroundWorkerIsolation:
    def test_skip_env_flag_prevents_worker_threads(self, monkeypatch):
        import main as m
        monkeypatch.setattr(m, "_BG_WORKERS_STARTED", False)
        monkeypatch.setenv("MYJOB_SKIP_BG_WORKERS", "1")
        started = []
        monkeypatch.setattr(m.threading, "Thread", lambda *a, **kw: started.append(kw) or MagicMock())
        m._start_background_workers()
        assert started == []

    def test_cloud_runner_scopes_skip_env_to_main_import(self, monkeypatch):
        import os
        import main as m
        import cloud_runner
        monkeypatch.delenv("MYJOB_SKIP_BG_WORKERS", raising=False)
        # main already imported in test process; flag must still be restored
        res = cloud_runner._import_main_module()
        assert res is m
        assert os.getenv("MYJOB_SKIP_BG_WORKERS") is None

