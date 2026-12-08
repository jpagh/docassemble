"""Disposable fixture commands; never part of the production executor wheel."""
import argparse
import sys
import os

from . import cli, controller
from .authority import MutationLock, RuntimeLock
from .paths import ExecutorPaths
from .startup import managed_requested
from .fixture_boot import boot
from .fixture_sync import apply_runtime


def build_parser() -> argparse.ArgumentParser:
    parser = cli.build_parser()
    sub = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    sub.choices['apply-runtime'].add_argument('--fault-after-seconds', type=float, default=None,
        help='fixture fault injection: interrupt guarded frozen sync after N seconds')
    sub.add_parser('init-db', help='fixture setup: role/database and normal-mode schema initialization')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = ExecutorPaths.from_env()
    if args.command == 'boot':
        return boot(paths, force=args.force)
    if args.command == 'apply-runtime' and args.fault_after_seconds is not None:
        return apply_runtime(paths, args.revision, args.fault_after_seconds)
    if args.command == 'init-db':
        if not managed_requested(os.environ.get('DA_UV_MANAGED') == 'true', paths.state_dir):
            raise ValueError('managed runtime command requires DA_UV_MANAGED=true')
        with MutationLock(paths.state_dir), RuntimeLock(paths.state_dir, shared=True):
            return initialize_database(paths)
    return cli.dispatch(args, paths)


def initialize_database(paths: ExecutorPaths) -> int:
    if any((paths.state_dir / name).exists() or (paths.state_dir / name).is_symlink()
           for name in ('initialized.json', 'applied.json', 'lifecycle.json', 'admission.json')):
        raise ValueError('direct schema initialization is unsupported after managed adoption')
    context = controller.load_context(paths)
    controller.log("infrastructure checks: " + "; ".join(check.name + "=" + str(check.ok) for check in context.infra_checks))
    if not all(check.ok for check in context.infra_checks):
        return 1
    check = controller._create_tables(context)
    controller.log(check.name + ": " + ("ok" if check.ok else check.detail))
    if not check.ok:
        return 1
    if not context.applied.revision:
        context.applied.mark(context.desired.revision or context.default_runtime_revision, context.core_baseline)
        context.applied.save(paths.applied_file)
    return 0


if __name__ == '__main__':
    sys.exit(main())
