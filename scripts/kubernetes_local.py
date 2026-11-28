"""Apply the local Kubernetes environment without changing global kubeconfig."""

import argparse
import base64
import hashlib
import json
import re
import secrets
import shutil
import subprocess
import time
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

from app import __version__
from scripts.prepare_local import prepare
from scripts.publish_image import manifest_digest

ROOT = Path(__file__).resolve().parents[1]


def resolve_default_release():
    """Resolve this checkout's published version, then use only its digest."""
    repository = "ghcr.io/hjarchivenote/offscript-budapest"
    tag = f"{repository}:v{__version__}"

    def docker(*args):
        result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=120, check=False)
        if result.returncode:
            raise RuntimeError(f"Could not read published release v{__version__}. Check Docker, registry access and successful main publication; cluster workloads were not changed.")
        return result.stdout

    image = repository + "@" + manifest_digest(docker, tag)
    docker("pull", "--platform", "linux/amd64", image)
    metadata = json.loads(docker("image", "inspect", "--format", "{{json .}}", image))
    config = metadata.get("Config") if isinstance(metadata, dict) else None
    labels = config.get("Labels") if isinstance(config, dict) else None
    commit = labels.get("org.opencontainers.image.revision") if isinstance(labels, dict) else None
    if (not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit)
            or labels.get("org.opencontainers.image.version") != __version__
            or metadata.get("Os") != "linux" or metadata.get("Architecture") != "amd64"):
        raise ValueError("The published release metadata does not match this application version and platform.")
    return image, commit


def require_local_server(server):
    parsed = urlsplit(server)
    if parsed.scheme != "https" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError("This local setup requires the dedicated loopback kind-offscript cluster.")


class Kubernetes:
    def __init__(self, binary, kubeconfig, *, root=ROOT, context="kind-offscript"):
        self.context = context
        self.command = [str(binary), "--kubeconfig", str(kubeconfig), "--context", context, "--namespace", "offscript"]
        self.root = Path(root).resolve()

    def run(self, *args, document=None, sensitive=False, timeout=40):
        result = subprocess.run(
            [*self.command, *map(str, args)], cwd=self.root, text=True, capture_output=True,
            input=json.dumps(document) if document is not None else None, timeout=timeout, check=False,
        )
        if result.returncode:
            message = "Kubernetes credential operation failed." if sensitive else result.stderr.strip()
            raise RuntimeError(message or "Kubernetes operation failed.")
        return result.stdout

    def apply(self, document, *, sensitive=False):
        return self.run("apply", "-f", "-", document=document, sensitive=sensitive)

    def manifest(self, name):
        return json.loads(self.run("create", "--dry-run=client", "--validate=false", "-f", self.root / "k8s" / name, "-o", "json"))


def verify_image(image, commit):
    """Execute only image metadata code, without a network or database access."""
    name = "offscript-image-check-" + secrets.token_hex(8)
    command = [
        "docker", "run", "--rm", "--name", name, "--platform", "linux/amd64",
        "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--entrypoint", "python", image,
        "-c", "import json,os; from app import __version__; "
        "print(json.dumps({'commit':os.environ.get('APP_COMMIT'),'version':__version__,'uid':os.getuid()}))",
    ]
    try:
        result = subprocess.run(command, text=True, capture_output=True, timeout=120, check=False)
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(["docker", "container", "rm", "--force", name],
                           text=True, capture_output=True, timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise RuntimeError("Image verification timed out before changing cluster workloads.") from None
    except OSError:
        raise RuntimeError("Docker is required to verify the image before changing cluster workloads.") from None
    if result.returncode:
        raise RuntimeError("The image could not be verified. Check Docker, the image digest and CPU emulation; cluster workloads were not changed.")
    try:
        metadata = json.loads(result.stdout)
        if (metadata["commit"] != commit or not isinstance(metadata["version"], str)
                or not metadata["version"] or type(metadata["uid"]) is not int or metadata["uid"] <= 0):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("The image's source commit or runtime does not match. Cluster workloads were not changed.") from None
    return metadata


def job_condition(job, condition):
    return any(item.get("type") == condition and item.get("status") == "True"
               for item in job.get("status", {}).get("conditions", []))


def wait_for_initialization(kube, name, timeout=180):
    deadline = time.monotonic() + timeout
    while True:
        job = json.loads(kube.run("get", "job", name, "-o", "json"))
        if job_condition(job, "Complete"):
            return
        if job_condition(job, "Failed") or job_condition(job, "FailureTarget"):
            raise RuntimeError(f"Initialization Job {name} failed. Fix the cause and rerun setup to start a fresh attempt.")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Initialization Job {name} is still running. Rerun setup to resume waiting; the active Job is preserved.")
        time.sleep(2)


def initialize_catalogue(kube, job, timeout=180):
    """Resume active/successful Jobs and retry terminal failures without deleting them."""
    job = deepcopy(job)
    base = name = job["metadata"]["name"]
    seen = set()
    while True:
        if name in seen:
            raise RuntimeError("Initialization retry history is inconsistent; inspect the existing Jobs.")
        seen.add(name)
        existing = kube.run("get", "job", name, "--ignore-not-found", "-o", "json")
        if not existing:
            job["metadata"]["name"] = name
            kube.apply(job)
            break
        previous = json.loads(existing)
        if not job_condition(previous, "Failed"):
            break
        # The failed Job UID chooses one shared retry name, including when two
        # setup processes resume together. Old diagnostics remain until their TTL.
        suffix = hashlib.sha256(previous["metadata"]["uid"].encode()).hexdigest()[:12]
        name = base + "-retry-" + suffix
    wait_for_initialization(kube, name, timeout)
    return name


def ensure_credentials(kube, directory):
    prepare(directory)
    data = {
        key: base64.b64encode((directory / filename).read_bytes()).decode()
        for key, filename in (("db_password", "db-password"), ("db_admin_password", "admin-password"))
    }
    existing = kube.run("get", "secret", "offscript-db-auth", "--ignore-not-found", "-o", "json", sensitive=True)
    if existing:
        secret = json.loads(existing)
        if secret.get("data") != data or secret.get("immutable") is not True:
            raise RuntimeError("Existing cluster credentials do not match the local files. Preserve the database and restore its original credentials.")
        return
    kube.apply({
        "apiVersion": "v1", "kind": "Secret", "metadata": {"name": "offscript-db-auth", "namespace": "offscript"},
        "type": "Opaque", "immutable": True, "data": data,
    }, sensitive=True)


def deploy(kube, image, commit, *, before_apply=None, proof_path=None, expected_version=None):
    if not re.fullmatch(r"ghcr\.io/hjarchivenote/offscript-budapest@sha256:[a-f0-9]{64}", image):
        raise ValueError("Use a verified GHCR image digest, not a mutable tag.")
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Provide the image's full source commit.")
    server = kube.run("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}").strip()
    require_local_server(server)
    print("Checking the image before changing cluster workloads…", flush=True)
    verified_image = verify_image(image, commit)
    if expected_version is not None and verified_image["version"] != expected_version:
        raise RuntimeError("The running image does not match the requested application version; cluster workloads were not changed.")
    return _deploy_verified(kube, image, commit, verified_image, before_apply=before_apply, proof_path=proof_path)


def _deploy_verified(kube, image, commit, verified_image, *, before_apply=None, proof_path=None,
                     image_pull_policy="IfNotPresent", secret_directory=None):
    """Shared rollout after the production/isolated-CI entry point verifies identity."""
    if before_apply is not None:
        before_apply()
    root = getattr(kube, "root", ROOT)
    kube.run("apply", "-f", root / "k8s/namespace.yaml")
    kube.run("apply", "-f", root / "k8s/configmap.yaml")
    ensure_credentials(kube, secret_directory or ROOT / ".local/kubernetes/secrets")
    init = json.loads(kube.run("create", "configmap", "offscript-db-init", "--from-file=10-offscript.sql=" + str(root / "docker/init-app-db.sql"), "--dry-run=client", "-o", "json"))
    kube.apply(init)
    kube.run("apply", "-f", root / "k8s/postgres-service.yaml")
    kube.run("apply", "-f", root / "k8s/postgres-statefulset.yaml")
    print("Waiting for PostgreSQL and its persistent volume…", flush=True)
    kube.run("rollout", "status", "statefulset/offscript-db", "--timeout=180s", timeout=200)
    config_hash = hashlib.sha256((root / "k8s/configmap.yaml").read_bytes()).hexdigest()
    job = kube.manifest("bootstrap-job.yaml")
    job["spec"]["template"]["spec"]["containers"][0]["image"] = image
    job["spec"]["template"]["spec"]["containers"][0]["imagePullPolicy"] = image_pull_policy
    suffix = hashlib.sha256((json.dumps(job["spec"], sort_keys=True) + config_hash).encode()).hexdigest()[:12]
    job["metadata"]["name"] = "offscript-bootstrap-" + suffix
    print("Waiting for one-shot catalogue initialization…", flush=True)
    initialization_name = initialize_catalogue(kube, job)
    app = kube.manifest("app-deployment.yaml")
    app["spec"]["template"]["spec"]["containers"][0]["image"] = image
    app["spec"]["template"]["spec"]["containers"][0]["imagePullPolicy"] = image_pull_policy
    app["spec"]["template"]["metadata"]["annotations"] = {
        "offscript.local/source-image": image, "offscript.local/source-commit": commit,
        "offscript.local/config-sha256": config_hash,
    }
    kube.apply(app)
    kube.run("apply", "-f", root / "k8s/app-service.yaml")
    print("Waiting for both application replicas…", flush=True)
    kube.run("rollout", "status", "deployment/offscript", "--timeout=180s", timeout=200)
    deployment = json.loads(kube.run("get", "deployment", "offscript", "-o", "json"))
    if deployment["status"].get("readyReplicas") != 2 or deployment["status"].get("availableReplicas") != 2:
        raise RuntimeError("Both application replicas must be ready and available.")
    pods = json.loads(kube.run("get", "pods", "-l", "app.kubernetes.io/component=web", "-o", "json"))["items"]
    versions = []
    for pod in pods:
        if pod.get("metadata", {}).get("deletionTimestamp"):
            continue
        version = json.loads(kube.run("exec", pod["metadata"]["name"], "--", "python", "-c", "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/version',timeout=5).read().decode())"))
        if version.get("commit") != commit or version.get("version") != verified_image["version"]:
            raise RuntimeError("An application replica is running a different source commit or version.")
        versions.append({"pod": pod["metadata"]["name"], **version})
    if len(versions) != 2:
        raise RuntimeError("Expected two verified application replicas.")
    proof = {"namespace": "offscript", "context": getattr(kube, "context", "kind-offscript"), "image": image, "commit": commit,
             "bootstrap_job": initialization_name, "ready_replicas": 2, "versions": versions,
             "image_preflight": verified_image}
    output = Path(proof_path) if proof_path is not None else ROOT / ".local/kubernetes/validation-state.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(proof, indent=2) + "\n")
    print("Kubernetes is ready: PostgreSQL and two verified application replicas.", flush=True)
    return proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    local_binary = ROOT / ".local/kubernetes/bin/kubectl"
    parser.add_argument("--kubectl", default=str(local_binary) if local_binary.is_file() else shutil.which("kubectl"))
    parser.add_argument("--kubeconfig", type=Path, default=ROOT / ".local/kubernetes/kubeconfig")
    parser.add_argument("--image")
    parser.add_argument("--commit")
    args = parser.parse_args()
    if (args.image is None) != (args.commit is None):
        parser.error("Provide --image and --commit together, or omit both for this version's published release.")
    if not args.kubectl or not args.kubeconfig.is_file():
        parser.error("Install a compatible kubectl and create the dedicated kind-offscript cluster first.")
    expected_version = None
    if args.image is None:
        args.image, args.commit = resolve_default_release()
        expected_version = __version__
    deploy(Kubernetes(args.kubectl, args.kubeconfig.resolve()), args.image, args.commit, expected_version=expected_version)


if __name__ == "__main__":
    main()
