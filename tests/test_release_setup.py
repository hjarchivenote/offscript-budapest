import copy
import json
from types import SimpleNamespace

import pytest

from scripts import kubernetes_local as local

DIGEST = "sha256:" + "a" * 64
COMMIT = "b" * 40
REFERENCE = "ghcr.io/hjarchivenote/offscript-budapest@" + DIGEST


def published_metadata():
    return {"Os": "linux", "Architecture": "amd64", "Config": {"Labels": {
        "org.opencontainers.image.revision": COMMIT,
        "org.opencontainers.image.version": local.__version__,
    }}}


def docker_responses(monkeypatch, metadata, manifest=None):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[1:3] == ["manifest", "inspect"]:
            value = manifest if manifest is not None else {"Descriptor": {"digest": DIGEST}}
        elif command[1] == "pull":
            return SimpleNamespace(returncode=0, stdout="pulled")
        else:
            assert command[1:3] == ["image", "inspect"]
            value = metadata
        return SimpleNamespace(returncode=0, stdout=json.dumps(value))

    monkeypatch.setattr(local.subprocess, "run", run)
    return calls


def test_default_setup_resolves_checkout_version_and_pins_every_image_operation(monkeypatch):
    calls = docker_responses(monkeypatch, published_metadata())
    assert local.resolve_default_release() == (REFERENCE, COMMIT)
    assert calls[0][-1] == "ghcr.io/hjarchivenote/offscript-budapest:v" + local.__version__
    assert calls[1] == ["docker", "pull", "--platform", "linux/amd64", REFERENCE]
    assert calls[2][-1] == REFERENCE


@pytest.mark.parametrize("fault", ["missing", "version", "commit", "os", "arch"])
def test_untrusted_default_metadata_cannot_select_a_release(monkeypatch, fault):
    metadata = copy.deepcopy(published_metadata())
    if fault == "missing":
        metadata["Config"]["Labels"] = None
    elif fault in {"version", "commit"}:
        name = "org.opencontainers.image." + ("revision" if fault == "commit" else "version")
        metadata["Config"]["Labels"][name] = "incorrect"
    else:
        metadata["Os" if fault == "os" else "Architecture"] = "incorrect"
    docker_responses(monkeypatch, metadata)
    with pytest.raises(ValueError, match="metadata"):
        local.resolve_default_release()


@pytest.mark.parametrize("manifest", [[{"Digest": DIGEST}], {"Descriptor": {"digest": "invalid"}}])
def test_ambiguous_manifest_does_not_pull_an_image(monkeypatch, manifest):
    calls = docker_responses(monkeypatch, published_metadata(), manifest)
    with pytest.raises(ValueError):
        local.resolve_default_release()
    assert len(calls) == 1


def test_missing_default_release_fails_without_falling_back_to_an_old_image(monkeypatch):
    monkeypatch.setattr(local.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1, stdout="", stderr="private diagnostic"))
    with pytest.raises(RuntimeError, match="published release") as error:
        local.resolve_default_release()
    assert "private diagnostic" not in str(error.value)


def test_default_runtime_version_is_checked_before_any_workload_change(monkeypatch):
    class Cluster:
        def run(self, *args, **kwargs):
            assert args[:2] == ("config", "view")
            return "https://127.0.0.1:6443"

    monkeypatch.setattr(local, "verify_image", lambda *a: {"version": "0.1.0"})
    monkeypatch.setattr(local, "_deploy_verified", lambda *a, **kw: pytest.fail("No workload or credential changes are allowed"))
    with pytest.raises(RuntimeError, match="requested application version"):
        local.deploy(Cluster(), REFERENCE, COMMIT, expected_version=local.__version__)


@pytest.mark.parametrize("arguments", [["--image", REFERENCE], ["--commit", COMMIT]])
def test_explicit_image_and_commit_must_be_supplied_together(monkeypatch, arguments):
    monkeypatch.setattr("sys.argv", ["kubernetes_local", *arguments])
    monkeypatch.setattr(local, "resolve_default_release", lambda: pytest.fail("Do not resolve defaults for incomplete explicit input"))
    with pytest.raises(SystemExit) as error:
        local.main()
    assert error.value.code == 2
