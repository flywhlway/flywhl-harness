"""集成终端的开关：启动参数矩阵、/api/info 里的能力说明，以及“只给人用”——agent 没有任何工具能碰终端。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from flywhl_harness.server.exposure import serve_refusal, terminal_policy

from .conftest import make_harness

TOKEN = "t" * 16


@pytest.mark.parametrize(("kw", "enabled", "needle"), [
    ({}, True, ""),
    ({"terminal": True}, True, ""),
    ({"expose": True}, False, "--terminal"),
    ({"expose": True, "terminal": True}, True, ""),
    ({"no_token": True}, False, "--no-token"),
    ({"available": False}, False, "flywhl-harness[ide]"),
    ({"available": False, "terminal": True}, False, "flywhl-harness[ide]"),
])
def test_policy_matrix(kw, enabled, needle):
    p = terminal_policy(**{"expose": False, "no_token": False, "terminal": False, "available": True, **kw})
    assert p.enabled is enabled
    assert needle in p.reason
    assert bool(p.warning) == (enabled and kw.get("expose", False)), "对网络开放终端时要打印提醒"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_no_token_with_terminal_refuses_to_start(host):
    why = serve_refusal(host, expose=False, no_token=True, token=None, allow_hosts=[], terminal=True)
    assert why and "--no-token" in why and "--terminal" in why


@pytest.fixture
def serve(monkeypatch, ws):
    """运行 ``flywhl serve ...``，返回 (退出码, app)。被拒绝时 app 是 None。"""
    import uvicorn

    from flywhl_harness.cli import main

    def run(*argv: str):
        built = []

        async def fake_serve(self):
            built.append(self.config)

        monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
        with pytest.raises(SystemExit) as e:
            main(["serve", "--provider", "mock", "-w", str(ws), *argv])
        return e.value.code, (built[0] if built else None)

    return run


def terminal_info(cfg) -> dict:
    headers = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {TOKEN}"}
    return TestClient(cfg.app).get("/api/info", headers=headers).json()["capabilities"]["terminal"]


def test_cli_no_token_and_terminal_exit_2(serve, capsys):
    code, cfg = serve("--no-token", "--terminal")
    assert code == 2 and cfg is None
    assert "--terminal" in capsys.readouterr().err


def test_cli_default_loopback_has_terminal(serve):
    code, cfg = serve("--token", TOKEN)
    assert code == 0 and cfg.app.state.terminals is not None
    assert terminal_info(cfg) == {"enabled": True}
    assert cfg.ws_max_size == 1024 * 1024 and cfg.ws_ping_interval == 20 and cfg.ws_ping_timeout == 20
    assert cfg.ws in ("websockets-sansio", "websockets")


def test_cli_expose_turns_terminal_off_unless_asked(serve, capsys):
    code, cfg = serve("--host", "0.0.0.0", "--expose", "--token", TOKEN)
    assert code == 0 and cfg.app.state.terminals is None
    info = terminal_info(cfg)
    assert info["enabled"] is False and "--terminal" in info["reason"]
    code, cfg = serve("--host", "0.0.0.0", "--expose", "--token", TOKEN, "--terminal")
    assert code == 0 and cfg.app.state.terminals is not None
    assert "任意命令" in capsys.readouterr().out


def test_cli_no_token_alone_has_no_terminal(serve):
    code, cfg = serve("--no-token", "--sandbox", "macos")   # 沙箱里的命令连不到端口，--no-token 才放行
    assert code == 0 and cfg.app.state.terminals is None
    headers = {"Host": "127.0.0.1:8765"}
    info = TestClient(cfg.app).get("/api/info", headers=headers).json()["capabilities"]["terminal"]
    assert info["enabled"] is False and "--no-token" in info["reason"]


def test_cli_missing_websocket_dependency(serve, monkeypatch, capsys):
    import flywhl_harness.server.exposure as exposure

    monkeypatch.setattr(exposure, "terminal_available", lambda: False)
    code, cfg = serve("--token", TOKEN, "--terminal")
    assert code == 0 and cfg.app.state.terminals is None
    assert "flywhl-harness[ide]" in terminal_info(cfg)["reason"]
    assert "没有打开" in capsys.readouterr().out


def test_terminal_routes_are_absent_when_disabled(serve):
    code, cfg = serve("--host", "0.0.0.0", "--expose", "--token", TOKEN)
    headers = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {TOKEN}"}
    from flywhl_harness.runtime.projects import project_id

    pid = project_id(cfg.app.state.projects.default.workspace_root)
    assert TestClient(cfg.app).post(f"/api/p/{pid}/terms", json={}, headers=headers).status_code in (404, 405)


# ---------------------------------------------------------------------- 只给人用
def test_no_agent_tool_can_reach_the_terminal(ws: Path):
    """终端是人自己的宿主 shell：工具注册表里没有它，工具代码也不引用它。agent 跑命令只能走 bash 工具（有审批和沙箱）。"""
    import flywhl_harness
    from flywhl_harness.config import HarnessConfig
    from flywhl_harness.runtime.manager import Harness

    h = make_harness(ws, ["好"])
    full = Harness(HarnessConfig(provider="mock", workspace=str(ws)))
    for reg in (h.tools, full.tools):
        names = [n.lower() for n in reg.names()]
        assert not [n for n in names if "term" in n or "pty" in n], names
    pkg = Path(flywhl_harness.__file__).parent
    users = sorted(str(p.relative_to(pkg)) for p in pkg.rglob("*.py")
                   if "runtime.terminal" in p.read_text(encoding="utf-8") or "TerminalManager" in p.read_text(encoding="utf-8"))
    assert users == ["cli.py", "runtime/terminal.py", "server/app.py", "server/routes_terminal.py"], users
