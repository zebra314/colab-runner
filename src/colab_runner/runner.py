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
import time
import tomllib

from .config import RunnerConfig
from .discord import notify_discord


def _colab_bin() -> str:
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


def _session_exists(session: str) -> bool:
    result = subprocess.run(
        [_colab_bin(), "status", "-s", session],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False
    pattern = rf"^\[{re.escape(session)}\] "
    return any(re.search(pattern, line) for line in result.stdout.splitlines())


def check_sessions() -> int:
    colab = _colab_bin()
    print("=== Colab Sessions ===", flush=True)
    sessions_proc = subprocess.run([colab, "sessions"], capture_output=True, text=True)
    if sessions_proc.stdout:
        print(sessions_proc.stdout, end="" if sessions_proc.stdout.endswith("\n") else "\n", flush=True)
    if sessions_proc.stderr:
        print(sessions_proc.stderr, file=sys.stderr, flush=True)

    if any(
        re.search(r"^\[\?\] [^ ]+ \| Hardware:", line)
        for line in sessions_proc.stdout.splitlines()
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


def _render_remote_payload(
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
import subprocess
import tarfile
from pathlib import Path

os.environ["MPLBACKEND"] = "Agg"

root = Path({remote_root!r})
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

subprocess.run(
    ["uv", "sync", *{cfg.uv_sync_args!r}],
    cwd=root,
    check=True,
)

outputs = {cfg.outputs!r}
for rel_out in outputs:
    out_path = root / rel_out
    if out_path.suffix:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_path.mkdir(parents=True, exist_ok=True)

stages = {cfg.sequence!r}
staging = Path({staging_dir!r})
if staging.exists():
    shutil.rmtree(staging)
staging.mkdir(parents=True, exist_ok=True)
log_path = staging / "run.log"

def run_scripts(targets, log):
    runs = []
    results = {{}}
    try:
        for target in targets:
            print(f"Starting {{target}}", file=log, flush=True)
            process = subprocess.Popen(
                ["uv", "run", "--no-sync", "python", "-u", str(root / target)],
                cwd=root,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            runs.append((target, process))
    finally:
        for target, process in runs:
            results[target] = process.wait()
            message = f"{{target}} exit code: {{results[target]}}"
            print(message, file=log, flush=True)
            print(message, flush=True)
    return results

failed = []
try:
    with open(log_path, "w", encoding="utf-8") as log:
        for stage in stages:
            results = run_scripts(stage, log)
            failed.extend(target for target, code in results.items() if code != 0)
            if failed:
                break
        status_msg = f"Failed scripts: {{failed}}" if failed else "All scripts completed successfully."
        print(status_msg, file=log, flush=True)
finally:
    archive_name = {archive_name!r}
    archive_path = Path(f"/content/{{archive_name}}.tar.gz")
    with tarfile.open(archive_path, "w:gz") as archive:
        if log_path.is_file():
            archive.add(log_path, arcname=f"{{archive_name}}/run.log")
        for rel_out in outputs:
            out_path = root / rel_out
            if out_path.exists():
                archive.add(out_path, arcname=f"{{archive_name}}/{{rel_out}}")

if failed:
    raise RuntimeError(f"Experiment failed: {{failed}}")
"""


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
                        "retry": cfg.retry,
                        "uv_sync_args": cfg.uv_sync_args,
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

        remote_tar_rel = f"content/{cfg.project_slug}.tar.gz"
        subprocess.run(
            [colab, "upload", "-s", cfg.session, str(local_tar), remote_tar_rel],
            check=True,
        )

    notify_discord(f"👨‍🍳 [{cfg.session}] Let's cook!", project_root=cfg.project_root)

    payload = _render_remote_payload(cfg, remote_tar_rel=remote_tar_rel, run_id=run_id)
    exec_proc = subprocess.run(
        [colab, "exec", "-s", cfg.session, "--timeout", str(cfg.timeout)],
        input=payload,
        text=True,
    )
    run_ok = exec_proc.returncode == 0

    results_dir = cfg.project_root / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    archive_filename = f"{cfg.session}-{run_id}.tar.gz"
    local_result_tar = results_dir / archive_filename

    dl_proc = subprocess.run(
        [
            colab,
            "download",
            "-s",
            cfg.session,
            f"/content/{archive_filename}",
            str(local_result_tar),
        ]
    )
    if dl_proc.returncode != 0 or not local_result_tar.is_file():
        run_ok = False
    else:
        try:
            with tarfile.open(local_result_tar, "r:gz") as tar:
                tar.getnames()
        except tarfile.TarError:
            run_ok = False

    if run_ok:
        stop_session(cfg.session)
        notify_discord(
            f"🍲 [{cfg.session}] Experiments served.", project_root=cfg.project_root
        )
        return 0

    print("Experiment failed. Session preserved for debugging.", flush=True)
    notify_discord(
        f"🔥 [{cfg.session}] Something's burning.", project_root=cfg.project_root
    )
    return 1
