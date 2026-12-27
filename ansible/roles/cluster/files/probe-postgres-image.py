"""Local-only PostgreSQL image probe. Exit 10 for absent, 11 for incompatible, 1 for errors."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys


# Only this recipe + locks may accept legacy 17.12 images without embedded build files.
# The four installed scripts are checked separately, including on legacy images.
LEGACY_RECIPE = "f3907f1dd6ffb7678b2c4886cd0d316ee7030c2ce631ea370680b2f1543ffa95"
RECIPE = ("Dockerfile", "build-requirements.lock", "requirements.lock")
HELPERS = {
    "entrypoint.sh": "patroni-entrypoint",
    "healthcheck.sh": "patroni-healthcheck",
    "pg-admin.sh": "pg-admin",
    "source-profiles.sh": "ha-source-profiles",
}


def stop(reason, code=1):
    print(reason)
    sys.exit(code)


def inspect(ref, *, allow_absent=False):
    result = subprocess.run(["docker", "image", "inspect", ref], capture_output=True, timeout=30)
    if result.returncode:
        # A daemon failure must never trigger a build or a registry request.
        if allow_absent and result.returncode == 1 and re.fullmatch(
            rb"Error(?: response from daemon)?: No such (?:image|object): [^\r\n]+", result.stderr.strip()
        ):
            stop("PostgreSQL image is absent locally.", 10)
        stop("Docker image inspection failed.")
    image, = json.loads(result.stdout)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image["Id"]):
        stop("Cannot resolve an immutable PostgreSQL image ID.")
    return image


def source_contract():
    root = Path("images/postgres")
    digests = {name: hashlib.sha256((root / name).read_bytes()).digest() for name in RECIPE}
    legacy = hashlib.sha256(b"".join(digests.values())).hexdigest() == LEGACY_RECIPE
    files = {"/usr/local/bin/" + dest: hashlib.sha256((root / name).read_bytes()).hexdigest()
             for name, dest in HELPERS.items()}
    recipe = {"/usr/local/share/one-postgres-ha/" + name: digest.hex() for name, digest in digests.items()}
    packages = {}
    for lock in RECIPE[1:]:
        for line in (root / lock).read_text().splitlines():
            if line and not line.startswith((" ", "#")):
                name, version = line.split()[0].split("==")
                packages[name.split("[")[0]] = version
    return json.dumps([files, recipe, packages, legacy])


# No secrets, mounts, service access or mutable tags. Only a deliberate exit 42
# means the image is unsuitable; startup errors and timeouts abort preparation.
PROBE = r"""
for binary in /usr/lib/postgresql/17/bin/postgres /usr/lib/postgresql/17/bin/pg_controldata \
    /usr/local/bin/patroni-entrypoint /usr/local/bin/patroni-healthcheck /usr/local/bin/pg-admin /opt/patroni/bin/patroni; do
    [ -x "$binary" ] || exit 42
done
version=$(/usr/lib/postgresql/17/bin/postgres --version)
case "$version" in
    'postgres (PostgreSQL) 17.'[0-9]*) ;;
    *) exit 42 ;;
esac
[ "$1" = source ] || exit 0
case "$version" in
    "postgres (PostgreSQL) $2"|"postgres (PostgreSQL) $2 "*) ;;
    *) exit 42 ;;
esac
[ -x /opt/patroni/bin/python ] || exit 42
/opt/patroni/bin/python -I -B -c '
import hashlib, importlib.metadata as meta, json, pathlib, sys
files, recipe, packages, legacy = json.loads(sys.argv[1])
if pathlib.Path("/usr/local/share/one-postgres-ha").exists() or not legacy:
    files.update(recipe)
for path, expected in files.items():
    file = pathlib.Path(path)
    if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != expected:
        sys.exit(42)
packages["patroni"] = sys.argv[2]
try:
    if any(meta.version(name) != version for name, version in packages.items()):
        sys.exit(42)
except meta.PackageNotFoundError:
    sys.exit(42)
' "$4" "$3"
"""


def main(ref, mode, arch, postgres, patroni):
    image = inspect(ref, allow_absent=True)
    if image["Os"] != "linux" or image["Architecture"] != {"x86_64": "amd64", "aarch64": "arm64"}[arch]:
        stop("PostgreSQL image platform differs from the node.", 11)
    contract = ""
    if mode == "source":
        config = image["Config"]
        if (config.get("Entrypoint") != ["/usr/local/bin/patroni-entrypoint"]
                or config.get("Cmd") != ["patroni", "/etc/one-postgres-ha/patroni.yml"]
                or (config.get("Labels") or {}).get("org.opencontainers.image.title") != "one-postgres-ha"):
            stop("PostgreSQL image startup configuration differs.", 11)
        contract = source_contract()
    elif mode != "prebuilt":
        stop("Unsupported image mode.")
    result = subprocess.run([
        "timeout", "--signal=TERM", "--kill-after=5", "30", "docker", "run", "--rm", "--init",
        "--pull=never", "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt",
        "no-new-privileges", "--user", "999:999", "--memory", "128m", "--cpus", "0.5",
        "--entrypoint", "/bin/sh", image["Id"], "-ec", PROBE, "probe", mode, postgres, patroni, contract,
    ], capture_output=True)
    if result.returncode not in (0, 42):
        stop("Isolated PostgreSQL image probe failed or timed out.")
    if inspect(ref)["Id"] != image["Id"]:
        stop("PostgreSQL image changed during verification.")
    if result.returncode == 42:
        stop("PostgreSQL image binaries, helpers or build inputs differ.", 11)
    print("Verified local PostgreSQL image " + image["Id"])


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired):
        stop("Cannot verify Docker metadata or locked PostgreSQL inputs.")
