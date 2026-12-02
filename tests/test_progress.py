"""Long commands show what they are doing (the rebuild ran silently for an hour)."""

import io

from pos_coordinator.progress import Progress


class Tty(io.StringIO):
    def isatty(self):
        return True


def test_a_terminal_gets_one_line_rewritten_in_place():
    out = Tty()
    p = Progress(stream=out, interval_s=0)
    p.step("Deriving 1,000 stored pages again")
    p.update(250, 1000, "pages")
    p.update(500, 1000, "pages")
    p.step_done()
    text = out.getvalue()
    assert text.startswith("\r\033[K==> Deriving 1,000 stored pages again\n")
    assert "[ 25%] pages 250 of 1,000" in text and "[ 50%] pages 500 of 1,000" in text
    assert "\r\033[K[ 50%]" in text  # the same line, rewritten
    assert "left" in text or "/s" in text


def test_a_log_gets_plain_lines_and_not_too_many():
    out = io.StringIO()
    p = Progress(stream=out)  # no terminal: every 30 s
    p.step("Deleting offer")
    for i in range(1000):
        p.update(i, 1000, "pages")
    assert out.getvalue().count("\n") == 2  # the step, and one update (the first)
    assert "\r" not in out.getvalue()
