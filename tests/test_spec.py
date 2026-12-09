"""Deployment spec parsing and validation (no database or processes needed)."""
import sys

import pytest

from app.spec import SpecError, default_spec, load_spec, parse_spec


def test_minimal_spec_gets_safe_defaults():
    s = parse_spec('command: "python server.py --port {port}"')
    assert s.command == ["python", "server.py", "--port", "{port}"]   # string is shell-split
    assert s.replicas == 3
    assert s.health.path == "/health"
    assert [p.path for p in s.smoke_probes()] == ["/health"]          # health doubles as smoke


def test_placeholders_are_filled_per_replica():
    s = parse_spec('command: ["{python}", "app.py", "--port={port}"]')
    assert s.argv(9301) == [sys.executable, "app.py", "--port=9301"]


def test_env_values_are_coerced_to_strings():
    s = parse_spec("command: [x]\nenv: {WORKERS: 4, DEBUG: false, EMPTY: null}")
    assert s.env == {"WORKERS": "4", "DEBUG": "False", "EMPTY": ""}


@pytest.mark.parametrize("text, needle", [
    ("replicas: 2", "command"),                                   # command is required
    ("command: []", "command"),
    ("command: [x]\nreplicas: 0", "replicas"),
    ("command: [x]\nreplicas: 500", "replicas"),
    ("command: [x]\nhealth: {path: 'http://evil/'}", "path"),     # must be a path, not a URL
    ("command: [x]\nsmoke: [{path: /, expect_status: 42}]", "expect_status"),
    ("- just\n- a list", "mapping"),
    ("command: [x\n", "YAML"),
])
def test_invalid_specs_give_readable_errors(text, needle):
    with pytest.raises(SpecError) as e:
        parse_spec(text, "deploy.yaml")
    assert needle in str(e.value)
    assert str(e.value).startswith("deploy.yaml")


def test_load_spec_resolves_cwd_relative_to_the_file(tmp_path):
    (tmp_path / "svc").mkdir()
    f = tmp_path / "deploy.yaml"
    f.write_text("command: [x]\ncwd: svc\n")
    assert load_spec(f).cwd == str((tmp_path / "svc").resolve())
    f.write_text("command: [x]\n")
    assert load_spec(f).cwd == str(tmp_path.resolve())


def test_missing_spec_file_is_a_spec_error(tmp_path):
    with pytest.raises(SpecError, match="cannot read"):
        load_spec(tmp_path / "nope.yaml")


def test_example_spec_in_repo_is_valid():
    s = load_spec("examples/hello/deploy.yaml")
    assert s.name == "hello" and s.replicas == 2
    assert default_spec().smoke_probes()[0].path == "/work"
