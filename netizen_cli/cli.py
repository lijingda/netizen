"""Lightweight public CLI. Query/help paths do not import the Channel runtime."""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from . import __version__
from .backends import BackendPolicy, DEFAULT_BACKEND, KNOWN_BACKENDS
from .instance import resolve_instance_root


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="netizen", description="Use your coding agent in Feishu. Manage Netizen instances and this Python installation.")
    result.add_argument("--version", action="version", version=f"netizen {__version__}")
    result.add_argument("--root", dest="global_root", help="instance data root (not valid for update)")
    result.add_argument("--json", dest="global_json", action="store_true", help="machine-readable result")
    commands = result.add_subparsers(dest="command")
    for name, description in (
        ("setup", "Prepare instance configuration and register its service; do not start"),
        ("start", "Start the bound service, or register retained instance data in this environment"),
        ("stop", "Stop and confirm exit; retain the service binding"),
        ("restart", "Restart using the existing service's Python environment"),
        ("status", "Show the selected instance's binding and runtime state"),
        ("logs", "Read the selected instance's logs"),
        ("doctor", "Read-only diagnostics; list all user instances unless --root is given"),
        ("remove", "Remove an instance service; preserve data unless --purge"),
        ("_serve", "Internal service-manager entry; not an interactive command"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("--root", help=(
            "diagnose only this instance; omitted: list all user instances, ignoring NETIZEN_ROOT"
            if name == "doctor" else "instance data root"))
        command.add_argument("--json", action="store_true", help="machine-readable result")
        if name == "remove":
            command.add_argument("--purge", action="store_true", help="also delete the displayed owned instance data")
            command.add_argument("-y", "--yes", action="store_true", help="skip confirmation, not safety checks")
        if name == "setup":
            names = ", ".join(BackendPolicy(backend).display_name for backend in KNOWN_BACKENDS)
            command.add_argument("--backend", choices=KNOWN_BACKENDS, help=(
                f"native coding agent, fixed at setup ({names}; default: {BackendPolicy(DEFAULT_BACKEND).display_name})"))
            command.add_argument("--admin-port", type=_port)
            command.add_argument("--admin-open-id", help="first administrator's Open ID in this instance's bound app")
        if name == "logs":
            command.add_argument("--lines", type=_lines, default=100)
    update = commands.add_parser(
        "update", help="Update this installation and restore its previously running services",
        description=(
            "Update this Python environment and restore its previously running services.\n"
            "Run from an external terminal. --root is not accepted; NETIZEN_ROOT does\n"
            "not limit the update scope."),
        epilog=(
            "Agent/script example:\n"
            "  netizen update --json >result.json 2>progress.log\n\n"
            "Use the final JSON report and exit code to determine the outcome.\n"
            "Package verification and instance readiness are reported separately."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    update.add_argument("--json", action="store_true", help=(
        "write one final JSON object to stdout; progress and package-manager output go to stderr"))
    update.add_argument("--via", choices=("pip", "uv-pip", "uv-tool"),
                        help="resolve an ambiguous supported maintenance method; target checks still apply")
    return result


def _port(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return number


def _lines(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 10000:
        raise argparse.ArgumentTypeError("lines must be between 1 and 10000")
    return number


def _emit(value: dict, *, json_output: bool, stderr: bool = False) -> None:
    stream = sys.stderr if stderr else sys.stdout
    if json_output:
        print(json.dumps(value, ensure_ascii=False, default=str), file=stream)
    else:
        for key, item in value.items():
            print(f"{key}: {json.dumps(item, ensure_ascii=False, default=str) if isinstance(item, (dict, list)) else item}",
                  file=stream)


def _status_value(status: object | None, root: Path) -> dict:
    if status is None:
        return {"root": str(root), "bound": False, "running": False, "ready": False}
    value = asdict(status)
    value["bound"] = True
    value["root"] = str(root)
    return value


def _current_binding(root: Path):
    from .cli_services import ServiceBinding

    codex_home = os.environ.get("CODEX_HOME")
    return ServiceBinding(root=root, python=Path(os.path.abspath(sys.executable)),
                          prefix=Path(sys.prefix).resolve(),
                          codex_home=Path(codex_home).expanduser().absolute() if codex_home else None)


def _doctor_command(root: Path | None, *, json_output: bool, report: dict) -> int:
    from .cli_services import ServiceManager

    manager = ServiceManager()
    if root is None:
        prefix = Path(sys.prefix).resolve()
        instances = [
            {**_status_value(status, status.binding.root),
             "current_environment": status.binding.prefix == prefix}
            for status in manager.list_instances()
        ]
        value = {"count": len(instances), "instances": instances}
    else:
        report.update(root=str(root), total=1, instance="unknown")
        value = _status_value(manager.inspect(root), root)
    value["cli"] = {"python": os.path.abspath(sys.executable),
                    "prefix": sys.prefix, "version": __version__}
    value["note"] = "Read-only service diagnostics; does not migrate or open a running instance's database."
    _emit(value, json_output=json_output)
    return 0


def _confirm_removal(root: Path, status: object | None, inventory: Sequence[Path],
                     *, purge: bool, yes: bool) -> None:
    """Always disclose the exact scope, even when confirmation is pre-authorized."""
    print(f"Instance: {root}", file=sys.stderr)
    print(f"Service: {_status_value(status, root)}", file=sys.stderr)
    print("Remove: this instance's verified service definition and autostart registration", file=sys.stderr)
    for path in inventory:
        print(f"Delete: {path}", file=sys.stderr)
    print("Preserve: instance data" if not purge else
          "Preserve: root, ownership marker, unknown files, Projects and shared agent state", file=sys.stderr)
    if purge:
        print("Deleted data is not automatically recoverable. Back up anything you need first.", file=sys.stderr)
    if yes:
        return
    if not sys.stdin.isatty():
        raise RuntimeError("confirmation required; review the scope and rerun with -y, or use an interactive terminal")
    print("Proceed? [y/N] ", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
        raise RuntimeError("cancelled; no service or data changes were performed")


def _instance_command(args: argparse.Namespace, root: Path, *, json_output: bool,
                      report: dict) -> int:
    from .cli_services import ServiceManager

    manager = ServiceManager()
    command = args.command
    report.update(root=str(root), phase="preflight", completed=0,
                  total={"setup": 3, "start": 2, "stop": 1, "restart": 2,
                         "remove": 3}.get(command, 1), instance="unknown")
    if command in {"status", "logs"}:
        if command == "logs":
            output = manager.logs(root, lines=args.lines)
            if output is not None:
                _emit({"root": str(root), "logs": output}, json_output=json_output)
            return 0
        status = manager.inspect(root)
        value = _status_value(status, root)
        _emit(value, json_output=json_output)
        return 0

    from .cli_data import (InstancePurgeInterrupted, begin_instance_setup, ensure_instance_root, initialize_instance_data,
                           instance_lifetime_lock, purge_instance_data, purge_inventory,
                           root_maintenance_lock, validate_prepared_instance)
    from .deployment.restart_worker import assert_no_pending_restart
    from .cli_packages import is_uv_cache_environment

    cached = command in {"setup", "start"} and is_uv_cache_environment(Path(sys.prefix).resolve())
    cache_error = "Cannot register a service in a disposable uv cache. Run uv tool install netizen-cli."
    # The maintenance lock itself can create a file. Only a bound start can
    # proceed from uvx, and the binding must still exist under the lock.
    if cached and (command == "setup" or manager.inspect(root) is None):
        raise RuntimeError(cache_error)

    if command == "setup":
        from .cli_setup import (AGY_OWNER_NOTICE, admin_binding_ready, prepare_configuration, require_agy_available, require_codex_login,
                                resolve_setup_backend)

        existing = manager.inspect(root)
        if existing is not None and (admin_binding_ready(root) or not (root / "config.yaml").exists()):
            backend = resolve_setup_backend(root, args.backend, already_registered=True)
            if backend == "agy":
                print(AGY_OWNER_NOTICE, file=sys.stderr)
            _emit({"phase": "setup", "status": "already_registered",
                   **({"backend": backend if json_output else BackendPolicy(backend).display_name} if backend else {}),
                   "instance": _status_value(existing, root),
                   "recommendation": (
                       "Existing binding and autostart setting retained; use start for this root to run it. "
                       "To repair interrupted registration, use remove (without --purge), then setup "
                       "for the same root from the intended Python environment. To switch environments, "
                       "use remove (without --purge), then start from the new environment."
                   )},
                  json_output=json_output)
            return 0
        if existing is not None and existing.running:
            raise RuntimeError(
                f"administrator configuration is missing; stop this instance with netizen stop --root {root}, "
                "then rerun setup to authorize or supply --admin-open-id"
            )
        manager.check_service_directory(allow_missing=True)
        backend = resolve_setup_backend(root, args.backend)
        if backend == "agy":
            print(AGY_OWNER_NOTICE, file=sys.stderr)
            require_agy_available()
        elif existing is None and backend == "codex":
            require_codex_login()
        ensure_instance_root(root)
        with root_maintenance_lock(root) as maintenance_descriptor:
            assert_no_pending_restart(root, lock_descriptor=maintenance_descriptor)
            current = manager.inspect(root)
            if ((existing is None and current is not None)
                    or (existing is not None and (current is None or current.binding != existing.binding))):
                raise RuntimeError("instance was registered concurrently; inspect its status before retrying")
            with instance_lifetime_lock(root) as descriptor:
                report.update(phase="prepare_instance")
                if existing is None:
                    begin_instance_setup(root, lifetime_descriptor=descriptor)
                else:
                    validate_prepared_instance(root)
                report.update(phase="prepare_configuration")
                backend = prepare_configuration(root, backend=args.backend, admin_port=args.admin_port,
                                                admin_open_id=args.admin_open_id)
                if existing is None:
                    report.update(phase="initialize", completed=1)
                    initialize_instance_data(root, lifetime_descriptor=descriptor)
                    report.update(phase="register", completed=2)
                    manager.register(_current_binding(root), lifetime_descriptor=descriptor)
        _emit({"phase": "setup", "status": "prepared" if existing is None else "configured", "root": str(root),
               "backend": backend if json_output else BackendPolicy(backend).display_name,
               "recommendation": f"Run netizen start --root {root}"}, json_output=json_output)
        return 0

    with root_maintenance_lock(root) as maintenance_descriptor:
        assert_no_pending_restart(root, lock_descriptor=maintenance_descriptor)
        status = manager.inspect(root)
        report["instance"] = _status_value(status, root)
        if command in {"start", "restart"} and status is not None:
            from .cli_setup import require_admin_binding, resolve_setup_backend

            require_admin_binding(root)
            resolve_setup_backend(root, None, already_registered=True)
        if command == "start":
            if status is None:
                if cached:
                    raise RuntimeError(cache_error)
                report["phase"] = "register"
                with instance_lifetime_lock(root) as descriptor:
                    validate_prepared_instance(root)
                    from .cli_setup import check_unbound_start_backend, require_admin_binding

                    require_admin_binding(root)
                    check_unbound_start_backend(root)
                    binding = _current_binding(root)
                    manager.register(binding, lifetime_descriptor=descriptor)
                    # Registration and process readiness are separate facts.
                    # Do not lose the known binding if the following start fails.
                    report["registered_binding"] = asdict(binding)
            elif status is not None:
                report["registered_binding"] = asdict(status.binding)
            report.update(phase="start", completed=1, instance="unknown until ready is verified")
            result = manager.start(root)
        elif command == "stop":
            report.update(phase="stop", instance="unknown until exit is verified")
            if status is None:
                with instance_lifetime_lock(root):
                    pass
                result = None
            else:
                result = manager.stop(root)
        elif command == "restart":
            if status is None:
                raise RuntimeError("instance has no service binding; use start explicitly to register it")
            report.update(phase="stop", instance="unknown until exit is verified")
            stopped = manager.stop(root)
            report.update(phase="start", completed=1,
                          last_confirmed=_status_value(stopped, root),
                          instance="unknown until ready is verified")
            result = manager.start(root)
        elif command == "remove":
            protected_codex_home = status.binding.codex_home if status is not None else None
            inventory = purge_inventory(root, protected_codex_home=protected_codex_home) if args.purge else ()
            _confirm_removal(root, status, inventory, purge=args.purge, yes=args.yes)
            if status is not None:
                report.update(phase="stop", instance="unknown until exit is verified")
                stopped = manager.stop(root)
                report.update(phase="unregister", completed=1,
                              last_confirmed=_status_value(stopped, root),
                              instance="unknown until unregistration is verified")
                manager.remove(root)
            report.update(phase="purge" if args.purge else "verify_removed", completed=2,
                          instance="service binding removed; verifying no running owner")
            with instance_lifetime_lock(root) as descriptor:
                if manager.inspect(root, lifetime_descriptor=descriptor) is not None:
                    raise RuntimeError("service binding still exists; no data was deleted")
                if args.purge:
                    try:
                        inventory = purge_instance_data(root, expected_inventory=inventory,
                                                        lifetime_descriptor=descriptor,
                                                        protected_codex_home=protected_codex_home)
                    except InstancePurgeInterrupted as error:
                        report.update(deleted=[str(path) for path in error.deleted],
                                      uncertain=[str(error.uncertain)] if error.uncertain else [])
                        raise
            _emit({"phase": "remove", "status": "removed", "root": str(root),
                   "deleted": [str(path) for path in inventory],
                   "data": "purged owned files" if args.purge else "preserved",
                   "recommendation": "Use setup for a new instance." if args.purge else
                   "Use start from the intended Python environment to register this retained instance."},
                  json_output=json_output)
            return 0
        else:
            raise RuntimeError(f"unknown instance operation: {command}")
        if command in {"start", "restart"}:
            from .deployment.restart_worker import finish_manual_restart

            try:
                operation = finish_manual_restart(root, lock_descriptor=maintenance_descriptor, status=result)
                if operation is not None and operation.get("phase") not in {"recovered", "succeeded", "failed"}:
                    report["maintenance_warning"] = "Service is ready, but a prior Admin operation still needs reconciliation."
            except (OSError, ValueError, RuntimeError) as error:
                report["maintenance_warning"] = f"Service is ready; Admin operation reconciliation failed: {error}"
    _emit({**report, "phase": command, "status": "succeeded", "completed": report["total"],
           "instance": _status_value(result, root)},
          json_output=json_output)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    argument_parser = parser()
    args = argument_parser.parse_args(argv)
    if args.command is None:
        argument_parser.print_help()
        return 0
    json_output = args.global_json or args.json
    if args.command == "update" and args.global_root is not None:
        argument_parser.error("update is environment-wide and does not accept --root")
    report = {"command": args.command, "phase": "preflight", "completed": 0,
              "status": "pending"}
    try:
        if args.command == "update":
            from .cli_update import run_update

            return run_update(json_output=json_output, backend=args.via)
        selected_root = args.root if args.root is not None else args.global_root
        if args.command == "doctor":
            root = resolve_instance_root(selected_root) if selected_root is not None else None
            return _doctor_command(root, json_output=json_output, report=report)
        root = resolve_instance_root(selected_root)
        if args.command == "_serve":
            from .service_launcher import launch

            launch(root)
            return 0
        return _instance_command(args, root, json_output=json_output, report=report)
    except KeyboardInterrupt:
        _emit({**report, "status": "interrupted",
               "reason": "operation interrupted; completed steps are not automatically rolled back",
               "recommendation": "Inspect service and data state before retrying."},
              json_output=json_output, stderr=args.command == "_serve")
        return 130
    except (OSError, ValueError, RuntimeError) as error:
        _emit({**report, "status": "failed", "reason": str(error),
               "deleted": [str(path) for path in getattr(error, "deleted", ())],
               "recommendation": "Inspect status and logs; fix the reported problem before retrying. "
               "No automatic rollback is performed."},
              json_output=json_output, stderr=args.command == "_serve")
        return 1
