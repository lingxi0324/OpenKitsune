"""Tests for bash_start missing-command hint."""

from openkitsune.tools.handlers.process import ProcessHandler


def _msg(params):
    return ProcessHandler(None)._missing_command(params)  # type: ignore[arg-type]


class TestBashStartParamHint:
    def test_no_params_hints_usage(self):
        msg = _msg({})
        assert "❌ bash_start 缺少必要参数 'command'" in msg
        assert "Usage: bash_start(command=" in msg
        assert "You passed keys: []" in msg
        assert "常见误传字段" in msg

    def test_alias_script_detected(self):
        msg = _msg({"script": "ls -la"})
        assert "script" in msg

    def test_alias_cmd_detected(self):
        msg = _msg({"cmd": "pwd"})
        assert "cmd" in msg

    def test_alias_bash_detected(self):
        msg = _msg({"bash": "echo"})
        assert "bash" in msg

    def test_unknown_keys_listed(self):
        msg = _msg({"foo": "bar", "baz": "qux"})
        assert "foo" in msg
        assert "baz" in msg

    def test_non_dict_safe(self):
        msg = _msg(None)  # type: ignore[arg-type]
        assert "❌ bash_start 缺少必要参数" in msg
