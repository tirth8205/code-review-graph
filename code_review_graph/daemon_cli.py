"""CLI entry point for the crg-daemon multi-repo watcher.

Usage:
    crg-daemon start [--foreground]
    crg-daemon stop
    crg-daemon restart [--foreground]
    crg-daemon status
    crg-daemon logs [--repo ALIAS] [--follow] [--lines N]
    crg-daemon add <path> [--alias ALIAS]
    crg-daemon remove <path_or_alias>
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import subprocess
import sys
import time

from .stdio import configure_utf8_stdio

logger = logging.getLogger(__name__)


def _process_already_gone(error: OSError) -> bool:
    """Windows reports a vanished PID as ERROR_INVALID_PARAMETER (87)."""
    return isinstance(error, ProcessLookupError) or getattr(error, "winerror", None) == 87


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _handle_start(args: argparse.Namespace) -> None:
    """Start the daemon process."""
    from .daemon import (
        DaemonAlreadyRunningError,
        WatchDaemon,
        claim_daemon_lock,
        is_daemon_running,
        load_config,
        reap_orphaned_watchers,
        write_pid,
    )

    if is_daemon_running():
        print("Error: Daemon is already running.")
        sys.exit(1)

    # ``is_daemon_running`` above is a read, and two starts a millisecond apart
    # both pass it. The lock is the decision, and it is taken here — before the
    # fork, before any watcher is spawned — so the loser prints one line and
    # exits instead of dying inside a detached child nobody is reading. flock
    # belongs to the open file description, so the daemon this process goes on
    # to fork inherits the claim and keeps it after these parents exit.
    try:
        claim_daemon_lock()
    except DaemonAlreadyRunningError as exc:
        print(f"Error: Daemon is already running: {exc}.")
        sys.exit(1)

    # A daemon that was killed leaves its watchers running. Starting on top of
    # them would put two processes on every graph.db, one of them invisible,
    # so they are cleared before anything new is spawned.
    reaped = reap_orphaned_watchers()
    for orphan in reaped:
        print(
            f"Reaped orphaned watcher for '{orphan['alias']}' "
            f"(PID {orphan['pid']}) left by a previous daemon."
        )

    config = load_config()
    daemon = WatchDaemon(config=config)

    if not args.foreground:
        # Fork before start() creates watcher and health-check threads.
        daemon.daemonize()
    else:
        write_pid()

    try:
        if args.foreground:
            daemon._setup_signal_handlers()
        daemon.start()
        daemon.run_forever()
    finally:
        # Covers normal return, startup failure, KeyboardInterrupt, and signals.
        daemon.stop()


def _handle_stop(_args: argparse.Namespace) -> None:
    """Stop the running daemon process, and anything it left behind."""
    from .daemon import (
        clear_pid,
        is_daemon_running,
        pid_alive,
        read_pid,
        reap_orphaned_watchers,
    )

    if not is_daemon_running():
        # "Not running" was never the whole story: a crashed daemon leaves its
        # watchers alive, and refusing to act left them writing the graph
        # forever with nothing able to stop them.
        reaped = reap_orphaned_watchers()
        if reaped:
            for orphan in reaped:
                print(
                    f"Stopped orphaned watcher for '{orphan['alias']}' "
                    f"(PID {orphan['pid']}) left by a crashed daemon."
                )
            clear_pid()
            print("Daemon stopped.")
            return
        print("Daemon is not running.")
        sys.exit(1)

    pid = read_pid()
    if pid is None:
        print("Error: Could not read daemon PID.")
        sys.exit(1)

    print(f"Stopping daemon (PID {pid})...")
    stopped = False
    try:
        os.kill(pid, signal.SIGTERM)
    except PermissionError:
        print(f"Error: Permission denied sending signal to PID {pid}.")
        sys.exit(1)
    except OSError as exc:
        if not _process_already_gone(exc):
            raise
        clear_pid()
        _reap_watchers_left_behind()
        print("Daemon stopped (process already gone).")
        return

    try:
        # Wait up to 5 seconds for process to die.
        for _ in range(50):
            if not pid_alive(pid):
                stopped = True
                break
            time.sleep(0.1)
        else:
            print("Daemon did not stop gracefully, force-stopping...")
            force_signal = getattr(signal, "SIGKILL", signal.SIGTERM)
            try:
                os.kill(pid, force_signal)
            except OSError as exc:
                if not _process_already_gone(exc):
                    raise
                stopped = True
            else:
                # Signal delivery does not prove that the process has exited.
                for _ in range(50):
                    if not pid_alive(pid):
                        stopped = True
                        break
                    time.sleep(0.1)
    finally:
        if stopped:
            clear_pid()

    if not stopped:
        print(f"Error: Daemon PID {pid} is still running; refusing to clear its PID file.")
        sys.exit(1)

    _reap_watchers_left_behind()
    print("Daemon stopped.")


def _reap_watchers_left_behind() -> None:
    """Finish what a daemon that was killed could not.

    The daemon terminates its own children on SIGTERM, but one that had to be
    SIGKILLed did not get the chance, and on Windows ``os.kill`` is always
    ``TerminateProcess``, so its shutdown code never runs at all.
    """
    from .daemon import reap_orphaned_watchers

    for orphan in reap_orphaned_watchers():
        print(
            f"Stopped watcher for '{orphan['alias']}' (PID {orphan['pid']}) "
            "that outlived the daemon."
        )


def _handle_restart(args: argparse.Namespace) -> None:
    """Restart the daemon (stop + start)."""
    from .daemon import is_daemon_running

    if is_daemon_running():
        _handle_stop(args)
    else:
        print("Daemon is not running, starting fresh.")

    _handle_start(args)


def _format_age(seconds: float | None) -> str:
    """Render an age in seconds compactly: ``12s``, ``4m``, ``3h``, ``2d``."""
    if seconds is None:
        return "-"
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    if seconds < 86400:
        return f"{seconds / 3600:.0f}h"
    return f"{seconds / 86400:.0f}d"


def _handle_status(_args: argparse.Namespace) -> None:
    """Show daemon status and configuration."""
    from .daemon import (
        find_orphaned_watchers,
        is_daemon_running,
        load_config,
        load_state,
        pid_alive,
        read_pid,
        read_watch_health,
        watcher_status,
    )

    config = load_config()
    running = is_daemon_running()

    if running:
        pid = read_pid()
        print(f"Daemon:  running (PID {pid})")
    else:
        print("Daemon:  not running")

    # Watchers outlive a crashed daemon. Reporting "not running" and stopping
    # there hid live processes that were still writing graph.db.
    orphans = [] if running else find_orphaned_watchers()

    print(f"Name:    {config.session_name}")
    print(f"Log dir: {config.log_dir}")
    print(f"Poll:    {config.poll_interval}s")
    print()

    if not config.repos:
        print("No repositories configured.")
        print("Use: crg-daemon add <path> [--alias NAME]")
        return

    # Header
    alias_width = max(len(r.alias) for r in config.repos)
    alias_width = max(alias_width, 5)  # minimum "Alias" header width

    if running:
        state = load_state()
        header = (
            f"  {'Alias':<{alias_width}}  {'Status':<8}  {'Watcher':<8}  "
            f"{'PID':<8}  {'Event':<6}  Path"
        )
        print(header)
        print(
            f"  {'-' * alias_width}  {'-' * 8}  {'-' * 8}  {'-' * 8}  "
            f"{'-' * 6}  {'-' * 40}"
        )
        stalled = False
        degraded = False
        for repo in config.repos:
            entry = state.get(repo.alias, {})
            child_pid: int | None = entry.get("pid")
            alive = child_pid is not None and pid_alive(child_pid)
            status_str = "alive" if alive else "dead"
            pid_str = str(child_pid) if child_pid is not None else "-"
            health = read_watch_health(repo.path)
            watcher = watcher_status(alive, health)
            stalled = stalled or watcher == "stalled"
            degraded = degraded or watcher == "partial"
            last_event = health.get("last_event_at") if health else None
            event_str = (
                _format_age(time.time() - last_event)
                if isinstance(last_event, (int, float))
                else "-"
            )
            print(
                f"  {repo.alias:<{alias_width}}  {status_str:<8}  {watcher:<8}  "
                f"{pid_str:<8}  {event_str:<6}  {repo.path}"
            )
        if stalled:
            print()
            print(
                "  A stalled watcher means the process is up but its filesystem "
                "observer is not;"
            )
            print(
                "  the graph is no longer updating. Check the log, then: "
                "crg-daemon restart"
            )
        if degraded:
            print()
            print(
                "  A partial watcher is running with reduced coverage. The health "
                "file's"
            )
            print(
                "  failed_paths field lists directories the OS could not register;"
            )
            print(
                "  when it is empty, watch slots ran out and one recursive watch"
            )
            print(
                "  replaced the filtered plan; raise CRG_MAX_WATCH_SCHEDULES then."
            )
    else:
        by_alias = {orphan["alias"]: orphan for orphan in orphans}
        print(f"  {'Alias':<{alias_width}}  {'Status':<8}  {'PID':<8}  Path")
        print(f"  {'-' * alias_width}  {'-' * 8}  {'-' * 8}  {'-' * 40}")
        for repo in config.repos:
            orphan = by_alias.get(repo.alias)
            status_str = "orphan" if orphan else "-"
            pid_str = str(orphan["pid"]) if orphan else "-"
            print(
                f"  {repo.alias:<{alias_width}}  {status_str:<8}  {pid_str:<8}  "
                f"{repo.path}"
            )
        if orphans:
            print()
            print(
                f"  {len(orphans)} watcher(s) outlived the daemon and are still "
                "writing their graph."
            )
            print(
                "  Run 'crg-daemon stop' to reap them, or 'crg-daemon start' "
                "which reaps them first."
            )


def _handle_logs(args: argparse.Namespace) -> None:
    """Show daemon or per-repo log files."""
    from .daemon import load_config, watcher_log_path

    config = load_config()

    if args.repo:
        # An alias names a file in the log folder; a path is refused.
        try:
            log_file = watcher_log_path(config.log_dir, args.repo)
        except ValueError as exc:
            print(f"Error: {exc}. Run 'crg-daemon status' to list the aliases.")
            sys.exit(1)
    else:
        log_file = config.log_dir / "daemon.log"

    if not log_file.exists():
        print(f"Log file not found: {log_file}")
        sys.exit(1)

    if args.follow:
        try:
            subprocess.run(["tail", "-f", str(log_file)], check=False)
        except KeyboardInterrupt:
            pass
        return

    # Read last N lines
    lines_count = args.lines
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"Error reading log file: {exc}")
        sys.exit(1)

    lines = text.splitlines()
    tail = lines[-lines_count:] if len(lines) > lines_count else lines
    for line in tail:
        print(line)


def _handle_add(args: argparse.Namespace) -> None:
    """Add a repository to the daemon config."""
    from .daemon import add_repo_to_config, is_daemon_running

    try:
        add_repo_to_config(args.path, alias=args.alias)
    except ValueError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    # Find the repo we just added to show confirmation
    alias = args.alias or os.path.basename(os.path.abspath(args.path))
    print(f"Added repository: {args.path} (alias: {alias})")

    if is_daemon_running():
        print("Daemon will pick up the change automatically.")


def _handle_remove(args: argparse.Namespace) -> None:
    """Remove a repository from the daemon config."""
    from .daemon import is_daemon_running, remove_repo_from_config, repo_entry_count

    # Count the entries in the file, not the repos the daemon watches, so a
    # repo it skips today (its folder is gone, say) can be removed too.
    count_before = repo_entry_count()
    remove_repo_from_config(args.path_or_alias)
    count_after = repo_entry_count()

    if count_before == count_after:
        print(f"No repository matching '{args.path_or_alias}' found in config.")
        sys.exit(1)

    print(f"Removed repository: {args.path_or_alias}")

    if is_daemon_running():
        print("Daemon will pick up the change automatically.")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Entry point for the crg-daemon CLI."""
    configure_utf8_stdio()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    ap = argparse.ArgumentParser(
        prog="crg-daemon",
        description="Multi-repo watch daemon for code-review-graph",
    )
    sub = ap.add_subparsers(dest="command")

    # start
    start_cmd = sub.add_parser("start", help="Start the daemon")
    start_cmd.add_argument(
        "--foreground",
        action="store_true",
        help="Run in the foreground instead of daemonizing",
    )

    # stop
    sub.add_parser("stop", help="Stop the daemon")

    # restart
    restart_cmd = sub.add_parser("restart", help="Restart the daemon")
    restart_cmd.add_argument(
        "--foreground",
        action="store_true",
        help="Run in the foreground instead of daemonizing",
    )

    # status
    sub.add_parser("status", help="Show daemon status and configuration")

    # logs
    logs_cmd = sub.add_parser("logs", help="Show daemon or per-repo logs")
    logs_cmd.add_argument(
        "--repo",
        default=None,
        metavar="ALIAS",
        help="Show logs for a specific repo (by alias)",
    )
    logs_cmd.add_argument(
        "--follow",
        "-f",
        action="store_true",
        help="Follow log output (tail -f)",
    )
    logs_cmd.add_argument(
        "--lines",
        "-n",
        type=int,
        default=50,
        help="Number of lines to show (default: 50)",
    )

    # add
    add_cmd = sub.add_parser("add", help="Add a repository to the daemon config")
    add_cmd.add_argument("path", help="Path to the repository")
    add_cmd.add_argument(
        "--alias",
        default=None,
        help="Short alias for the repository (default: directory name)",
    )

    # remove
    remove_cmd = sub.add_parser("remove", help="Remove a repository from the daemon config")
    remove_cmd.add_argument("path_or_alias", help="Repository path or alias to remove")

    args = ap.parse_args()

    if not args.command:
        ap.print_help()
        sys.exit(0)

    handlers: dict[str, object] = {
        "start": _handle_start,
        "stop": _handle_stop,
        "restart": _handle_restart,
        "status": _handle_status,
        "logs": _handle_logs,
        "add": _handle_add,
        "remove": _handle_remove,
    }

    handler = handlers.get(args.command)
    if handler is None:
        ap.print_help()
        sys.exit(1)

    handler(args)  # type: ignore[operator]


if __name__ == "__main__":
    main()
