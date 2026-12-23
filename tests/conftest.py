import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests/fakes"), str(ROOT / "benchmarks"), str(ROOT / "tests/integration")]
import dev_stack  # noqa: E402

sys.path[:0] = [str(ROOT / p) for p in dev_stack.PATHS]
_rows = []


def pytest_runtest_logreport(report):
    if report.when == "call" or report.outcome in ("skipped", "failed"):
        _rows.append({"id": report.nodeid, "outcome": report.outcome, "seconds": round(report.duration, 3), "accept": getattr(report, "accept", []), "why": str(report.longrepr)[-300:] if report.outcome == "skipped" else None})




import pytest  # noqa: E402


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):  # noqa: F811
    r = (yield).get_result()
    r.accept = sorted({n for m in item.iter_markers("a") for n in m.args})


def pytest_sessionfinish(session):
    """추적표가 쓰는 실제 결과 파일. HCM_TEST_LOG 를 주면 저장한다."""
    p = os.environ.get("HCM_TEST_LOG")
    if p:
        import platform
        import time
        pathlib.Path(p).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(p).write_text(json.dumps({"finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "python": platform.python_version(), "arch": platform.machine(), "tests": _rows}, ensure_ascii=False, indent=1))
