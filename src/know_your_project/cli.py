"""`kyp`: the command line for Know Your Project. Every setting lives in the
app's settings database (edited here or in the web UI); only the web UI's
admin login comes from environment variables."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
)
from rich.table import Table

from know_your_project.config import AdminNotConfiguredError, SettingsIncompleteError
from know_your_project.control import ControlService, SyncAlreadyRunningError, run_sync
from know_your_project.settings import setting_field, setting_fields

app = typer.Typer(no_args_is_help=True, help=__doc__, pretty_exceptions_show_locals=False)
settings_app = typer.Typer(no_args_is_help=True, help="View and edit settings.")
app.add_typer(settings_app, name="settings")
console = Console()


class _State:
    control: ControlService


_state = _State()


def _quiet_http_logs(verbose: bool) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(message)s")
    if verbose:
        logging.getLogger("know_your_project").setLevel(logging.INFO)
    # httpx logs every request (several per file); the openai client Graphiti
    # embeds with uses the httpx2 fork, which logs separately.
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)


@app.callback()
def _main(
    data_dir: Annotated[
        Path, typer.Option(help="Directory holding state.db (settings and sync state).")
    ] = Path("data"),
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log audit events.")] = False,
) -> None:
    _quiet_http_logs(verbose)
    _state.control = ControlService(data_dir)


def _fail(message: str) -> None:
    console.print(f"[red]{message}[/red]")
    raise typer.Exit(1)


def _name(raw: str) -> str:
    return raw.strip().lower().replace("-", "_")


# ---------------------------------------------------------------- settings


@settings_app.command("show")
def settings_show() -> None:
    """List every setting; secrets are masked."""
    control = _state.control
    shown = control.settings.display_values()
    problems = control.settings.problems()
    table = Table("setting", "value", "default", "")
    group = None
    for field in setting_fields():
        if field.group != group:
            group = field.group
            table.add_section()
            table.add_row(f"[bold]{group}[/bold]", "", "", "")
        value = shown[field.name]
        note = problems.get(field.name, "")
        table.add_row(
            field.name,
            value if value is not None else "[dim]-[/dim]",
            field.default if field.default is not None else "[dim](required)[/dim]",
            f"[red]{note}[/red]" if note else "",
        )
    console.print(table)
    console.print(f"Stored in {control.state_db}")
    if problems:
        console.print("[yellow]Not runnable yet; fix the settings marked in red.[/yellow]")


@settings_app.command("set")
def settings_set(
    name: str,
    value: Annotated[
        str | None, typer.Argument(help="Omit for a secret to be prompted without echo.")
    ] = None,
) -> None:
    """Set one setting, e.g. `kyp settings set azdo_project Uptime`."""
    try:
        field = setting_field(_name(name))
    except KeyError as exc:
        _fail(str(exc.args[0]))
        return
    if value is None:
        # Prompting keeps secrets out of shell history and process lists.
        value = typer.prompt(field.name, hide_input=field.secret)
    try:
        _state.control.settings.set(field.name, value)
    except ValueError as exc:
        _fail(str(exc))
    console.print(f"[green]{field.name} saved.[/green]")


@settings_app.command("unset")
def settings_unset(name: str) -> None:
    """Remove a stored value, so its default applies again."""
    try:
        _state.control.settings.unset(_name(name))
    except KeyError as exc:
        _fail(str(exc.args[0]))
    console.print(f"[green]{_name(name)} reset to default.[/green]")


@settings_app.command("import-env")
def settings_import_env(
    path: Annotated[Path, typer.Argument(help="A .env file from the old setup.")] = Path(".env"),
) -> None:
    """Copy settings from a legacy .env file into the settings database."""
    if not path.exists():
        _fail(f"{path} not found")
    try:
        names = _state.control.settings.import_env_file(path)
    except ValueError as exc:
        _fail(str(exc))
        return
    console.print(f"[green]Imported {len(names)} settings:[/green] {', '.join(names)}")
    console.print("You can delete the .env file once `kyp settings test` passes.")


@settings_app.command("test")
def settings_test() -> None:
    """Check the settings and try every connection (Azure DevOps, Neo4j,
    model server, JWKS)."""
    checks = asyncio.run(_state.control.check_connections())
    for check in checks:
        mark = "[green]ok[/green]  " if check.ok else "[red]FAIL[/red]"
        console.print(f"{mark} {check.name}: {check.detail}")
    if not all(check.ok for check in checks):
        raise typer.Exit(1)


# -------------------------------------------------------------------- sync


@app.command()
def sync(
    ref: Annotated[
        str | None,
        typer.Option(help="Only this branch or release tag, e.g. refs/tags/3.244.0."),
    ] = None,
    work_items: Annotated[bool, typer.Option(help="Also reconcile work items.")] = True,
) -> None:
    """Run one sync pass now. Stop any time with Ctrl+C; the next run resumes
    where this one stopped."""
    control = _state.control
    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        MofNCompleteColumn(),
        TextColumn("skipped {task.fields[skipped]} · failed {task.fields[failed]}"),
        TimeRemainingColumn(),
        console=console,
    )
    task = progress.add_task("preparing", total=None, skipped=0, failed=0)

    def on_event(event: str, fields: dict[str, object]) -> None:
        if event == "sync_started":
            label = str(fields.get("ref") or fields.get("scope") or "sync")
            progress.reset(task, total=float(str(fields.get("total", 0))), description=label,
                           skipped=0, failed=0)
        elif event == "sync_progress":
            progress.update(
                task,
                completed=float(str(fields.get("done", 0))),
                skipped=fields.get("skipped", 0),
                failed=fields.get("failed", 0),
            )
        elif event in {"release_sync_incomplete", "model_server_retry", "sync_finished"}:
            detail = ", ".join(f"{k}={v}" for k, v in sorted(fields.items()))
            progress.console.print(f"[dim]{event}[/dim] {detail}")

    try:
        with progress:
            asyncio.run(run_sync(control, ref=ref, work_items=work_items, on_event=on_event))
    except KeyboardInterrupt:
        console.print("[yellow]Stopped. Run `kyp sync` again to resume.[/yellow]")
        raise typer.Exit(130) from None
    except SettingsIncompleteError as exc:
        _fail(f"{exc}\nFix with `kyp settings set` or in the web UI.")
    except SyncAlreadyRunningError as exc:
        _fail(str(exc))
    console.print("[green]Sync complete.[/green]")


@app.command()
def status() -> None:
    """Releases, synced refs and failed files."""
    result = asyncio.run(_state.control.status())
    if result.problems:
        console.print("[yellow]Settings incomplete:[/yellow] " + ", ".join(result.problems))
    if result.project is None:
        return
    releases = Table("release", "effective", "status", "environments", title="Releases")
    for release in result.releases:
        releases.add_row(
            str(release["release_id"]),
            str(release["effective_at"])[:10],
            str(release["status"]),
            ", ".join(str(e) for e in release["environments"]),  # type: ignore[attr-defined]
        )
    console.print(releases)
    refs = Table("repository", "ref", "commit", title="Synced refs")
    for repository, ref, sha in result.checkpoints:
        refs.add_row(repository, ref, sha[:10])
    console.print(refs)
    console.print(f"Failed files: {result.failures}" + (" (see `kyp failures`)" if result.failures else ""))


@app.command()
def failures(
    retry: Annotated[
        bool, typer.Option("--retry", help="Make all of them retryable on the next sync.")
    ] = False,
) -> None:
    """List files that failed to index."""
    control = _state.control
    if retry:
        count = asyncio.run(control.retry_failures())
        console.print(f"[green]{count} files will be retried on the next `kyp sync`.[/green]")
        return
    rows = asyncio.run(control.failures())
    table = Table("repository", "ref", "file", "attempts")
    for repository, ref, artifact_id, attempts in rows:
        table.add_row(repository, ref, artifact_id, str(attempts))
    console.print(table)


@app.command()
def reset(
    graph: Annotated[bool, typer.Option(help="Delete the knowledge graph in Neo4j.")] = True,
    state: Annotated[bool, typer.Option(help="Delete checkpoints, releases, failures.")] = True,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Forget all synced knowledge so the next sync starts from scratch.
    Settings are kept."""
    if not yes:
        typer.confirm(
            f"Delete {'the graph and ' if graph else ''}{'sync state' if state else ''}? "
            "This can't be undone",
            abort=True,
        )
    try:
        asyncio.run(_state.control.reset(state=state, graph=graph))
    except (SyncAlreadyRunningError, SettingsIncompleteError) as exc:
        _fail(str(exc))
    console.print("[green]Reset done. Run `kyp sync` to index again.[/green]")


@app.command()
def query(
    text: str,
    environment: Annotated[str | None, typer.Option("--env")] = None,
    release: Annotated[str | None, typer.Option()] = None,
    limit: Annotated[int, typer.Option(min=1, max=50)] = 10,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Search the indexed knowledge, the way an MCP client would."""
    try:
        results = asyncio.run(
            _state.control.query(text, environment=environment, release=release, limit=limit)
        )
    except (SettingsIncompleteError, KeyError, ValueError) as exc:
        _fail(str(exc))
        return
    if as_json:
        console.print_json(json.dumps(results, default=str))
        return
    for result in results:
        console.print(f"• {result.get('summary')}  [dim]{result.get('provenance')}[/dim]")
    if not results:
        console.print("[yellow]No results.[/yellow]")


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Use 0.0.0.0 only behind a firewall/proxy.")] = (
        "127.0.0.1"
    ),
    port: Annotated[int, typer.Option()] = 8000,
    ui: Annotated[bool, typer.Option(help="Serve the admin web UI under /ui.")] = True,
    background_sync: Annotated[
        bool, typer.Option(help="Sync every reconciliation_interval_seconds.")
    ] = True,
) -> None:
    """Run the MCP server, the webhook route and the admin web UI (at /ui).
    The web UI needs KYP_ADMIN_USERNAME and KYP_ADMIN_PASSWORD."""
    from know_your_project.server import serve as run_server

    logging.getLogger("know_your_project").setLevel(logging.INFO)
    try:
        asyncio.run(
            run_server(
                _state.control, host=host, port=port, ui=ui, background_sync=background_sync
            )
        )
    except AdminNotConfiguredError as exc:
        _fail(f"{exc} (or pass --no-ui)")
    except KeyboardInterrupt:
        pass


def main() -> None:
    app()
