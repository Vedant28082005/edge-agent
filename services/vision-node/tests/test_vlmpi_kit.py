"""deploy/vlmpi kit: shell syntax, LF endings, re-run safety, and the pre-copy `bash -n` gate in tools/vlmpi-deploy.ps1."""
import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
KIT = ROOT / "deploy" / "vlmpi"
PS1 = ROOT / "tools" / "vlmpi-deploy.ps1"
GIT_BASH = Path(r"C:\Program Files\Git\bin\bash.exe")


def bash():
    return str(GIT_BASH) if GIT_BASH.exists() else shutil.which("bash")


def powershell():
    return shutil.which("powershell") or shutil.which("pwsh")


needs_bash = pytest.mark.skipif(bash() is None, reason="bash not available")
needs_ps = pytest.mark.skipif(powershell() is None or not GIT_BASH.exists(),
                              reason="needs Windows PowerShell and Git bash")


def bash_n(path):
    return subprocess.run([bash(), "-n", str(path)], capture_output=True, text=True)


@needs_bash
def test_every_kit_script_passes_bash_n():
    scripts = sorted(KIT.glob("*.sh"))
    assert scripts
    for s in scripts:
        r = bash_n(s)
        assert r.returncode == 0, f"{s.name}: {r.stderr}"


@needs_bash
def test_bash_n_catches_the_original_bug(tmp_path):
    """An apostrophe inside ${VAR:?word} opens a quote that never closes."""
    bad = tmp_path / "bad.sh"
    bad.write_bytes(b'#!/usr/bin/env bash\nBIND="${1:?usage: x <this node\'s ip>}"\necho ok\n')
    r = bash_n(bad)
    assert r.returncode != 0 and "unexpected EOF" in r.stderr


def test_kit_files_are_lf_only_and_the_installer_is_ascii():
    for p in KIT.iterdir():
        assert b"\r" not in p.read_bytes(), f"{p.name} has CR"
    assert all(b < 128 for b in (KIT / "install.sh").read_bytes())


def test_gitattributes_forces_lf():
    ga = (ROOT / ".gitattributes").read_text()
    assert "*.sh text eol=lf" in ga and "deploy/vlmpi/* text eol=lf" in ga


def test_install_sh_never_starts_services_or_writes_the_verifier():
    text = (KIT / "install.sh").read_text()
    assert "set -euo pipefail" in text
    for line in text.splitlines():
        code = line.split("#")[0]
        if code.lstrip().startswith("echo"):
            continue
        assert not re.search(r"systemctl.*(start|enable|restart)|sudo ", code), line
        assert not re.search(r">\s*\S*agent\.sha256", code), line


LLAMA_ENV = "VLM_BIN=/usr/bin/env\nVLM_CTX=999\n"
WHISPER_ENV = "WHISPER_BIN=/usr/bin/env\nWHISPER_PORT=8082\n"


def exec_first_words(unit: Path) -> list:
    return [ln.split("=", 1)[1].split()[0] for ln in unit.read_text().splitlines() if ln.startswith("ExecStart=")]


def write_stub(path: Path, text: str) -> None:
    """An executable stand-in on PATH. Git Bash on Windows runs it anyway; Linux needs the mode bit."""
    path.write_text(text, newline="\n")
    path.chmod(0o755)


def add_other_sources(stage: Path) -> None:
    """The presence node, the node engine and the schemas the installer also copies (stubs are enough here)."""
    for d in (stage / "services" / "presence-node" / "presence", stage / "tools" / "sim-esp32" / "simesp32"):
        d.mkdir(parents=True)
        (d / "__init__.py").write_text("")
    (stage / "contracts").mkdir(parents=True, exist_ok=True)
    for name in ("announce", "state", "ack"):
        (stage / "contracts" / f"{name}.schema.json").write_text("{}")


PYTHON3_STUB = """#!/bin/bash
# `python3 -c ...` succeeds; `python3 -m venv DIR` makes DIR/bin/python, which accepts pip and the stdin self-check.
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  mkdir -p "$3/bin"
  cat > "$3/bin/python" <<'EOS'
#!/bin/bash
if [ "$1" = "-" ]; then cat > /dev/null; echo "config + contract OK: stub"; fi
exit 0
EOS
  chmod +x "$3/bin/python"
fi
exit 0
"""


@needs_bash
def test_install_sh_rerun_keeps_secrets_and_config_and_starts_nothing(tmp_path):
    """Run the real script twice in a fake HOME with stubbed python3/systemctl (no network, no root)."""
    home = tmp_path / "home"
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    log = tmp_path / "systemctl.log"
    write_stub(stubs / "systemctl", '#!/bin/bash\necho "$@" >> "%s"\n' % log.as_posix())
    write_stub(stubs / "python3", PYTHON3_STUB)
    stage = tmp_path / "stage"
    shutil.copytree(KIT, stage / "deploy" / "vlmpi")
    pkg = stage / "services" / "vision-node" / "vision_node"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (stage / "contracts" / "openapi").mkdir(parents=True)
    (stage / "contracts" / "openapi" / "vision-node-internal.yaml").write_text("openapi: 3.1.0\n")
    add_other_sources(stage)
    base = home / "edge-vision"
    (base / "secrets" / "verifiers").mkdir(parents=True)
    (base / "config").mkdir()
    (base / "secrets" / "verifiers" / "agent.sha256").write_text("a" * 64)
    (base / "config" / "vision-node.json").write_text('{"keep": "me"}')
    (base / "config" / "llama.env").write_text(LLAMA_ENV)
    (base / "config" / "whisper.env").write_text(WHISPER_ENV)
    script = (stage / "deploy" / "vlmpi" / "install.sh").as_posix()
    # the stubs are bash scripts: run them through bash by putting a tiny wrapper dir first on PATH
    run_env = {"HOME": str(home), "PATH": f"{stubs.as_posix()}:/usr/bin:/bin", "SystemRoot": r"C:\Windows"}

    def run():
        return subprocess.run([bash(), script, "100.64.0.9"], capture_output=True, text=True, env=run_env, timeout=90)

    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    secret = (base / "secrets" / "presence.secret").read_bytes()
    verifier = (base / "secrets" / "verifiers" / "presence.sha256").read_text()
    assert len(secret) >= 40 and b"\n" not in secret and verifier == hashlib.sha256(secret).hexdigest()
    assert secret.decode() not in first.stdout + first.stderr                       # never printed
    presence_cfg = (base / "config" / "presence.json").read_text()
    assert "REPLACE_WITH_BROKER_ADDRESS" in presence_cfg and "100.64.0.9:8300" in presence_cfg
    (base / "config" / "presence.json").write_text('{"edited": true}')
    second = run()                                    # again, as after a partial run
    assert second.returncode == 0, second.stdout + second.stderr
    assert (base / "secrets" / "verifiers" / "agent.sha256").read_text() == "a" * 64
    assert (base / "config" / "vision-node.json").read_text() == '{"keep": "me"}'
    assert (base / "config" / "llama.env").read_text() == LLAMA_ENV
    assert (base / "config" / "whisper.env").read_text() == WHISPER_ENV
    whisper_unit = (home / ".config" / "systemd" / "user" / "whisper-vision.service").read_text()
    assert exec_first_words(home / ".config" / "systemd" / "user" / "whisper-vision.service") == ["/usr/bin/env"]
    assert "Environment=LD_LIBRARY_PATH=/usr/bin\n" in whisper_unit and "--host 127.0.0.1" in whisper_unit
    assert (base / "secrets" / "presence.secret").read_bytes() == secret                    # not rotated by a re-run
    assert (base / "config" / "presence.json").read_text() == '{"edited": true}'
    assert (home / ".config" / "systemd" / "user" / "vision-presence.service").is_file()
    units = home / ".config" / "systemd" / "user"
    assert exec_first_words(units / "llama-vision.service") == ["/usr/bin/env"]   # rendered: literal, absolute
    assert "100.64.0.9" in (base / "config" / "vision-node.json.new").read_text()
    assert (home / ".config" / "systemd" / "user" / "vision-node.service").is_file()
    calls = [c.strip() for c in log.read_text().splitlines() if c.strip()]
    assert calls and set(calls) == {"--user daemon-reload"}


@needs_bash
def test_install_sh_rejects_wildcard_and_junk_bind():
    for bad in ("0.0.0.0", "::", "1.2.3.4; rm -rf x", "host name"):
        r = subprocess.run([bash(), str(KIT / "install.sh"), bad], capture_output=True, text=True, timeout=30)
        assert r.returncode != 0, bad


def _run_stage(tmp_path, install_bytes):
    """Copy the deploy script and a minimal tree to tmp, replace install.sh, run -StageOnly."""
    (tmp_path / "tools").mkdir()
    shutil.copy(PS1, tmp_path / "tools" / PS1.name)
    shutil.copytree(KIT, tmp_path / "deploy" / "vlmpi")
    (tmp_path / "deploy" / "vlmpi" / "install.sh").write_bytes(install_bytes)
    pkg = tmp_path / "services" / "vision-node" / "vision_node"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_bytes(b"x = 1\r\n")
    (tmp_path / "contracts" / "openapi").mkdir(parents=True)
    (tmp_path / "contracts" / "openapi" / "vision-node-internal.yaml").write_bytes(b"openapi: 3.1.0\r\n")
    add_other_sources(tmp_path)
    return subprocess.run([powershell(), "-NoProfile", "-File", str(tmp_path / "tools" / PS1.name), "-StageOnly"],
                          capture_output=True, text=True, timeout=120)


@needs_ps
def test_deploy_script_stops_on_a_syntax_error(tmp_path):
    r = _run_stage(tmp_path, b'#!/usr/bin/env bash\nBIND="${1:?usage: this node\'s ip}"\n')
    assert r.returncode != 0 and "bash -n failed" in (r.stdout + r.stderr)


@needs_ps
def test_deploy_script_converts_crlf_and_passes(tmp_path):
    crlf = (KIT / "install.sh").read_bytes().replace(b"\n", b"\r\n")
    r = _run_stage(tmp_path, crlf)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "bash -n: OK" in r.stdout and "deploy/vlmpi/install.sh" in r.stdout


def test_no_unit_or_template_uses_a_variable_as_the_executable():
    """systemd expands neither ${VAR} nor $VAR in the first word of ExecStart: it must be a literal absolute path, a
    %h specifier, or (in a template) the __PLACEHOLDER__ that install.sh renders."""
    found = 0
    for p in list(KIT.glob("*.service")) + list(KIT.glob("*.service.template")):
        for word in exec_first_words(p):
            found += 1
            assert re.fullmatch(r"(/|%h/)[A-Za-z0-9_./+-]+|__[A-Z_]+__", word), f"{p.name}: {word}"
    assert found == 4


@needs_bash
@pytest.mark.parametrize("value", ["", "llama-server", "/no/such/llama-server", "/usr/bin/env;x"])
def test_install_sh_refuses_a_bad_llama_bin(tmp_path, value):
    """Missing, relative, non-executable or odd VLM_BIN stops the install before any unit is written."""
    home = tmp_path / "home"
    (home / "edge-vision" / "config").mkdir(parents=True)
    (home / "edge-vision" / "config" / "llama.env").write_text("VLM_BIN=" + value + "\n")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    write_stub(stubs / "python3", PYTHON3_STUB)
    write_stub(stubs / "systemctl", "#!/bin/bash\nexit 0\n")
    stage = tmp_path / "stage"
    shutil.copytree(KIT, stage / "deploy" / "vlmpi")
    pkg = stage / "services" / "vision-node" / "vision_node"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (stage / "contracts" / "openapi").mkdir(parents=True)
    (stage / "contracts" / "openapi" / "vision-node-internal.yaml").write_text("x: 1\n")
    add_other_sources(stage)
    env = {"HOME": str(home), "PATH": f"{stubs.as_posix()}:/usr/bin:/bin", "SystemRoot": r"C:\Windows"}
    r = subprocess.run([bash(), (stage / "deploy" / "vlmpi" / "install.sh").as_posix(), "100.64.0.9"],
                       capture_output=True, text=True, env=env, timeout=90)
    assert r.returncode != 0 and "VLM_BIN" in r.stdout, (value, r.stdout, r.stderr)
    assert not (home / ".config" / "systemd" / "user" / "llama-vision.service").exists()


def test_rendered_node_config_loads_and_declares_the_demo_source():
    """The vlmpi template, rendered the way install.sh does it, is a valid node config with a folder source called livingroom."""
    import json
    sys_path = str(ROOT / "services" / "vision-node")
    import sys
    sys.path.insert(0, sys_path)
    from vision_node.config import load_config
    text = (KIT / "vision-node.json.template").read_text().replace("__HOME__", "/home/vlmpi").replace("__BIND__", "100.64.0.9")
    cfg_file = Path(__import__("tempfile").mkdtemp()) / "node.json"
    cfg_file.write_text(text)
    cfg = load_config(str(cfg_file)).validate(mock=False)
    assert cfg.sources == {"livingroom": {"kind": "folder", "path": "/home/vlmpi/edge-vision/frames/livingroom"}}
    assert json.loads(text)["limits"]["vlm_max_side"] == 224


def test_rendered_presence_config_is_valid_and_its_placeholder_is_refused():
    import json
    import sys
    sys.path.insert(0, str(ROOT / "services" / "presence-node"))
    from presence.config import ConfigError, parse
    text = (KIT / "presence.json.template").read_text().replace("__HOME__", "/home/vlmpi").replace("__BIND__", "100.64.0.9")
    with pytest.raises(ConfigError):
        parse(json.loads(text))                                    # REPLACE_WITH_BROKER_ADDRESS must be edited
    cfg = parse(json.loads(text.replace("REPLACE_WITH_BROKER_ADDRESS", "192.168.1.10")))
    assert (cfg.source_id, cfg.poll_s, cfg.label) == ("livingroom", 45, "presence-livingroom")


@needs_bash
@pytest.mark.parametrize("value", ["whisper-server", "/no/such/whisper-server", "/usr/bin/env;x"])
def test_install_sh_refuses_a_bad_whisper_bin(tmp_path, value):
    home = tmp_path / "home"
    (home / "edge-vision" / "config").mkdir(parents=True)
    (home / "edge-vision" / "config" / "llama.env").write_text(LLAMA_ENV)
    (home / "edge-vision" / "config" / "whisper.env").write_text("WHISPER_BIN=" + value + "\n")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    write_stub(stubs / "python3", PYTHON3_STUB)
    write_stub(stubs / "systemctl", "#!/bin/bash\nexit 0\n")
    stage = tmp_path / "stage"
    shutil.copytree(KIT, stage / "deploy" / "vlmpi")
    pkg = stage / "services" / "vision-node" / "vision_node"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (stage / "contracts" / "openapi").mkdir(parents=True)
    (stage / "contracts" / "openapi" / "vision-node-internal.yaml").write_text("x: 1\n")
    add_other_sources(stage)
    env = {"HOME": str(home), "PATH": f"{stubs.as_posix()}:/usr/bin:/bin", "SystemRoot": r"C:\Windows"}
    r = subprocess.run([bash(), (stage / "deploy" / "vlmpi" / "install.sh").as_posix(), "100.64.0.9"],
                       capture_output=True, text=True, env=env, timeout=90)
    assert r.returncode != 0 and "WHISPER_BIN" in r.stdout, (value, r.stdout, r.stderr)
    assert not (home / ".config" / "systemd" / "user" / "whisper-vision.service").exists()


def test_the_node_config_template_points_at_the_whisper_unit_on_loopback():
    import json
    import sys
    sys.path.insert(0, str(ROOT / "services" / "vision-node"))
    from vision_node.real import WhisperStt
    cfg = json.loads((KIT / "vision-node.json.template").read_text().replace("__HOME__", "/h").replace("__BIND__", "100.64.0.9"))
    env = dict(ln.split("=", 1) for ln in (KIT / "whisper.env.template").read_text().splitlines() if "=" in ln and not ln.startswith("#"))
    assert cfg["whisper"]["enabled"] is True and cfg["whisper"]["url"] == f"http://127.0.0.1:{env['WHISPER_PORT']}"
    assert env["WHISPER_PORT"] != "8081" and env["WHISPER_MODEL"].endswith("ggml-tiny.en-q5_1.bin")
    WhisperStt(cfg["whisper"]["url"])                                   # loopback is the only thing the node accepts
    unit = (KIT / "whisper-vision.service.template").read_text()
    assert "StandardOutput=null" in unit and "StandardError=null" in unit and "MemoryMax=" in unit


@needs_bash
def test_install_sh_survives_a_kept_config_that_no_longer_loads(tmp_path):
    """An upgrade removed a config key: the install completes, keeps the file and says to adopt the new rendering."""
    home = tmp_path / "home"
    cfg = home / "edge-vision" / "config"
    cfg.mkdir(parents=True)
    (cfg / "llama.env").write_text(LLAMA_ENV)
    (cfg / "whisper.env").write_text(WHISPER_ENV)
    (cfg / "vision-node.json").write_text('{"removed_key": 1}')
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    # the stub python rejects any config file that mentions removed_key, like the real loader rejects unknown keys
    stub = PYTHON3_STUB.replace('if [ "$1" = "-" ]; then cat > /dev/null; echo "config + contract OK: stub"; fi',
                                'if [ "$1" = "-" ]; then cat > /dev/null; grep -q removed_key "$2" && exit 1; echo "config + contract OK: stub"; fi')
    assert stub != PYTHON3_STUB
    write_stub(stubs / "python3", stub)
    write_stub(stubs / "systemctl", "#!/bin/bash\nexit 0\n")
    stage = tmp_path / "stage"
    shutil.copytree(KIT, stage / "deploy" / "vlmpi")
    pkg = stage / "services" / "vision-node" / "vision_node"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (stage / "contracts" / "openapi").mkdir(parents=True)
    (stage / "contracts" / "openapi" / "vision-node-internal.yaml").write_text("x: 1\n")
    add_other_sources(stage)
    env = {"HOME": str(home), "PATH": f"{stubs.as_posix()}:/usr/bin:/bin", "SystemRoot": r"C:\Windows"}
    r = subprocess.run([bash(), (stage / "deploy" / "vlmpi" / "install.sh").as_posix(), "100.64.0.9"],
                       capture_output=True, text=True, env=env, timeout=90)
    assert r.returncode == 0 and "ACTION REQUIRED" in r.stdout, (r.stdout, r.stderr)
    assert (cfg / "vision-node.json").read_text() == '{"removed_key": 1}' and (cfg / "vision-node.json.new").is_file()
