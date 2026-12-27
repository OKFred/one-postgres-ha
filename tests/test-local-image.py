"""Exercise the production source probe with synthetic Docker metadata and filesystem."""
import hashlib
import json
from pathlib import Path
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
probe = runpy.run_path(str(ROOT / "ansible/roles/cluster/files/probe-postgres-image.py"))
real_run = subprocess.run
ref = "fixture:local"
image_id = "sha256:" + "a" * 64


def docker(argv, **kwargs):
    if argv[:2] == ["docker", "image"]:
        assert argv == ["docker", "image", "inspect", ref]
        if case in ("absent", "denied") or (case == "disappeared" and executed):
            detail = b"permission denied" if case == "denied" else b"No such image: fixture:local"
            return subprocess.CompletedProcess(argv, 1, b"[]", b"Error response from daemon: " + detail + b"\n")
        info = dict(Id=image_id, Os="linux", Architecture="amd64", Config={
            "Entrypoint": ["/usr/local/bin/patroni-entrypoint"],
            "Cmd": ["patroni", "/etc/one-postgres-ha/patroni.yml"],
            "Labels": {"org.opencontainers.image.title": "one-postgres-ha"},
        })
        if case == "replaced" and executed:
            info["Id"] = "sha256:" + "b" * 64
        if case == "entrypoint":
            info["Config"]["Entrypoint"] = None
        return subprocess.CompletedProcess(argv, 0, json.dumps([info]).encode(), b"")

    assert argv[:8] == ["timeout", "--signal=TERM", "--kill-after=5", "30", "docker", "run", "--rm", "--init"]
    assert "--pull=never" in argv and "--read-only" in argv and "--volume" not in argv and "--mount" not in argv
    assert argv[argv.index("--network") + 1] == "none" and argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--security-opt" in argv and "no-new-privileges" in argv
    shell = argv.index("--entrypoint") + 1
    assert argv[shell:shell + 3] == ["/bin/sh", image_id, "-ec"]
    executed.append(True)
    if case == "timeout":
        return subprocess.CompletedProcess(argv, 124)
    # Run the actual shell and Python checks against fixture paths, with a private
    # importlib.metadata search path for the synthetic installed packages.
    args = [s.replace("/usr/", str(image / "usr") + "/").replace("/opt/", str(image / "opt") + "/")
            for s in argv[shell + 3:]]
    args[0] = args[0].replace("files, recipe, packages, legacy =", 'sys.path.insert(0, "dist")\nfiles, recipe, packages, legacy =')
    result = real_run(["/bin/sh", "-ec", *args], **kwargs)
    assert result.returncode in (0, 42), result.stderr
    return result


with tempfile.TemporaryDirectory(prefix="ha-image-probe-") as temp:
    os.chdir(temp)
    root = Path("images/postgres")
    shutil.copytree(ROOT / root, root)
    image = Path(temp) / "image"
    recipe = image / "usr/local/share/one-postgres-ha"
    helpers = image / "usr/local/bin"
    helpers.mkdir(parents=True)
    for name, target in probe["HELPERS"].items():
        shutil.copyfile(root / name, helpers / target)
        (helpers / target).chmod(0o755)
    postgres = image / "usr/lib/postgresql/17/bin/postgres"
    postgres.parent.mkdir(parents=True)
    (postgres.parent / "pg_controldata").symlink_to("/bin/true")
    patroni = image / "opt/patroni/bin"
    patroni.mkdir(parents=True)
    (patroni / "patroni").symlink_to("/bin/true")
    (patroni / "python").symlink_to(sys.executable)
    for lock in root.glob("*.lock"):
        for line in lock.read_text().splitlines():
            if "==" in line:
                package, version = line.split()[0].split("==")
                package = package.split("[")[0].lower().replace("-", "_")
                dist = Path("dist") / (package + ".dist-info")
                dist.mkdir(parents=True)
                (dist / "METADATA").write_text(f"Name: {package}\nVersion: {version}\n")
    # A future recipe change must invalidate legacy images without rotating the exception.
    frozen = "f3907f1dd6ffb7678b2c4886cd0d316ee7030c2ce631ea370680b2f1543ffa95"
    assert probe["LEGACY_RECIPE"] == frozen
    current = hashlib.sha256(b"".join(hashlib.sha256((root / f).read_bytes()).digest() for f in probe["RECIPE"]))
    legacy_result = 0 if current.hexdigest() == frozen else 11
    for case, expected in (("absent", 10), ("denied", 1), ("entrypoint", 11), ("architecture", 11),
                           ("timeout", 1), ("replaced", 1), ("disappeared", 1), ("old-pg", 11),
                           ("legacy", legacy_result), ("legacy-lock", 11),
                           ("current", 0), ("stale-recipe", 11), ("changed-helper", 11), ("patroni", 11)):
        executed = []
        version = "17.11" if case == "old-pg" else "17.12"
        postgres.write_text(f"#!/bin/sh\necho 'postgres (PostgreSQL) {version} (Debian fixture)'\n")
        postgres.chmod(0o755)
        if case == "legacy-lock":
            with (root / "requirements.lock").open("a") as lock:
                lock.write("# changed\n")
        if case == "current":
            recipe.mkdir(parents=True)
            for name in probe["RECIPE"]:
                shutil.copyfile(root / name, recipe / name)
        if case == "stale-recipe":
            (recipe / "Dockerfile").write_text("FROM scratch\n")
        if case == "changed-helper":
            shutil.copyfile(root / "Dockerfile", recipe / "Dockerfile")
            (helpers / "pg-admin").write_text("# changed\n")
        if case == "patroni":
            shutil.copyfile(root / "pg-admin.sh", helpers / "pg-admin")
            Path("dist/patroni.dist-info/METADATA").write_text("Name: patroni\nVersion: 0.0\n")
        with patch.object(subprocess, "run", docker):
            try:
                probe["main"](ref, "source", "aarch64" if case == "architecture" else "x86_64", "17.12", "4.1.5")
                code = 0
            except SystemExit as exc:
                code = exc.code
        assert code == expected, (case, code, expected)
        print("PASS: local image probe", case)
    os.chdir(ROOT)
