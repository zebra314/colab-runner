import codecs
from datetime import datetime
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
from typing import Any

from .config import RunnerConfig
from .discord import notify_discord

_POLL_MARKER = "COLAB_RUNNER_POLL:"
_POLL_INTERVAL = 60.0
_SHORT_EXEC_TIMEOUT = 30
_LOCAL_PROC_TIMEOUT = 60
_DOWNLOAD_RETRY_DELAY = 10.0

_PLAINTEXT_KEYRING_BACKEND = "keyrings.alt.file.PlaintextKeyring"
_COLAB_KEYRING_SERVICE = "google-colab-cli"
_COLAB_KEYRING_USER = "oauth_token"
_KEYRING_PROBE_TIMEOUT = 1.0
_keyring_configured = False


def _ensure_secure_plaintext_keyring(keyring_obj: Any) -> None:
    file_path = Path(keyring_obj.file_path)
    file_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        file_path.parent.chmod(0o700)
    except OSError:
        pass
    if not file_path.exists():
        fd = os.open(file_path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    else:
        try:
            file_path.chmod(0o600)
        except OSError:
            pass


def _use_plaintext_keyring(keyring_obj: Any) -> None:
    try:
        _ensure_secure_plaintext_keyring(keyring_obj)
    except Exception:
        pass
    os.environ["PYTHON_KEYRING_BACKEND"] = _PLAINTEXT_KEYRING_BACKEND


def _probe_linux_keyring_unlocked() -> bool:
    from contextlib import closing
    import keyring
    from keyring.backends.fail import Keyring as FailKeyring
    from keyrings.alt.file import PlaintextKeyring

    backend = keyring.get_keyring()
    backends = list(getattr(backend, "backends", (backend,)))
    if not backends:
        return False

    primary = backends[0]
    if isinstance(primary, (FailKeyring, PlaintextKeyring)):
        return False
    if type(primary).__module__.startswith("keyrings.alt"):
        return False

    if type(primary).__module__.startswith("keyring.backends.SecretService"):
        import secretstorage

        with closing(secretstorage.dbus_init()) as conn:
            collection = secretstorage.Collection(conn)
            if collection.is_locked():
                return False

    return True


def _is_linux_keyring_unlocked() -> bool:
    result = [False]

    def _worker() -> None:
        try:
            result[0] = _probe_linux_keyring_unlocked()
        except Exception:
            result[0] = False

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout=_KEYRING_PROBE_TIMEOUT)
    if thread.is_alive():
        return False
    return result[0]


def _configure_keyring_env() -> None:
    global _keyring_configured
    if _keyring_configured:
        return
    _keyring_configured = True

    if os.environ.get("PYTHON_KEYRING_BACKEND"):
        return
    if not sys.platform.startswith("linux"):
        return

    try:
        from keyrings.alt.file import PlaintextKeyring
    except ImportError:
        return

    try:
        plaintext_kr = PlaintextKeyring()
    except Exception:
        return

    try:
        if plaintext_kr.get_password(_COLAB_KEYRING_SERVICE, _COLAB_KEYRING_USER):
            _use_plaintext_keyring(plaintext_kr)
            return
    except Exception:
        pass

    is_ssh = any(os.environ.get(k) for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))
    has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if is_ssh or not has_display or not _is_linux_keyring_unlocked():
        _use_plaintext_keyring(plaintext_kr)


def _colab_bin() -> str:
    _configure_keyring_env()
    sibling = Path(sys.executable).parent / "colab"
    if sibling.is_file():
        return str(sibling)
    found = shutil.which("colab")
    if found:
        return found
    return "colab"


def _log(msg: str) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def _session_state(session: str) -> str:
    try:
        result = subprocess.run(
            [_colab_bin(), "status", "-s", session],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_LOCAL_PROC_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return "unreachable"
    if result.returncode != 0:
        return "unreachable"
    pattern = rf"^\[{re.escape(session)}\] "
    if any(re.search(pattern, line) for line in result.stdout.splitlines()):
        return "exists"
    return "missing"


def _session_exists(session: str) -> bool:
    return _session_state(session) == "exists"


def check_sessions() -> int:
    colab = _colab_bin()
    print("=== Colab Sessions ===", flush=True)
    stdout_chunks: list[str] = []
    with subprocess.Popen(
        [colab, "sessions"],
        stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    ) as sessions_proc:
        assert sessions_proc.stdout is not None
        fd = sessions_proc.stdout.fileno()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            chunk = os.read(fd, 1024)
            if not chunk:
                tail = decoder.decode(b"", final=True)
                if tail:
                    stdout_chunks.append(tail)
                    print(tail, end="", flush=True)
                break
            text = decoder.decode(chunk)
            if text:
                stdout_chunks.append(text)
                print(text, end="", flush=True)
    sessions_stdout = "".join(stdout_chunks)
    if sessions_stdout and not sessions_stdout.endswith("\n"):
        print(flush=True)

    if any(
        re.search(r"^\[\?\] [^ ]+ \| Hardware:", line)
        for line in sessions_stdout.splitlines()
    ):
        print("\nWARNING: Orphan session detected!", flush=True)

    print("\n=== Kernel Status ===", flush=True)
    subprocess.run([colab, "status"], check=False)

    print("\n=== Compute Usage ===", flush=True)
    return subprocess.call([colab, "usage"])


def start_session(
    session: str,
    gpu: str = "A100",
    retry: int = 60,
    project_root: Path | None = None,
) -> None:
    if _session_exists(session):
        print(f"Session '{session}' already exists.", flush=True)
        return

    colab = _colab_bin()
    while True:
        rc = subprocess.call([colab, "new", "-s", session, "--gpu", gpu])
        if rc == 0:
            break
        _log(f"No {gpu} yet, retrying in {retry}s.")
        time.sleep(retry)
        if _session_exists(session):
            break

    _log(f"Started '{session}'.")
    notify_discord(f"🥣 [{session}] Got a {gpu}.", project_root=project_root)


def stop_session(session: str) -> int:
    return subprocess.call([_colab_bin(), "stop", "-s", session])


def ssh_session(session: str) -> None:
    colab = _colab_bin()
    os.execvp(colab, [colab, "ssh", "-s", session])


def _is_excluded(rel_posix: str, patterns: list[str]) -> bool:
    parts = rel_posix.split("/")
    for pat in patterns:
        clean = pat.rstrip("/")
        if fnmatch.fnmatch(rel_posix, clean):
            return True
        if "/" in clean and rel_posix.startswith(f"{clean}/"):
            return True
        if any(fnmatch.fnmatch(part, clean) for part in parts):
            return True
    return False


def build_package_archive(cfg: RunnerConfig, archive_path: Path) -> list[str]:
    scripts = list(
        dict.fromkeys(script for stage in cfg.sequence for script in stage)
    )
    if not scripts:
        raise ValueError("No scripts configured in sequence.")

    root = cfg.project_root
    for script in scripts:
        if not (root / script).is_file():
            raise FileNotFoundError(f"Script not found: {root / script}")

    if not (root / "pyproject.toml").is_file():
        raise FileNotFoundError(f"pyproject.toml not found in {root}")

    candidates: list[str] = ["pyproject.toml"]
    if (root / "uv.lock").is_file():
        candidates.append("uv.lock")
    if (root / "README.md").is_file():
        candidates.append("README.md")
    pyproject_data = tomllib.loads(
        (root / "pyproject.toml").read_text(encoding="utf-8")
    )
    readme_entry = pyproject_data.get("project", {}).get("readme")
    readme_rel = (
        readme_entry
        if isinstance(readme_entry, str)
        else readme_entry.get("file")
        if isinstance(readme_entry, dict)
        else None
    )
    if isinstance(readme_rel, str) and (root / readme_rel).is_file():
        candidates.append(readme_rel)
    for inc in cfg.include:
        if not (root / inc).exists():
            raise FileNotFoundError(f"Included path not found: {root / inc}")
        candidates.append(inc)
    candidates.extend(scripts)

    added_files: set[str] = set()
    with tarfile.open(archive_path, "w:gz") as tar:
        for rel_target in candidates:
            target_path = (root / rel_target).resolve()
            if target_path.is_file():
                rel_posix = target_path.relative_to(root).as_posix()
                if rel_posix not in added_files and not _is_excluded(rel_posix, cfg.exclude):
                    tar.add(target_path, arcname=rel_posix)
                    added_files.add(rel_posix)
            elif target_path.is_dir():
                for sub in sorted(target_path.rglob("*")):
                    if not sub.is_file():
                        continue
                    rel_posix = sub.relative_to(root).as_posix()
                    if rel_posix in added_files or _is_excluded(rel_posix, cfg.exclude):
                        continue
                    tar.add(sub, arcname=rel_posix)
                    added_files.add(rel_posix)

    return sorted(added_files)


def _render_worker_script(
    cfg: RunnerConfig,
    remote_tar_rel: str,
    run_id: str,
) -> str:
    remote_root = f"/content/{cfg.project_slug}"
    remote_tar = f"/content/{Path(remote_tar_rel).name}"
    staging_dir = "/content/_colab_runner_results"
    archive_name = f"{cfg.session}-{run_id}"

    return f"""import os
import shutil
import signal
import subprocess
import tarfile
import time
import traceback
from pathlib import Path

os.environ["MPLBACKEND"] = "Agg"

timeout = {cfg.timeout!r}
deadline = (time.monotonic() + timeout) if timeout > 0 else None

root = Path({remote_root!r})
outputs = {cfg.outputs!r}
stages = {cfg.sequence!r}
staging = Path({staging_dir!r})
log_path = staging / "run.log"
events_path = staging / "events.log"
archive_name = {archive_name!r}
archive_path = Path(f"/content/{{archive_name}}.tar.gz")
done_path = Path("/content/done")

def terminate_procs(procs, grace=5.0):
    active = [p for p in procs if p.poll() is None]
    if not active:
        return
    for p in active:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    wait_until = time.monotonic() + grace
    while time.monotonic() < wait_until and any(p.poll() is None for p in active):
        time.sleep(0.1)
    for p in active:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for p in active:
        p.wait()

ok = False
try:
    with (
        open(log_path, "w", encoding="utf-8") as log,
        open(events_path, "w", encoding="utf-8") as events,
    ):
        def emit(msg):
            print(msg, file=log, flush=True)
            print(msg, file=events, flush=True)

        def run_stage(items):
            runs = []
            results = {{}}
            timed_out = False
            try:
                for label, cmd in items:
                    emit(f"Starting {{label}}")
                    proc = subprocess.Popen(
                        cmd,
                        cwd=root,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                    runs.append((label, proc))

                while True:
                    for label, proc in runs:
                        if label not in results and proc.poll() is not None:
                            results[label] = proc.returncode
                            emit(f"{{label}} exit code: {{proc.returncode}}")
                    if len(results) == len(runs):
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        timed_out = True
                        emit(f"Timeout ({{timeout}}s) reached. Terminating running processes...")
                        break
                    time.sleep(0.2)
            finally:
                terminate_procs([p for _, p in runs])
                for label, proc in runs:
                    if label not in results:
                        results[label] = proc.wait()
                        emit(f"{{label}} exit code: {{results[label]}}")

            if timed_out:
                raise TimeoutError(f"Experiment timed out after {{timeout}}s")
            failed = [label for label, code in results.items() if code != 0]
            if failed:
                emit(f"Failed: {{failed}}")
                raise RuntimeError(f"Experiment failed: {{failed}}")

        root.mkdir(parents=True, exist_ok=True)
        for child in list(root.iterdir()):
            if child.name == ".venv":
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()

        with tarfile.open({remote_tar!r}) as archive:
            archive.extractall(root, filter="data")

        for rel_out in outputs:
            out_path = root / rel_out
            if out_path.suffix:
                out_path.parent.mkdir(parents=True, exist_ok=True)
            else:
                out_path.mkdir(parents=True, exist_ok=True)

        run_stage([("uv sync", ["uv", "sync"])])
        for stage in stages:
            run_stage([
                (t, ["uv", "run", "--no-sync", "python", "-u", str(root / t)])
                for t in stage
            ])
        emit("All scripts completed successfully.")
        ok = True
except BaseException:
    with open(log_path, "a", encoding="utf-8") as log:
        traceback.print_exc(file=log)
finally:
    with tarfile.open(archive_path, "w:gz") as archive:
        if log_path.is_file():
            archive.add(log_path, arcname=f"{{archive_name}}/run.log")
        for rel_out in outputs:
            out_path = root / rel_out
            if out_path.exists():
                archive.add(out_path, arcname=f"{{archive_name}}/{{rel_out}}")
    done_path.write_text("0" if ok else "1", encoding="utf-8")
"""


def _render_launch_payload(
    cfg: RunnerConfig,
    remote_tar_rel: str,
    run_id: str,
) -> str:
    worker_code = _render_worker_script(
        cfg, remote_tar_rel=remote_tar_rel, run_id=run_id
    )
    return f"""import shutil
import subprocess
import sys
from pathlib import Path

staging = Path("/content/_colab_runner_results")
if staging.exists():
    shutil.rmtree(staging)
staging.mkdir(parents=True, exist_ok=True)
Path("/content/done").unlink(missing_ok=True)

worker_path = staging / "worker.py"
worker_path.write_text({worker_code!r}, encoding="utf-8")

subprocess.Popen(
    [sys.executable, "-u", str(worker_path)],
    cwd="/content",
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
    close_fds=True,
)
"""


def _render_poll_payload(offset: int) -> str:
    return f"""import json
from pathlib import Path

offset = {offset!r}
events_path = Path("/content/_colab_runner_results/events.log")
done_path = Path("/content/done")

done = done_path.read_text(encoding="utf-8").strip() if done_path.is_file() else None
events_text = ""
if events_path.is_file():
    raw = events_path.read_bytes()
    if offset < len(raw):
        events_text = raw[offset:].decode("utf-8", errors="replace")
        offset = len(raw)

print({_POLL_MARKER!r} + json.dumps({{"offset": offset, "events": events_text, "done": done}}), flush=True)
"""


def _poll_until_done(colab: str, session: str) -> tuple[bool, bool]:
    cmd = [colab, "exec", "-s", session, "--timeout", str(_SHORT_EXEC_TIMEOUT)]
    offset = 0
    consecutive_failures = 0
    first_check = True

    while True:
        poll_interval = float(_POLL_INTERVAL)
        time.sleep(min(2.0, poll_interval) if first_check else poll_interval)
        first_check = False

        poll_data = None
        try:
            proc = subprocess.run(
                cmd,
                input=_render_poll_payload(offset),
                capture_output=True,
                text=True,
                timeout=_LOCAL_PROC_TIMEOUT,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if line.startswith(_POLL_MARKER):
                        poll_data = json.loads(line[len(_POLL_MARKER) :])
                        break
        except (subprocess.TimeoutExpired, ValueError):
            poll_data = None

        if poll_data is None:
            consecutive_failures += 1
            if consecutive_failures >= 3 and _session_state(session) == "missing":
                _log(f"Session '{session}' no longer exists on Colab.")
                return False, False
            _log(
                f"Poll check failed (attempt {consecutive_failures}), "
                f"retrying in {poll_interval:.0f}s..."
            )
            continue

        consecutive_failures = 0
        offset = int(poll_data.get("offset", offset))
        events_text = poll_data.get("events", "")
        if events_text:
            print(
                events_text,
                end="" if events_text.endswith("\n") else "\n",
                flush=True,
            )

        done = poll_data.get("done")
        if done is not None:
            return done == "0", True


def _download_results(
    colab: str,
    session: str,
    remote_archive: str,
    local_result_tar: Path,
    retries: int = 3,
) -> bool:
    cmd = [colab, "download", "-s", session, remote_archive, str(local_result_tar)]
    for attempt in range(1, retries + 1):
        local_result_tar.unlink(missing_ok=True)
        if subprocess.call(cmd) == 0 and local_result_tar.is_file():
            return True
        if attempt < retries:
            delay = float(_DOWNLOAD_RETRY_DELAY)
            _log(
                f"Download attempt {attempt}/{retries} failed, "
                f"retrying in {delay:.0f}s..."
            )
            time.sleep(delay)
    local_result_tar.unlink(missing_ok=True)
    return False


def run_experiment(cfg: RunnerConfig, dry_run: bool = False) -> int:
    colab = _colab_bin()
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")

    with tempfile.TemporaryDirectory() as tmp_dir:
        local_tar = Path(tmp_dir) / f"{cfg.session}.tar.gz"
        packed_files = build_package_archive(cfg, local_tar)
        size_mb = local_tar.stat().st_size / (1024 * 1024)
        _log(
            f"Packaged {len(packed_files)} files ({size_mb:.2f} MB) for session '{cfg.session}'."
        )

        if dry_run:
            print(
                json.dumps(
                    {
                        "project_root": str(cfg.project_root),
                        "config_path": str(cfg.config_path),
                        "session": cfg.session,
                        "gpu": cfg.gpu,
                        "timeout": cfg.timeout,
                        "outputs": cfg.outputs,
                        "sequence": cfg.sequence,
                        "packed_files": packed_files,
                    },
                    indent=2,
                )
            )
            return 0

        start_session(
            session=cfg.session,
            gpu=cfg.gpu,
            retry=cfg.retry,
            project_root=cfg.project_root,
        )

        run_ok = False
        try:
            remote_tar_rel = f"content/{cfg.project_slug}.tar.gz"
            upload_ok = (
                subprocess.call(
                    [colab, "upload", "-s", cfg.session, str(local_tar), remote_tar_rel]
                )
                == 0
            )
            local_tar.unlink(missing_ok=True)
            if upload_ok:
                launch_proc = subprocess.run(
                    [
                        colab,
                        "exec",
                        "-s",
                        cfg.session,
                        "--timeout",
                        str(_SHORT_EXEC_TIMEOUT),
                    ],
                    input=_render_launch_payload(
                        cfg, remote_tar_rel=remote_tar_rel, run_id=run_id
                    ),
                    text=True,
                    timeout=_LOCAL_PROC_TIMEOUT,
                )
                if launch_proc.returncode == 0:
                    notify_discord(
                        f"👨‍🍳 [{cfg.session}] Let's cook!",
                        project_root=cfg.project_root,
                    )
                    remote_ok, ready_to_download = _poll_until_done(
                        colab, cfg.session
                    )
                    dl_ok = False
                    if ready_to_download:
                        results_dir = cfg.project_root / "results"
                        results_dir.mkdir(parents=True, exist_ok=True)
                        archive_filename = f"{cfg.session}-{run_id}.tar.gz"
                        local_result_tar = results_dir / archive_filename
                        dl_ok = _download_results(
                            colab,
                            cfg.session,
                            remote_archive=f"/content/{archive_filename}",
                            local_result_tar=local_result_tar,
                        )
                    run_ok = remote_ok and dl_ok
        finally:
            stop_session(cfg.session)

    if run_ok:
        notify_discord(
            f"🍲 [{cfg.session}] Experiments served.", project_root=cfg.project_root
        )
        return 0

    notify_discord(
        f"🔥 [{cfg.session}] Something's burning.", project_root=cfg.project_root
    )
    return 1
