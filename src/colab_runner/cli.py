import argparse

from .config import load_project_config
from .runner import (
    check_sessions,
    run_experiment,
    ssh_session,
    start_session,
    stop_session,
)


def _add_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-c",
        "--config",
        help="Path to experiment TOML config (defaults to colab.toml in project root).",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="colab-runner",
        description="Package, execute, and monitor uv Python experiments on Google Colab.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # check
    subparsers.add_parser(
        "check",
        help="Show active Colab sessions, kernel status, and compute usage.",
    )

    # start
    p_start = subparsers.add_parser("start", help="Start (or reuse) a Colab GPU session.")
    _add_config_arg(p_start)

    # stop
    p_stop = subparsers.add_parser("stop", help="Stop a Colab session.")
    _add_config_arg(p_stop)

    # ssh
    p_ssh = subparsers.add_parser(
        "ssh",
        help="Open an interactive SSH shell into a Colab session.",
    )
    _add_config_arg(p_ssh)

    # run
    p_run = subparsers.add_parser(
        "run",
        help="Package project, run sequence on Colab, and download results.",
    )
    _add_config_arg(p_run)
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Build package archive locally and print resolved config without connecting to Colab.",
    )

    args = parser.parse_args(argv)

    if args.command == "check":
        return check_sessions()

    cfg = load_project_config(config_path=args.config)

    if args.command == "start":
        start_session(
            session=cfg.session,
            gpu=cfg.gpu,
            retry=cfg.retry,
            project_root=cfg.project_root,
        )
        return 0

    if args.command == "stop":
        return stop_session(cfg.session)

    if args.command == "ssh":
        ssh_session(cfg.session)
        return 0

    if args.command == "run":
        return run_experiment(cfg, dry_run=args.dry_run)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
