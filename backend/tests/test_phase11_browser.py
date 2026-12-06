"""Phase 11 Task 6: browser evidence fails closed on frames, redirects and shutdown."""

from types import SimpleNamespace

from backend import console_agent
from backend.console_agent import _capture_redacted, _visible_child_frame

CONSOLE = "https://play.google.com/console/u/0/developers/123/app/456/app-dashboard"


class FakeLocator:
    def __init__(self, count=0):
        self._count = count

    def count(self):
        return self._count

    def all(self):
        return []

    def inner_text(self, timeout=None):
        return "Dashboard"


class FakeFrame:
    def __init__(self, box=None, broken=False):
        self.box, self.broken = box, broken

    def frame_element(self):
        if self.broken:
            raise RuntimeError("detached")
        return SimpleNamespace(bounding_box=lambda: self.box)


class FakePage:
    def __init__(self, urls, frames=()):
        self._urls = list(urls)
        self.main_frame = object()
        self.frames = [self.main_frame, *frames]
        self.screenshots = 0

    @property
    def url(self):
        return self._urls[0] if len(self._urls) == 1 else self._urls.pop(0)

    def title(self):
        return "Play Console"

    def locator(self, selector):
        return FakeLocator()

    def get_by_text(self, pattern):
        return FakeLocator()

    def screenshot(self, **kwargs):
        self.screenshots += 1
        raise AssertionError("a screenshot must not be taken")


def test_visible_embedded_frames_withhold_screenshots():
    assert _visible_child_frame(FakePage([CONSOLE])) is False
    assert _visible_child_frame(FakePage([CONSOLE], [FakeFrame({"width": 0, "height": 0})])) is False
    assert _visible_child_frame(FakePage([CONSOLE], [FakeFrame({"width": 300, "height": 200})])) is True
    assert _visible_child_frame(FakePage([CONSOLE], [FakeFrame(broken=True)])) is True
    page = FakePage([CONSOLE], [FakeFrame({"width": 400, "height": 400})])
    snapshot, path, digest = _capture_redacted(page, SimpleNamespace(id="s"), None)
    assert path is None and digest is None and page.screenshots == 0
    assert snapshot["screenshot_withheld_reason"] == "embedded_frame_present"


def test_redirect_to_sign_in_during_inspection_keeps_nothing():
    page = FakePage([CONSOLE, "https://accounts.google.com/signin"])
    snapshot, path, _ = _capture_redacted(page, SimpleNamespace(id="s"), None)
    assert path is None and page.screenshots == 0
    assert snapshot["visible_text"].startswith("[withheld")


def test_authentication_pages_are_never_captured():
    for url in ("https://accounts.google.com/v3/signin", "https://play.google.com/store"):
        page = FakePage([url])
        snapshot, path, _ = _capture_redacted(page, SimpleNamespace(id="s"), None)
        assert path is None and page.screenshots == 0
        assert snapshot["screenshot_withheld_reason"]


def test_stop_all_closes_every_session_even_if_one_fails():
    runtime = console_agent.PlaywrightRuntime.__new__(console_agent.PlaywrightRuntime)
    runtime._lock = __import__("threading").Lock()
    closed = []

    class Context:
        def __init__(self, name, fail):
            self.name, self.fail = name, fail

        def close(self):
            closed.append(self.name)
            if self.fail:
                raise RuntimeError("browser crashed")

    stopper = SimpleNamespace(stop=lambda: None)
    runtime._handles = {
        "a": (stopper, Context("a", True), None),
        "b": (stopper, Context("b", False), None),
    }
    runtime.stop_all()
    assert sorted(closed) == ["a", "b"] and runtime._handles == {}
