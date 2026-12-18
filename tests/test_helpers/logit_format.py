"""logit fills `%s`-style placeholders when it is unambiguous (Maestro #7533).

A call such as `logger.warning("failed on file %s: %s", pk, err)` used to be
written with the placeholders still in it and each value on its own line.
Pure unit tests on `Logger._build_log` and `Logger.exception`; no patches.
"""

from testit import helpers as th

TESTIT_TIER = "bug"


def _build(*args):
    from mojo.helpers.logit import Logger

    return Logger("logit_format", None, None)._build_log(*args)


class _Exploding:
    def __str__(self):
        raise RuntimeError("str failed")

    __repr__ = __str__


@th.unit_test("a. a %s template with matching values is one line")
def test_two_placeholders(opts):
    rendered = _build("failed on file %s: %s", 7, "boom")
    assert rendered == "failed on file 7: boom", f"expected one rendered line, got {rendered!r}"


@th.unit_test("b. the fileman clean-up warning reads as one line")
def test_fileman_case(opts):
    rendered = _build("cleanup_expired_files: %d files failed and were kept", 1)
    assert rendered == "cleanup_expired_files: 1 files failed and were kept", (
        f"expected the count in place, got {rendered!r}")


@th.unit_test("c. a label followed by values is still joined line by line")
def test_label_join_unchanged(opts):
    rendered = _build("label", 5, "x")
    assert rendered == "label\n5\nx", f"a label without placeholders must keep today's join, got {rendered!r}"


@th.unit_test("d. a literal percent sign is not treated as a placeholder")
def test_literal_percent(opts):
    for template in ("100% sure", "50%"):
        rendered = _build(template, 5)
        assert rendered == f"{template}\n5", f"{template!r} must keep today's join, got {rendered!r}"


@th.unit_test("e. a count mismatch keeps the join; %% becomes %")
def test_count_mismatch_and_escaped_percent(opts):
    rendered = _build("%s and %s", 1)
    assert rendered == "%s and %s\n1", f"a count mismatch must keep today's join, got {rendered!r}"
    rendered = _build("%d%% done", 5)
    assert rendered == "5% done", f"%% must render as one percent sign, got {rendered!r}"


@th.unit_test("f. a dict value keeps its pretty-printed form")
def test_dict_value_unchanged(opts):
    from mojo.helpers.logit import PrettyLogger

    rendered = _build("data %s", {"a": 1})
    expected = "data %s\n\n" + PrettyLogger.pretty_format({"a": 1})
    assert rendered == expected, f"a dict must stay pretty-printed, got {rendered!r}"


@th.unit_test("g. a value that cannot be formatted falls back, without raising")
def test_format_errors_fall_back(opts):
    from mojo.helpers.logit import _render_message

    args = ("value %s", _Exploding())
    assert _render_message(args) is args, "a raising __str__ must return the args unchanged"
    rendered = _build("count %d", "seven")
    assert rendered == "count %d\nseven", f"%d given a str must keep today's join, got {rendered!r}"


@th.unit_test("h. the rendered line is still escaped and capped")
def test_rendered_line_escaped_and_capped(opts):
    from mojo.helpers.logit import MAX_LOG_RECORD_BYTES

    rendered = _build("user said %s", "hi\x1b[31mred")
    assert "\x1b" not in rendered and "\\x1b[31mred" in rendered, (
        f"terminal controls in a value must be escaped, got {rendered!r}")
    rendered = _build("blob %s", "x" * (MAX_LOG_RECORD_BYTES * 2))
    assert len(rendered.encode("utf-8")) <= MAX_LOG_RECORD_BYTES, "the rendered line must stay within the cap"
    assert "more bytes" in rendered or "output truncated" in rendered, (
        f"clipping must be visible, got tail {rendered[-80:]!r}")


@th.unit_test("i. exception() puts the trace first and renders the caller's message")
def test_exception_renders_after_trace(opts):
    import tempfile
    from pathlib import Path
    from uuid import uuid4
    from mojo.helpers import logit

    with tempfile.TemporaryDirectory() as tmpdir:
        name = f"test_logit_format_{uuid4().hex}"
        logger = logit.get_logger(name, str(Path(tmpdir) / "format.log"))
        logger.logger.propagate = False
        try:
            try:
                raise ValueError("bad value 100% and %s")
            except ValueError:
                err = logger.exception("failed on file %s: %s", 7, "boom")
            for handler in logger.logger.handlers:
                handler.flush()
            text = (Path(tmpdir) / "format.log").read_text()
        finally:
            for handler in list(logger.logger.handlers):
                handler.close()
                logger.logger.removeHandler(handler)
            if logit.LOG_MANAGER is not None:
                logit.LOG_MANAGER.loggers.pop(name, None)
    assert err and err["message"] == "bad value 100% and %s", f"the error dict must be returned, got {err!r}"
    assert "failed on file 7: boom" in text, f"the caller's message must be rendered, got {text[-400:]!r}"
    assert text.index("bad value 100% and %s") < text.index("failed on file 7: boom"), (
        "the trace must come first and must not be used as the template")
