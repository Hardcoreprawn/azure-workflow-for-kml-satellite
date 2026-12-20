"""Contracts for the local editor and sibling-container lifecycle."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("recipe", ["Dockerfile", "Dockerfile.dev"])
def test_application_images_build_native_wheel(recipe: str) -> None:
    source = (ROOT / recipe).read_text()
    assert "COPY rust/ /build/rust/" in source, f"{recipe} must copy the native crate into a wheel builder"
    assert "uv build --wheel --out-dir /wheels /build/rust" in source, (
        f"{recipe} must build the treesight_rs wheel for the runtime interpreter"
    )


@pytest.mark.parametrize(
    ("recipe", "interpreter"), [("Dockerfile", "--system"), ("Dockerfile.dev", "--python /opt/venv")]
)
def test_application_images_install_native_wheel(recipe: str, interpreter: str) -> None:
    source = (ROOT / recipe).read_text()
    assert "COPY --from=rust-build /wheels/ /tmp/wheels/" in source, (
        f"{recipe} must copy the built native wheel into its runtime stage"
    )
    assert f"uv pip install {interpreter} /tmp/wheels/*.whl" in source, (
        f"{recipe} must install treesight_rs into the application interpreter"
    )


@pytest.mark.parametrize("recipe", ["Dockerfile", "Dockerfile.dev"])
def test_application_images_verify_native_import(recipe: str) -> None:
    source = (ROOT / recipe).read_text()
    assert 'python -c "import treesight_rs"' in source, (
        f"{recipe} must fail its runtime build when treesight_rs cannot be imported"
    )


def test_setup_preserves_installed_native_wheel() -> None:
    source = (ROOT / "Makefile").read_text()
    setup = source.split("\nsetup:", 1)[1].split("\n\n", 1)[0]
    assert "uv sync --all-extras --inexact" in setup, (
        "make setup must use --inexact so sync does not prune the installed treesight_rs wheel"
    )


def test_editor_starts_without_application_services_and_owns_shutdown() -> None:
    config = json.loads((ROOT / ".devcontainer/devcontainer.json").read_text())
    assert config["shutdownAction"] == "stopCompose"
    assert config["service"] == "devcontainer"
    assert config["runServices"] == ["devcontainer"]
    assert config["remoteUser"] != "root"
    assert config["remoteEnv"]["HOME"] == "/home/vscode"
    assert config["remoteEnv"]["DEV_WORKSPACE"] == "${localWorkspaceFolder}"
    assert config["initializeCommand"] == ["bash", "scripts/dev_stack.sh", "prepare"]
    assert "postStartCommand" not in config
    assert "mounts" not in config
    compose = yaml.safe_load((ROOT / ".devcontainer/docker-compose.yml").read_text())
    assert not compose["services"]["devcontainer"].get("depends_on")


def test_dev_image_runtime_contract_is_uid_remap_safe() -> None:
    dockerfile = (ROOT / "Dockerfile.dev").read_text()
    assert "ENV HOME=/home/vscode" in dockerfile
    assert "RUN set -eux; \\\n    uv pip install --python /opt/venv /tmp/wheels/*.whl;" in dockerfile
    assert "chown -R vscode:vscode /workspace /opt/venv /home/vscode" in dockerfile
    assert "chmod -R a+rwX /opt/venv" in dockerfile
    assert "CI runs with UV_NO_SYNC" in dockerfile
    assert "USER vscode\nWORKDIR /workspace" in dockerfile


def test_editor_and_relay_builds_share_uv_version_and_cache_layers() -> None:
    config = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    editor_config = yaml.safe_load((ROOT / ".devcontainer/docker-compose.yml").read_text())
    image_config = (ROOT / ".github/image-config.env").read_text()
    version = next(
        line.split("=", 1)[1].strip('"') for line in image_config.splitlines() if line.startswith("UV_VERSION=")
    )
    for service in (config["services"]["event-grid-relay"], editor_config["services"]["devcontainer"]):
        assert service["build"]["args"]["UV_VERSION"] == f"${{UV_VERSION:-{version}}}"


def test_dev_images_are_scoped_to_the_compose_project() -> None:
    host_config = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    editor_config = yaml.safe_load((ROOT / ".devcontainer/docker-compose.yml").read_text())
    expected = "treesight-dev:${COMPOSE_PROJECT_NAME:-canopex-dev}"
    assert host_config["services"]["event-grid-relay"]["image"] == expected
    assert "image" not in editor_config["services"]["devcontainer"]
    assert host_config["services"]["ci-gate"]["image"] == (
        "${CI_GATE_IMAGE:-treesight-dev:${COMPOSE_PROJECT_NAME:-canopex-dev}}"
    )


def test_ci_local_preserves_caller_ownership() -> None:
    source = (ROOT / "scripts/ci_local.sh").read_text()
    assert "-e HOME=/tmp" in source
    assert '--user "$(id -u):$(id -g)"' in source


def test_ci_gate_uses_explicit_caller_identity() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    assert compose["services"]["ci-gate"]["user"] == "${CI_GATE_USER:-1000:1000}"
    assert compose["services"]["ci-gate"]["environment"]["HOME"] == "/tmp"
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    assert 'CI_GATE_USER="$(id -u):$(id -g)"' in workflow
    assert "export CI_GATE_USER" in workflow
    assert "run --rm --user root ci-gate" in workflow
    assert "run --rm ci-gate make test-int" in workflow


@pytest.mark.parametrize("service", ["func", "orch"])
def test_functions_wait_for_storage_initialization(service: str) -> None:
    config = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    assert config["services"][service]["depends_on"]["init-storage"] == {"condition": "service_completed_successfully"}


def test_default_stack_does_not_require_nvidia_or_restart_after_shutdown() -> None:
    config = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    for service in config["services"].values():
        assert "runtime" not in service
        assert "container_name" not in service
        assert service.get("restart", "no") == "no"


def test_normal_lifecycle_never_kills_port_owners() -> None:
    makefile = (ROOT / "Makefile").read_text()
    assert "_free-ports" not in makefile
    assert "fuser" not in makefile


@pytest.fixture
def docker_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log = tmp_path / "docker.jsonl"
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "with Path(os.environ['DOCKER_CALL_LOG']).open('a') as output:\n"
        "    output.write(json.dumps(args) + '\\n')\n"
        "if args[0] == 'info':\n"
        "    sys.exit(int(os.environ.get('DOCKER_INFO_EXIT', '0')))\n"
        "if args[-2:] == ['config', '--services']:\n"
        "    print('azurite\\ninit-storage\\ncosmos\\nfunc\\norch\\nevent-grid-relay\\nweb\\nollama\\ndevcontainer')\n"
        "if args[-3:] == ['config', '--images', 'devcontainer']:\n"
        "    print('lifecycle-test-devcontainer')\n"
        "if args[-3:] == ['config', '--images', 'event-grid-relay']:\n"
        "    print('treesight-dev:lifecycle-test\\ndependency-image')\n"
        "if args[-3:] == ['config', '--format', 'json']:\n"
        "    print(json.dumps({'services': {\n"
        "        'event-grid-relay': {'image': 'treesight-dev:lifecycle-test'},\n"
        "        'azurite': {'image': 'dependency-image'},\n"
        "    }}))\n"
        "if args[:2] == ['image', 'inspect']:\n"
        "    missing = os.environ.get('DOCKER_MISSING_IMAGES', '').split(',')\n"
        "    images = [image for argument in args[2:] for image in argument.splitlines()]\n"
        "    sys.exit(1 if any(image in missing for image in images) else 0)\n"
        "if 'ps' in args:\n"
        "    print(f\"init-storage exited {os.environ.get('DOCKER_INIT_STORAGE_EXIT', '17')}\")\n"
        "if 'build' in args and 'event-grid-relay' in args:\n"
        "    sys.exit(int(os.environ.get('DOCKER_RELAY_BUILD_EXIT', os.environ.get('DOCKER_BUILD_EXIT', '0'))))\n"
        "if 'build' in args:\n"
        "    sys.exit(int(os.environ.get('DOCKER_BUILD_EXIT', '0')))\n"
        "if 'run' in args:\n"
        "    sys.exit(int(os.environ.get('DOCKER_RUN_EXIT', '0')))\n"
        "if 'up' in args:\n"
        "    sys.exit(int(os.environ.get('DOCKER_UP_EXIT', '0')))\n"
        "if 'stop' in args:\n"
        "    sys.exit(int(os.environ.get('DOCKER_STOP_EXIT', '0')))\n"
    )
    docker.chmod(0o755)
    uv = tmp_path / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['UV_API_ENV_LOG']).write_text(json.dumps({\n"
        "    name: os.environ.get(name) for name in (\n"
        "        'VERIFY_COMPUTE_BASE', 'VERIFY_ORCH_BASE', 'VERIFY_WEB_BASE', 'VERIFY_LOCAL_CIAM_TOKEN_URL',\n"
        "        'LOCAL_CIAM_PORT'\n"
        "    )\n"
        "}))\n"
        "sys.exit(int(os.environ.get('UV_API_EXIT', '0')))\n"
    )
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("DOCKER_CALL_LOG", str(log))
    monkeypatch.setenv("UV_API_ENV_LOG", str(tmp_path / "uv-api-env.json"))
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "lifecycle-test")
    monkeypatch.delenv("CANOPEX_DEVCONTAINER", raising=False)
    monkeypatch.delenv("DEV_WORKSPACE", raising=False)
    monkeypatch.delenv("LOCAL_CIAM_PORT", raising=False)
    return log


def run_stack(action: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(ROOT / "scripts/dev_stack.sh"), action],
        text=True,
        capture_output=True,
        check=False,
    )


def docker_calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_prepare_leaves_application_containers_untouched(docker_environment: Path) -> None:
    for _attempt in range(2):
        result = run_stack("prepare")
        assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    assert not any(
        argument in call for call in calls for argument in ("build", "rm", "stop", "down", "up", "--volumes")
    )


def test_prepare_removes_stopped_devcontainer_when_its_image_is_missing(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_MISSING_IMAGES", "lifecycle-test-devcontainer")
    result = run_stack("prepare")
    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    assert ["image", "inspect", "lifecycle-test-devcontainer"] in calls
    editor_removal = next(call for call in calls if "rm" in call and call[-1] == "devcontainer")
    assert "--force" in editor_removal
    assert "--stop" not in editor_removal
    assert not any("build" in call for call in calls)
    assert not any(argument in call for call in calls for argument in ("stop", "down", "up", "--volumes"))


def test_prepare_never_builds_missing_application_images(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_MISSING_IMAGES", "treesight-dev:lifecycle-test")
    result = run_stack("prepare")
    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    assert not any("build" in call or "rm" in call or "up" in call for call in calls)


@pytest.mark.parametrize("build_exit", [0, 23])
def test_build_warms_application_cache_without_changing_container_state(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch, build_exit: int
) -> None:
    monkeypatch.setenv("DOCKER_BUILD_EXIT", str(build_exit))
    result = run_stack("build")
    assert result.returncode == build_exit, result.stderr
    calls = docker_calls(docker_environment)
    build = next(call for call in calls if "build" in call)
    assert all(service in build for service in ("func", "orch", "event-grid-relay"))
    assert "devcontainer" not in build
    assert "--no-cache" not in build
    assert not any(argument in call for call in calls for argument in ("up", "run", "rm", "stop", "down", "logs"))


def test_build_only_requires_host_context(docker_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
    monkeypatch.setenv("DEV_WORKSPACE", "/host/workspace")
    result = run_stack("build")
    assert result.returncode != 0
    assert "host" in result.stderr
    assert not any("build" in call or "up" in call for call in docker_calls(docker_environment))


@pytest.mark.parametrize("action", ["up", "rebuild"])
def test_editor_missing_relay_image_fails_before_mutating_stack(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
    monkeypatch.setenv("DEV_WORKSPACE", "/host/workspace")
    monkeypatch.setenv("DOCKER_MISSING_IMAGES", "treesight-dev:lifecycle-test")
    result = run_stack(action)
    assert result.returncode != 0
    assert "make dev-build" in result.stderr
    assert not any(
        argument in call
        for call in docker_calls(docker_environment)
        for argument in ("up", "build", "rm", "stop", "down")
    )


def test_editor_api_verifier_missing_relay_image_fails_before_mutating_stack(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
    monkeypatch.setenv("DEV_WORKSPACE", "/host/workspace")
    monkeypatch.setenv("DOCKER_MISSING_IMAGES", "treesight-dev:lifecycle-test")

    result = run_stack("api-verifier")

    assert result.returncode != 0
    assert "make dev-build" in result.stderr
    assert not any(
        argument in call
        for call in docker_calls(docker_environment)
        for argument in ("up", "build", "rm", "stop", "down")
    )


@pytest.mark.parametrize("action", ["up", "rebuild", "api-verifier"])
def test_editor_preflight_inspects_only_the_relay_image(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
    monkeypatch.setenv("DEV_WORKSPACE", "/host/workspace")
    monkeypatch.setenv("DOCKER_MISSING_IMAGES", "dependency-image")

    result = run_stack(action)

    assert result.returncode == 0, result.stderr
    inspect_calls = [call for call in docker_calls(docker_environment) if call[:2] == ["image", "inspect"]]
    assert inspect_calls == [["image", "inspect", "treesight-dev:lifecycle-test"]]


@pytest.mark.parametrize("action", ["up", "rebuild", "storage"])
def test_start_removes_stopped_runtime_containers_before_starting(docker_environment: Path, action: str) -> None:
    result = run_stack(action)
    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    removal = next(index for index, call in enumerate(calls) if "rm" in call)
    start = next(index for index, call in enumerate(calls) if "up" in call)
    assert removal < start
    assert "--force" in calls[removal]
    assert "devcontainer" not in calls[removal]
    assert "--stop" not in calls[removal]
    assert "--volumes" not in calls[removal]
    if action == "storage":
        assert calls[removal][-2:] == ["azurite", "init-storage"]
    else:
        assert "func" in calls[removal] and "web" in calls[removal]


def test_host_start_builds_relay_and_waits_for_services(docker_environment: Path) -> None:
    result = run_stack("up")
    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    build = next(call for call in calls if "build" in call)
    start = next(call for call in calls if "up" in call)
    assert build.index("event-grid-relay") > 0
    assert calls.index(build) < calls.index(start)
    assert "--wait" in start
    assert "--wait-timeout" in start
    assert "--build" not in start
    assert "devcontainer" not in start
    assert not any("down" in call for call in calls)
    assert "lifecycle-test" in start


def test_failed_host_relay_preflight_preserves_existing_stack(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_BUILD_EXIT", "17")
    result = run_stack("up")
    assert result.returncode == 17
    calls = docker_calls(docker_environment)
    assert any("build" in call and "event-grid-relay" in call for call in calls)
    assert not any("down" in call or "stop" in call for call in calls)


def test_start_removes_failed_storage_before_reconnect(docker_environment: Path) -> None:
    result = run_stack("up")
    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    remove = next(call for call in calls if "rm" in call and "init-storage" in call)
    start = next(call for call in calls if "up" in call)
    assert "init-storage" in remove
    assert calls.index(remove) < calls.index(start)


def test_failed_host_relay_preflight_build_keeps_running_stack(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_RELAY_BUILD_EXIT", "23")
    result = run_stack("up")
    assert result.returncode == 23
    calls = docker_calls(docker_environment)
    assert any("build" in call and "event-grid-relay" in call for call in calls)
    assert not any("up" in call for call in calls)
    assert not any("logs" in call for call in calls)
    assert not any("down" in call for call in calls)


def test_start_preserves_successful_storage_initialization(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_INIT_STORAGE_EXIT", "0")
    result = run_stack("up")
    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    assert not any("down" in call or "--volumes" in call for call in calls)


def test_failed_start_cleans_up_and_keeps_failure(docker_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_UP_EXIT", "17")
    result = run_stack("up")
    assert result.returncode == 17, result.stderr
    calls = docker_calls(docker_environment)
    assert any("logs" in call for call in calls)
    assert any("down" in call for call in calls)
    assert not any("--volumes" in call for call in calls)


def test_api_verifier_restores_normal_auth_configuration_after_journey_failure(
    docker_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UV_API_EXIT", "17")

    result = run_stack("api-verifier")

    assert result.returncode == 17, result.stderr
    calls = docker_calls(docker_environment)
    start_calls = [call for call in calls if "up" in call]
    assert len(start_calls) == 4
    assert "func" in start_calls[0] and "local-ciam" in start_calls[0]
    assert "orch" in start_calls[1] and "--force-recreate" in start_calls[1]
    assert start_calls[2][-1] == "event-grid-relay"
    assert "local-ciam" not in start_calls[3]
    assert "orch" in start_calls[3] and "event-grid-relay" in start_calls[3]
    cleanup_indexes = [
        index for index, call in enumerate(calls) if "local-ciam" in call and ("stop" in call or "rm" in call)
    ]
    assert cleanup_indexes
    assert max(cleanup_indexes) < calls.index(start_calls[3])


@pytest.mark.parametrize(
    "in_devcontainer,expected_hosts",
    [
        (
            False,
            ("http://localhost:7071", "http://localhost:7072", "http://localhost:4280", "http://localhost:7073/tokens"),
        ),
        (True, ("http://func:80", "http://orch:80", "http://web:4280", "http://local-ciam:8080/tokens")),
    ],
)
def test_api_verifier_starts_relay_and_uses_reachable_urls(
    docker_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_devcontainer: bool,
    expected_hosts: tuple[str, str, str, str],
) -> None:
    if in_devcontainer:
        monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
        monkeypatch.setenv("DEV_WORKSPACE", str(ROOT))

    result = run_stack("api-verifier")

    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    start_calls = [call for call in calls if "up" in call]
    assert len(start_calls) >= 4
    assert "local-ciam" in start_calls[0] and "func" in start_calls[0]
    assert "orch" in start_calls[1] and "--force-recreate" in start_calls[1]
    assert "event-grid-relay" in start_calls[2] and "--force-recreate" in start_calls[2]
    assert not any("func" in call and "--force-recreate" in call for call in start_calls)
    admission_environments = []
    for call in start_calls:
        services = {}
        for index, argument in enumerate(call[:-1]):
            if argument != "-f":
                continue
            layer = yaml.safe_load(Path(call[index + 1]).read_text())
            for name, service in layer["services"].items():
                previous = services.get(name, {})
                services[name] = {
                    **previous,
                    **service,
                    "environment": {**previous.get("environment", {}), **service.get("environment", {})},
                }
        # Compose reconciles admission through the relay's dependency even when
        # admission was not explicitly named on the command line.
        relay_starts_admission = (
            "event-grid-relay" in call
            and "--no-deps" not in call
            and "orch" in services["event-grid-relay"]["depends_on"]
        )
        if "orch" in call or relay_starts_admission:
            admission_environments.append(services["orch"]["environment"])
    assert len(admission_environments) == 3
    for environment in admission_environments[:-1]:
        assert environment["REQUIRE_AUTH"] == "true"
        assert environment["CIAM_AUTHORITY"] == "http://local-ciam:8080"
    normal = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["orch"]["environment"]
    assert admission_environments[-1]["REQUIRE_AUTH"] == normal["REQUIRE_AUTH"]
    assert admission_environments[-1]["CIAM_AUTHORITY"] == normal["CIAM_AUTHORITY"]
    uv_environment = json.loads(Path(os.environ["UV_API_ENV_LOG"]).read_text())
    assert (
        tuple(
            uv_environment[name]
            for name in ("VERIFY_COMPUTE_BASE", "VERIFY_ORCH_BASE", "VERIFY_WEB_BASE", "VERIFY_LOCAL_CIAM_TOKEN_URL")
        )
        == expected_hosts
    )
    assert uv_environment["LOCAL_CIAM_PORT"] == ("0" if in_devcontainer else "7073")


def test_api_verifier_respects_custom_host_issuer_port(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCAL_CIAM_PORT", "17073")

    result = run_stack("api-verifier")

    assert result.returncode == 0, result.stderr
    environment = json.loads(Path(os.environ["UV_API_ENV_LOG"]).read_text())
    assert environment["LOCAL_CIAM_PORT"] == "17073"
    assert environment["VERIFY_LOCAL_CIAM_TOKEN_URL"] == "http://localhost:17073/tokens"


def test_api_verifier_issuer_port_remains_loopback_only() -> None:
    overlay = yaml.safe_load((ROOT / "docker-compose.api-verifier.yml").read_text())
    assert overlay["services"]["local-ciam"]["ports"] == ["127.0.0.1:${LOCAL_CIAM_PORT:-7073}:8080"]


def test_api_verifier_overlay_authenticates_only_orchestrator() -> None:
    overlay = yaml.safe_load((ROOT / "docker-compose.api-verifier.yml").read_text())

    assert "func" not in overlay["services"]
    assert overlay["services"]["orch"]["environment"]["REQUIRE_AUTH"] == "true"
    assert "local-ciam" in overlay["services"]["orch"]["depends_on"]


def test_editor_shutdown_keeps_editor_alive(docker_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
    monkeypatch.setenv("DEV_WORKSPACE", "/host/workspace with spaces")
    result = run_stack("down")
    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    stop = next(call for call in calls if "stop" in call)
    assert "func" in stop and "orch" in stop and "ollama" in stop
    assert "devcontainer" not in stop
    assert not any("down" in call or "--volumes" in call for call in calls)
    assert any("rm" in call for call in calls)


def test_failed_editor_cleanup_reports_stop_failure(docker_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
    monkeypatch.setenv("DEV_WORKSPACE", "/host/workspace")
    monkeypatch.setenv("DOCKER_UP_EXIT", "17")
    monkeypatch.setenv("DOCKER_STOP_EXIT", "19")
    result = run_stack("up")
    assert result.returncode == 17
    assert "Cleanup failed" in result.stderr
    calls = docker_calls(docker_environment)
    stop = next(index for index, call in enumerate(calls) if "stop" in call)
    assert not any("rm" in call for call in calls[stop + 1 :])


def test_missing_daemon_fails_without_cleanup(docker_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_INFO_EXIT", "1")
    result = run_stack("up")
    assert result.returncode != 0
    assert "Docker" in result.stderr
    assert not any("up" in call or "down" in call for call in docker_calls(docker_environment))


def test_devcontainer_missing_host_path_fails_closed(docker_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
    result = run_stack("up")
    assert result.returncode != 0
    assert "DEV_WORKSPACE" in result.stderr


def test_rebuild_is_explicit(docker_environment: Path) -> None:
    result = run_stack("rebuild")
    assert result.returncode == 0, result.stderr
    calls = docker_calls(docker_environment)
    build = next(index for index, call in enumerate(calls) if "build" in call)
    start = next(index for index, call in enumerate(calls) if "up" in call)
    assert build < start
    assert "--force-recreate" in calls[start]


def test_failed_rebuild_preserves_existing_stack(docker_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_BUILD_EXIT", "19")
    result = run_stack("rebuild")
    assert result.returncode == 19
    calls = docker_calls(docker_environment)
    assert any("build" in call for call in calls)
    assert not any("down" in call or "stop" in call for call in calls)


def test_devcontainer_rebuild_skips_host_only_relay(docker_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANOPEX_DEVCONTAINER", "1")
    monkeypatch.setenv("DEV_WORKSPACE", "/host/workspace")
    result = run_stack("rebuild")
    assert result.returncode == 0, result.stderr
    build = next(call for call in docker_calls(docker_environment) if "build" in call)
    assert "event-grid-relay" not in build


def test_reset_requires_explicit_data_confirmation(docker_environment: Path) -> None:
    result = run_stack("clean")
    assert result.returncode != 0
    assert "DEV_RESET_DATA=1" in result.stderr
    assert not any("--volumes" in call for call in docker_calls(docker_environment))


def test_storage_failure_never_tears_down_the_project(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_UP_EXIT", "17")
    result = run_stack("storage")
    assert result.returncode == 17
    calls = docker_calls(docker_environment)
    assert not any("down" in call for call in calls)
    stop = next(call for call in calls if "stop" in call)
    assert stop[-2:] == ["azurite", "init-storage"]


def test_storage_initialization_failure_preserves_project_data(
    docker_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_RUN_EXIT", "23")
    result = run_stack("storage")
    assert result.returncode == 23
    calls = docker_calls(docker_environment)
    assert not any("down" in call or "--volumes" in call for call in calls)
    stop = next(call for call in calls if "stop" in call)
    assert stop[-2:] == ["azurite", "init-storage"]
