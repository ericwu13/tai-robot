"""A Tk root left behind by one test is freed on the main thread, before the
next test starts (``pytest_runtest_protocol`` in conftest.py).

If another thread's garbage collection frees it instead, every image and
variable stalls that thread for about a second ("main thread is not in main
loop"), and freeing the interpreter itself aborts the process
("Tcl_AsyncDelete: async handler deleted by the wrong thread").

The two tests run in file order: the first leaves a root, the second looks.
"""

from __future__ import annotations

import gc
import threading
import weakref

import pytest

_left: list[bool] = []
_freed_on: list[threading.Thread] = []


@pytest.fixture(scope="module", autouse=True)
def _no_automatic_gc():
    """Only an explicit collect may free the root, so the result is not luck."""
    gc.disable()
    yield
    gc.enable()


@pytest.fixture
def leftover_root():
    tk = pytest.importorskip("tkinter")
    root = tk.Tcl()  # no display needed, so this also runs on CI
    root.var = tk.StringVar(master=root)
    root.cycle = root  # like root._tairobot_images.root (src/ui/theme.py)
    weakref.finalize(
        root, lambda: _freed_on.append(threading.current_thread()))
    _left.append(True)
    return root


def test_leaves_a_root_in_a_reference_cycle(leftover_root):
    assert _freed_on == []


def test_the_root_was_freed_on_the_main_thread():
    if not _left:
        pytest.skip("runs together with the test above")
    assert _freed_on == [threading.main_thread()]
