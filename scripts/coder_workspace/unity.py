"""Unity CLI sign-in and licence activation on workers."""
from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile

from coder_workspace.guests import Guest

UNITY_AUTH_ROOTS = (
    ".config/unity-cli", ".local/share/unity-cli",
    ".config/Unity", ".local/share/Unity",
    ".config/unity3d", ".local/share/unity3d", ".unity",
    # Unity CLI 1.x keeps its session in the Hub account store and plain-file keyring.
    ".config/unityhub", ".local/share/UnityAuthBroker", ".local/share/unity-keyring",
)
UNITY_AUTH_FILES = (
    ".config/unityhub/accounts.db",
    ".config/unityhub/Settings",
    ".config/unityhub/user-settings.json",
    ".config/unityhub/languageConfig.json",
    ".config/unity3d/Unity/config/production.json",
    ".local/share/unity-keyring/credentials.json",
    ".local/share/unity-keyring/insecure-storage",
)
UNITY_AUTH_DIR_ALLOWLIST = (
    ".local/share/unity-keyring",
    ".config/unity-cli",
    ".local/share/unity-cli",
)
UNITY_PERSONAL_PRODUCTS = frozenset({"Unity Personal", "Asset Store"})


def combine_process_output(proc: subprocess.CompletedProcess) -> str:
    parts = []
    for stream in (proc.stderr, proc.stdout):
        if isinstance(stream, bytes):
            text = stream.decode("utf-8", "replace").strip()
        elif isinstance(stream, str):
            text = stream.strip()
        else:
            text = ""
        if text:
            parts.append(text)
    return "\n".join(parts)


def parse_license_products(output: str) -> list[str]:
    products: list[str] = []
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return products
    start = 1 if lines[0].lower().startswith("product\t") else 0
    for line in lines[start:]:
        cols = line.split("\t")
        if cols and cols[0].strip():
            products.append(cols[0].strip())
    return products


def unpack_script() -> str:
    roots_literal = repr(UNITY_AUTH_ROOTS)
    return f"""
import io, os, pathlib, sys, tarfile, tempfile
os.umask(0o077)
home = pathlib.Path.home().resolve()
roots = {roots_literal}

def assert_no_symlinks(rel_parts):
    cur = home
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise RuntimeError(f"refusing to traverse symlink in Unity auth path: {{cur}}")

entries = []
with tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read()), mode="r") as tf:
    for member in tf.getmembers():
        if not member.isfile():
            raise RuntimeError("unsafe non-file entry in Unity auth bundle")
        rel = pathlib.PurePosixPath(member.name)
        posix = rel.as_posix().removeprefix("./")
        rel = pathlib.PurePosixPath(posix)
        if rel.is_absolute() or ".." in rel.parts:
            raise RuntimeError("unsafe path in Unity auth bundle")
        matched_root = next((r for r in roots if posix.startswith(r + "/")), None)
        if matched_root is None:
            raise RuntimeError("unsafe path outside Unity auth roots")
        assert_no_symlinks(rel.parts)
        root_dir = (home / matched_root).resolve()
        dest = (home / posix).resolve()
        if not dest.is_relative_to(root_dir) or not dest.is_relative_to(home):
            raise RuntimeError("unsafe path outside Unity auth root")
        data = tf.extractfile(member).read()
        entries.append((rel, dest, data))

for rel, dest, data in entries:
    assert_no_symlinks(rel.parts)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dest.parent, prefix=dest.name + ".", suffix=".tmp", delete=False
        ) as fh:
            tmp_name = fh.name
            os.chmod(tmp_name, 0o600)
            fh.write(data)
        if dest.suffix == ".db" or data.startswith(b"SQLite format 3\\x00"):
            for sidecar in ("-wal", "-shm", "-journal"):
                stale = dest.with_name(dest.name + sidecar)
                if stale.exists() or stale.is_symlink():
                    stale.unlink()
        os.replace(tmp_name, dest)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)

seal_parts = (".local", "share", "UnityAuthBroker")
cur = home
seal_safe = True
for part in seal_parts:
    cur = cur / part
    if cur.is_symlink():
        seal_safe = False
        break
if seal_safe:
    stale_seal = cur / "token-store.seal"
    if stale_seal.exists() or stale_seal.is_symlink():
        stale_seal.unlink()
"""


def pack_script() -> str:
    files_literal = repr(UNITY_AUTH_FILES)
    dirs_literal = repr(UNITY_AUTH_DIR_ALLOWLIST)
    return f"""
import io, os, pathlib, sqlite3, sys, tarfile, tempfile, time
os.umask(0o077)
home = pathlib.Path.home().resolve()
allow_files = {files_literal}
allow_dirs = {dirs_literal}
excluded_suffixes = (".log", "-wal", "-shm", "-journal", ".seal", ".lock", ".ulf")

def has_symlink_ancestor(path):
    rel = path.relative_to(home)
    cur = home
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False

candidates = {{}}
for rel in allow_files:
    path = home / rel
    if path.exists() and not has_symlink_ancestor(path) and path.is_file():
        candidates[rel] = path
for rel in allow_dirs:
    base = home / rel
    if not base.exists() or has_symlink_ancestor(base) or not base.is_dir():
        continue
    for path in sorted(base.rglob("*")):
        if not path.is_file() or has_symlink_ancestor(path):
            continue
        sub = path.relative_to(home).as_posix()
        if sub.endswith(excluded_suffixes):
            continue
        candidates[sub] = path

buf = io.BytesIO()
with tempfile.TemporaryDirectory() as tmpdir, tarfile.open(fileobj=buf, mode="w") as tf:
    for idx, sub in enumerate(sorted(candidates)):
        path = candidates[sub]
        with path.open("rb") as fh:
            header = fh.read(16)
            if header == b"SQLite format 3\\x00":
                snap_path = pathlib.Path(tmpdir) / f"snap-{{idx}}.db"
                deadline = time.monotonic() + 10.0
                def _check_deadline(status, remaining, total):
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"timed out snapshotting SQLite database {{sub}}")
                src = None
                dst = None
                try:
                    src = sqlite3.connect(str(path), timeout=5.0)
                    dst = sqlite3.connect(str(snap_path))
                    src.backup(dst, pages=64, progress=_check_deadline)
                except (sqlite3.Error, TimeoutError) as error:
                    raise RuntimeError(f"failed to snapshot SQLite database {{sub}}: {{error}}") from error
                finally:
                    if dst is not None:
                        dst.close()
                    if src is not None:
                        src.close()
                payload = snap_path.read_bytes()
            else:
                payload = header + fh.read()
        info = tarfile.TarInfo(sub)
        info.size = len(payload)
        info.mode = 0o600
        tf.addfile(info, io.BytesIO(payload))
sys.stdout.buffer.write(buf.getvalue())
"""


def validate_auth_bundle(raw: bytes) -> int:
    """Ensure a Unity CLI auth tar contains only regular files under UNITY_AUTH_ROOTS."""
    if not raw:
        return 0
    count = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                raise RuntimeError(f"Unsafe non-file entry in Unity auth bundle: {member.name!r}")
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts:
                raise RuntimeError(f"Unsafe path in Unity auth bundle: {member.name!r}")
            posix = rel.as_posix().removeprefix("./")
            if not any(posix.startswith(root + "/") for root in UNITY_AUTH_ROOTS):
                raise RuntimeError(f"Unexpected path outside Unity auth roots: {member.name!r}")
            count += 1
    return count


def _cache_auth_bundle(guest: Guest, bundle: Path, *, announce: bool = True) -> None:
    name = guest.machine.name
    try:
        packed = subprocess.run(
            guest.ssh() + [guest.command_line(guest.python_command(pack_script()))],
            capture_output=True, check=True, timeout=60,
        ).stdout
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Failed to pack Unity CLI auth state on {name}: {combine_process_output(error)}") from error
    if validate_auth_bundle(packed) > 0:
        tmp = bundle.with_suffix(".tmp")
        tmp.write_bytes(packed)
        tmp.chmod(0o600)
        os.replace(tmp, bundle)
        if announce:
            print(f"Cached Unity CLI auth state to {bundle} (mode 0600)", flush=True)
    elif announce:
        print("warning: no Unity CLI auth files found to cache", file=sys.stderr, flush=True)


def _replay_auth_bundle(guest: Guest, bundle: Path) -> None:
    name = guest.machine.name
    data = bundle.read_bytes()
    if validate_auth_bundle(data) == 0:
        raise RuntimeError(f"Cached Unity auth bundle at {bundle} is empty; run with --login")
    try:
        subprocess.run(
            guest.ssh() + [guest.command_line(guest.python_command(unpack_script()))],
            input=data, capture_output=True, check=True, timeout=60,
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Failed to unpack Unity auth bundle on {name}: {combine_process_output(error)}") from error


def return_license(guest: Guest) -> None:
    """Return a returnable seat and remove the worker's Unity session."""
    name = guest.machine.name
    if not guest.has_unity_cli():
        guest.clear_unity_session()
        print(f"{name}: cleared worker Unity session (Unity CLI not installed)")
        return
    returned = guest.unity(["license", "return", "-y"], capture_output=True)
    if returned.returncode == 0:
        guest.clear_unity_session()
        print(f"{name}: returned Unity license and cleared worker Unity session")
        return
    detail = combine_process_output(returned)
    status = guest.unity(["license", "status"], capture_output=True)
    if status.returncode == 4:
        guest.clear_unity_session()
        print(f"{name}: no active Unity license; cleared worker Unity session")
        return
    products = parse_license_products(status.stdout) if status.returncode == 0 else []
    if (products and set(products).issubset(UNITY_PERSONAL_PRODUCTS)
            and "Personal licenses, can't be returned" in detail):
        guest.clear_unity_session()
        print(f"{name}: Unity Personal license cannot be returned remotely; cleared worker Unity session")
        return
    raise RuntimeError(
        f"Failed to return Unity license on {name} (exit {returned.returncode}); "
        f"keeping worker Unity session for retry.\n{detail}"
    )


def create_activation_request(guest: Guest, unity_dir: Path, output: str | None) -> None:
    """Save an offline .alf activation request produced by the worker's editor."""
    if guest.name != "linux":
        raise RuntimeError(f"--create-alf is not supported on {guest.name} workers; use a Linux worker or --login")
    name = guest.machine.name
    stage = guest.remote(["mktemp", "-d", "/tmp/unity-alf-XXXXXXXX"], capture_output=True).stdout.strip()
    try:
        alf_log = stage + "/unity-alf.log"
        guest.remote(["bash", "-c",
            f"cd {shlex.quote(stage)} && (unity-editor -batchmode -nographics -createManualActivationFile -logfile {shlex.quote(alf_log)} || true)"])
        found = guest.remote(["bash", "-c", f"ls -1 {shlex.quote(stage)}/*.alf 2>/dev/null | head -n 1"],
                             capture_output=True).stdout.strip()
        if not found:
            log_tail = guest.remote(["bash", "-c", f"tail -n 30 {shlex.quote(alf_log)} 2>/dev/null || true"],
                                    capture_output=True).stdout
            raise RuntimeError(f"Unity did not produce a .alf file:\n{log_tail}")
        target = Path(output).expanduser() if output else (unity_dir / Path(found).name)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = guest.remote(["base64", found], capture_output=True).stdout
        target.write_bytes(base64.b64decode("".join(data.split())))
        target.chmod(0o600)
    finally:
        guest.remote(["rm", "-rf", stage])
    print(f"Saved Unity activation request to {target}")
    print("Offline .alf/.ulf activation is Enterprise/Industry only; for Personal seats run:")
    print(f"  coder-{guest.machine.provider} authorize-unity {name} --login")


def install_license_file(guest: Guest, license_path: str) -> None:
    source = Path(license_path).expanduser()
    if not source.is_file():
        raise RuntimeError(f"Unity license file not found at {source}")
    guest.install_unity_license(source.read_bytes())
    print(f"{guest.machine.name}: delivered private Unity license from {source} (mode 0600)")


def activate_personal(guest: Guest, unity_dir: Path, *, login: bool = False) -> None:
    """Activate a Personal seat, signing in or reusing an existing Unity CLI session."""
    name = guest.machine.name
    login_command = f"coder-{guest.machine.provider} authorize-unity {name} --login"
    if not guest.has_unity_cli():
        raise RuntimeError(
            f"Unity CLI not found on {name}. Bake a `unity` executable into the image's PATH "
            "or pass --license FILE for an Enterprise .ulf."
        )
    bundle = unity_dir / "auth-bundle.tar"
    # Without a copyable session, only this worker's own earlier sign-in can be reused.
    replay = guest.can_copy_unity_session and not login and bundle.is_file()
    sign_in = login or (guest.can_copy_unity_session and not replay)
    if sign_in:
        print(f"{name}: starting Unity CLI browser sign-in (open the printed URL on your laptop)...", flush=True)
        guest.unity(["auth", "login", "--insecure-storage"], extra_env=("BROWSER=true",),
                    runtime_max_sec=600, check=True)
        if guest.can_copy_unity_session:
            _cache_auth_bundle(guest, bundle)
    else:
        if replay:
            _replay_auth_bundle(guest, bundle)
        status = guest.unity(["auth", "status"], capture_output=True)
        if status.returncode != 0:
            detail = combine_process_output(status)
            problem = (f"Cached Unity session was rejected on {name}; re-authenticate with:" if replay else
                       f"{name} has no Unity session, and {guest.name} workers cannot reuse one from another "
                       "worker; ask the user to sign in with:")
            raise RuntimeError(f"{problem}\n  {login_command}" + (f"\n{detail}" if detail else ""))

    guest.unity(["license", "activate", "--personal", "--accept-eula"], check=True)
    guest.unity(["license", "status"], check=True)
    if replay:
        try:
            _cache_auth_bundle(guest, bundle, announce=False)
        except Exception as error:
            print(f"warning: could not refresh cached Unity auth bundle from {name}: {error}", file=sys.stderr)
    print(f"{name}: Unity Personal license activated")
