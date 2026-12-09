from dataclasses import dataclass, field
from pathlib import Path
import re
import tomllib
from typing import Any


DEFAULT_CONFIG_FILENAME = "colab.toml"

DEFAULT_EXCLUDES = (
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".venv",
    "venv",
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "*.egg-info",
    "results",
    "outputs",
)

ALLOWED_CONFIG_KEYS = frozenset(
    {
        "session",
        "gpu",
        "timeout",
        "retry",
        "include",
        "exclude",
        "outputs",
        "sequence",
        "uv_sync_args",
    }
)


@dataclass
class RunnerConfig:
    project_root: Path
    project_slug: str
    config_path: Path
    session: str
    gpu: str = "A100"
    timeout: int = 18000
    retry: int = 60
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    outputs: list[str] = field(default_factory=list)
    sequence: list[list[str]] = field(default_factory=list)
    uv_sync_args: list[str] = field(default_factory=list)


def find_project_root(start: Path | None = None) -> Path:
    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        if (directory / "pyproject.toml").is_file():
            return directory
    for directory in (current, *current.parents):
        if (directory / DEFAULT_CONFIG_FILENAME).is_file():
            return directory
    return current


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower()
    return slug or "experiment"


def _normalize_str_list(raw: Any, key: str) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ValueError(f"'{key}' must be a list of strings.")
    return list(raw)


def _normalize_outputs(raw: Any) -> list[str]:
    items = _normalize_str_list(raw, "outputs")
    if not items:
        raise ValueError("'outputs' must not be empty.")
    normalized: list[str] = []
    for item in items:
        raw_item = item.strip()
        if Path(raw_item).is_absolute():
            raise ValueError(
                f"Invalid path in 'outputs': {item!r} "
                "(must be a relative path inside project root)."
            )
        clean = raw_item.rstrip("/")
        path = Path(clean)
        if not clean or clean == "." or ".." in path.parts:
            raise ValueError(
                f"Invalid path in 'outputs': {item!r} "
                "(must be a relative path inside project root)."
            )
        normalized.append(path.as_posix())
    return list(dict.fromkeys(normalized))


def _normalize_sequence(raw: Any) -> list[list[str]]:
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError("'sequence' must be a list of stages.")
    stages: list[list[str]] = []
    for item in raw:
        if isinstance(item, str):
            stages.append([item])
        elif isinstance(item, list) and all(isinstance(s, str) for s in item):
            if item:
                stages.append(list(item))
        else:
            raise ValueError(f"Invalid stage in 'sequence': {item!r}")
    return stages


def _resolve_config_path(root: Path, config_path: str | Path | None) -> Path:
    if config_path is None:
        default_path = (root / DEFAULT_CONFIG_FILENAME).resolve()
        if not default_path.is_file():
            raise FileNotFoundError(
                f"Config file not found: {default_path} "
                f"(create {DEFAULT_CONFIG_FILENAME} or pass -c/--config)."
            )
        return default_path

    raw = Path(config_path)
    if raw.is_absolute():
        resolved = raw.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Config file not found: {resolved}")
        return resolved

    cwd_candidate = (Path.cwd() / raw).resolve()
    if cwd_candidate.is_file():
        return cwd_candidate

    root_candidate = (root / raw).resolve()
    if root_candidate.is_file():
        return root_candidate

    raise FileNotFoundError(f"Config file not found: {cwd_candidate}")


def _load_toml_config(path: Path) -> dict[str, Any]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    unknown = set(data) - ALLOWED_CONFIG_KEYS
    if unknown:
        unknown_str = ", ".join(sorted(unknown))
        allowed_str = ", ".join(sorted(ALLOWED_CONFIG_KEYS))
        raise ValueError(
            f"Unknown key(s) in {path}: {unknown_str}. Allowed keys: {allowed_str}"
        )
    return dict(data)


def load_project_config(
    project_root: Path | None = None,
    config_path: str | Path | None = None,
) -> RunnerConfig:
    root = find_project_root(project_root)
    target_config_path = _resolve_config_path(root, config_path)
    if project_root is None and (
        not (root / "pyproject.toml").is_file()
        or not target_config_path.is_relative_to(root)
    ):
        root = find_project_root(target_config_path.parent)

    pyproject_path = root / "pyproject.toml"
    pyproject_data: dict[str, Any] = {}
    if pyproject_path.is_file():
        pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    project_name = pyproject_data.get("project", {}).get("name") or root.name
    slug = _slugify(project_name)

    default_config_path = (root / DEFAULT_CONFIG_FILENAME).resolve()
    colab_cfg: dict[str, Any] = {}
    if default_config_path.is_file():
        colab_cfg.update(_load_toml_config(default_config_path))
    if target_config_path != default_config_path:
        colab_cfg.update(_load_toml_config(target_config_path))

    if "outputs" not in colab_cfg:
        raise ValueError(
            f"Missing required key 'outputs' in {target_config_path} "
            '(e.g. outputs = ["results"]).'
        )
    outputs = _normalize_outputs(colab_cfg["outputs"])

    if "include" in colab_cfg:
        include = _normalize_str_list(colab_cfg["include"], "include")
    elif (root / "src").exists():
        include = ["src"]
    else:
        include = []

    extra_excludes = _normalize_str_list(colab_cfg.get("exclude", []), "exclude")
    exclude = list(dict.fromkeys([*DEFAULT_EXCLUDES, *outputs, *extra_excludes]))
    uv_sync_args = _normalize_str_list(colab_cfg.get("uv_sync_args", []), "uv_sync_args")

    if target_config_path != default_config_path:
        default_session = f"{slug}-{_slugify(target_config_path.stem)}"
    else:
        default_session = slug

    return RunnerConfig(
        project_root=root,
        project_slug=slug,
        config_path=target_config_path,
        session=str(colab_cfg.get("session", default_session)),
        gpu=str(colab_cfg.get("gpu", "A100")),
        timeout=int(colab_cfg.get("timeout", 18000)),
        retry=int(colab_cfg.get("retry", 60)),
        include=include,
        exclude=exclude,
        outputs=outputs,
        sequence=_normalize_sequence(colab_cfg.get("sequence", [])),
        uv_sync_args=uv_sync_args,
    )
