"""Decision logic with faked AWS and Docker. Run: uv run --with pytest --with boto3 pytest"""
import importlib.util
import os
import sys
from argparse import Namespace
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import NoCredentialsError

sys.dont_write_bytecode = True
loader = SourceFileLoader("autovpn", str(Path(__file__).parent.parent / "autovpn"))
av = importlib.util.module_from_spec(importlib.util.spec_from_loader("autovpn", loader))
loader.exec_module(av)


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """No test may touch real files, AWS or Docker."""
    monkeypatch.setattr(av, "ROOT", tmp_path)
    monkeypatch.setattr(av, "ENDPOINTS", tmp_path / "endpoints")
    monkeypatch.setattr(av, "STATE_FILE", tmp_path / ".state.json")
    monkeypatch.setattr(av, "DOCKER_CONFIG", tmp_path / "custom" / "default.ovpn")
    monkeypatch.setattr(av, "check_aws", lambda session: None)
    monkeypatch.setattr(av, "check_docker", lambda: None)
    monkeypatch.setattr(av, "docker_running", lambda: True)
    monkeypatch.setattr(av, "new_session", MagicMock())
    monkeypatch.setattr(av.subprocess, "run", MagicMock(side_effect=AssertionError("real subprocess")))
    monkeypatch.setattr(av.webbrowser, "open", MagicMock())
    monkeypatch.setattr(av.time, "sleep", lambda s: None)


def instance(id="i-1", ip="1.1.1.1"):
    return {"InstanceId": id, "PublicIpAddress": ip, "KeyName": "k", "InstanceType": "t4g.micro"}


def up_args(**kw):
    return Namespace(**({"region": "eu-north-1", "no_vpn": False, "no_open": True, "yes": False, "user": "ubuntu"} | kw))


def fake_aws(monkeypatch, endpoints, errors=None):
    create = MagicMock(return_value=("i-new", "9.9.9.9", b"new"))
    monkeypatch.setattr(av, "find_endpoints", lambda s: (endpoints, errors or {}))
    monkeypatch.setattr(av, "create_endpoint", create)
    return create


def fake_compose(monkeypatch, code=0, out=""):
    compose = MagicMock(return_value=NS(returncode=code, stdout=out, stderr=""))
    monkeypatch.setattr(av, "compose", compose)
    return compose


def test_reuses_running_endpoint(monkeypatch):
    create = fake_aws(monkeypatch, [("eu-north-1", instance())])
    av.save_endpoint_config("i-1", b"cfg")
    assert av.ensure_endpoint(up_args()) == "1.1.1.1"
    create.assert_not_called()
    assert av.DOCKER_CONFIG.read_bytes() == b"cfg"


def test_reuse_keeps_config_mtime(monkeypatch):
    fake_aws(monkeypatch, [("eu-north-1", instance())])
    av.save_endpoint_config("i-1", b"cfg")
    av.ensure_endpoint(up_args())
    os.utime(av.DOCKER_CONFIG, (1000, 1000))
    av.ensure_endpoint(up_args())
    assert av.DOCKER_CONFIG.stat().st_mtime == 1000


def test_creates_when_other_region_only(monkeypatch, capsys):
    create = fake_aws(monkeypatch, [("us-east-1", instance())])
    assert av.ensure_endpoint(up_args()) == "9.9.9.9"
    create.assert_called_once()
    assert "i-1 in us-east-1 is also running" in capsys.readouterr().out


def test_creates_when_config_is_unavailable(monkeypatch):
    create = fake_aws(monkeypatch, [("eu-north-1", instance())])   # no local .ovpn, no .pem
    av.ensure_endpoint(up_args())
    create.assert_called_once()


def test_region_is_remembered_and_required(monkeypatch):
    fake_aws(monkeypatch, [])
    with pytest.raises(SystemExit):
        av.ensure_endpoint(up_args(region=None))
    av.ensure_endpoint(up_args())
    args = up_args(region=None)
    av.ensure_endpoint(args)
    assert args.region == "eu-north-1"


@pytest.mark.parametrize("vpn,mode,started,recreate", [
    (True, None, 0, False),
    (True, "vpn", 2000, False),
    (True, "vpn", 500, True),      # endpoint config is newer than the container
    (True, "home", 2000, True),
    (False, "vpn", 2000, True),
    (False, "home", 500, False),
])
def test_recreate_only_on_change(monkeypatch, vpn, mode, started, recreate):
    compose = fake_compose(monkeypatch)
    monkeypatch.setattr(av, "stack_info", lambda: (mode, True, started))
    av.DOCKER_CONFIG.parent.mkdir()
    av.DOCKER_CONFIG.write_bytes(b"x")
    os.utime(av.DOCKER_CONFIG, (1000, 1000))
    av.start_stack(vpn)
    call = compose.call_args
    assert call.args[0] == "up" and call.kwargs["vpn"] == vpn
    assert ("--force-recreate" in call.args) == recreate


def test_retries_when_docker_restarts(monkeypatch):
    monkeypatch.setattr(av, "docker_running", MagicMock(side_effect=[False, False, True]))
    compose_up = MagicMock(side_effect=[False, True])
    monkeypatch.setattr(av, "compose_up", compose_up)
    av.start_stack(True)
    assert compose_up.call_count == 2


def test_container_failure_is_not_retried(monkeypatch):
    fake_compose(monkeypatch)
    monkeypatch.setattr(av, "stack_info", lambda: ("vpn", False, 0))
    compose_up = MagicMock(return_value=False)
    monkeypatch.setattr(av, "compose_up", compose_up)
    with pytest.raises(SystemExit):
        av.start_stack(True)
    compose_up.assert_called_once()


def test_abort_does_not_claim_stopped_when_down_fails(monkeypatch, capsys):
    fake_compose(monkeypatch, code=1)
    with pytest.raises(SystemExit):
        av.abort_stack("x", True)
    out = capsys.readouterr().out
    assert "was stopped" not in out and "autovpn up" in out


@pytest.mark.parametrize("ip", ["7.7.7.7", None])
def test_wrong_exit_ip_stops_stack(monkeypatch, ip):
    compose = fake_compose(monkeypatch)
    monkeypatch.setattr(av, "ensure_endpoint", lambda a: "1.1.1.1")
    monkeypatch.setattr(av, "start_stack", lambda vpn: None)
    monkeypatch.setattr(av, "exit_ip", lambda attempts: ip)
    with pytest.raises(SystemExit):
        av.up(up_args())
    compose.assert_called_once_with("--profile", "*", "down")


def test_no_vpn_needs_no_aws(monkeypatch, capsys):
    monkeypatch.setattr(av, "ensure_endpoint", MagicMock(side_effect=AssertionError))
    monkeypatch.setattr(av, "find_endpoints", MagicMock(side_effect=AssertionError))
    monkeypatch.setattr(av, "start_stack", lambda vpn: None)
    monkeypatch.setattr(av, "exit_ip", lambda attempts: "7.7.7.7")
    av.up(up_args(no_vpn=True))
    assert "HOME IP" in capsys.readouterr().out


@pytest.mark.parametrize("answer,terminated", [("", True), ("y", True), ("n", False), (EOFError, True)])
def test_failed_install_offers_termination(monkeypatch, answer, terminated):
    inst = MagicMock(id="i-1")
    session = MagicMock()
    session.resource.return_value.create_instances.return_value = [inst]
    monkeypatch.setattr(av, "ensure_security_group", lambda *a: "sg")
    monkeypatch.setattr(av, "install_openvpn", lambda *a: av.die("install failed"))
    monkeypatch.setattr("builtins.input", MagicMock(side_effect=[answer]))
    av.key_path("k").touch()
    args = up_args(keyname="k", port=1194, ami="ami", instance_type="t4g.micro")
    with pytest.raises(SystemExit):
        av.create_endpoint(args, session, MagicMock())
    assert inst.terminate.called == terminated


def test_down_terminates_all_regions(monkeypatch):
    fake_compose(monkeypatch)
    fake_aws(monkeypatch, [("eu-north-1", instance("i-1")), ("us-east-1", instance("i-2"))])
    terminate = MagicMock()
    monkeypatch.setattr(av, "terminate_ids", terminate)
    av.down(None)
    assert [c.args[1] for c in terminate.call_args_list] == [["i-1"], ["i-2"]]


def test_down_terminates_without_docker_and_reports_region_errors(monkeypatch):
    monkeypatch.setattr(av, "docker_running", lambda: False)
    fake_aws(monkeypatch, [("eu-north-1", instance())], {"us-east-1": Exception("denied")})
    terminate = MagicMock()
    monkeypatch.setattr(av, "terminate_ids", terminate)
    with pytest.raises(SystemExit):
        av.down(None)
    terminate.assert_called_once()


def test_down_without_credentials_still_stops_stack(monkeypatch):
    compose = fake_compose(monkeypatch)
    monkeypatch.setattr(av, "find_endpoints", MagicMock(side_effect=NoCredentialsError()))
    av.down(None)
    compose.assert_called_once()


@pytest.mark.parametrize("argv,old", [(["-S", "-r", "x"], True), (["status"], False)])
def test_old_flags_still_dispatch(monkeypatch, argv, old):
    endpoint_main, overview = MagicMock(), MagicMock()
    monkeypatch.setattr(av, "endpoint_main", endpoint_main)
    monkeypatch.setattr(av, "overview", overview)
    monkeypatch.setattr(sys, "argv", ["autovpn", *argv])
    av.main()
    assert endpoint_main.called == old and overview.called != old
