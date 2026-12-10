"""`fleet jobs` — manage remote builder jobs (list / status / log / cancel / cleanup)."""

import sys

from builder import apply_builder_overrides, builder_config
from remote_job import (
    RemoteJobInvalidIdError,
    RemoteJobNotFoundError,
    RemoteJobTransportError,
    cancel_remote_job,
    cleanup_remote_jobs,
    fetch_job_log_tail,
    list_remote_jobs_status,
    report_job,
)


def _get_builder(args, config):
    return apply_builder_overrides(builder_config(config, args.builder or None), args)


def cmd_jobs(args, config):
    if args.jobs_command == "list":
        _jobs_list(args, config)
    elif args.jobs_command == "status":
        _jobs_status(args, config)
    elif args.jobs_command == "log":
        _jobs_log(args, config)
    elif args.jobs_command == "cancel":
        _jobs_cancel(args, config)
    elif args.jobs_command == "cleanup":
        _jobs_cleanup(args, config)
    else:
        die(f"unknown jobs command: {args.jobs_command}")


def _jobs_list(args, config):
    builder = _get_builder(args, config)
    jobs = list_remote_jobs_status(builder)
    if not jobs:
        print("(no jobs)", file=sys.stderr)
        return
    for job_id, state, exit_code in jobs:
        print(f"  {job_id:40s}  {state:10s}  exit={exit_code}", file=sys.stderr)


def _jobs_status(args, config):
    builder = _get_builder(args, config)
    try:
        report_job(builder, args.job_id)
    except RemoteJobInvalidIdError:
        raise SystemExit(2)
    except (RemoteJobNotFoundError, RemoteJobTransportError):
        raise SystemExit(1)


def _jobs_log(args, config):
    builder = _get_builder(args, config)
    which = args.which
    lines = args.lines
    log = fetch_job_log_tail(builder, args.job_id, which=which, lines=lines)
    if not log:
        print("(empty or no log)", file=sys.stderr)
        return
    print(log, end="")


def _jobs_cancel(args, config):
    builder = _get_builder(args, config)
    cancel_remote_job(builder, args.job_id, force=args.force)


def _jobs_cleanup(args, config):
    builder = _get_builder(args, config)
    cleanup_remote_jobs(builder, older_than_days=args.older_than)
