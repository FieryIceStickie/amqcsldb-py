"""Load saved queues for terminal review and execution."""

import asyncio
import json
import os
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, cast

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TaskID, TextColumn, TimeElapsedColumn

from amqcsl import AsyncDBClient
from amqcsl.queues import GroupedQueue, GroupedQueueOptions, Queue, StandardQueue

app = typer.Typer(no_args_is_help=True, help='Display and run saved queues.')


class TargetKind(StrEnum):
    """Grouped queue target categories accepted by ``--kind``."""

    TRACKS = 'tracks'
    SONGS = 'songs'
    ARTISTS = 'artists'


def _parse_kinds(values: list[str] | None) -> list[TargetKind] | None:
    """Split comma-separated ``--kind`` values into target categories.

    Args:
        values: Raw option values, possibly repeated.

    Returns:
        The selected categories, or None when the option wasn't given.

    Raises:
        BadParameter: A value isn't a known target category.
    """
    if values is None:
        return None
    kinds: list[TargetKind] = []
    for value in values:
        for name in value.split(','):
            try:
                kinds.append(TargetKind(name.strip()))
            except ValueError:
                choices = ', '.join(TargetKind)
                raise typer.BadParameter(
                    f'Unknown kind {name.strip()!r}; expected {choices}', param_hint='--kind'
                ) from None
    return kinds


def _load_queue(path: Path) -> Queue[Any]:
    """Restore a saved queue using the concrete type recorded in its JSON.

    Args:
        path: Queue file to read without modifying it.

    Returns:
        A standard or grouped queue containing the saved work.

    Raises:
        BadParameter: The file cannot be read or restored as a supported queue.
    """
    try:
        with path.open(encoding='utf-8') as stream:
            data: object = json.load(stream)
        if not isinstance(data, dict):
            raise TypeError('Expected a queue JSON object')
        document = cast(dict[str, Any], data)
        match document.get('queue_type'):
            case StandardQueue.queue_type:
                return StandardQueue.from_json(document)
            case GroupedQueue.queue_type:
                return GroupedQueue.from_json(document)
            case unknown:
                raise ValueError(f'Unsupported queue type: {unknown!r}')
    except (OSError, ValueError, TypeError, ExceptionGroup) as error:
        raise typer.BadParameter(f'Cannot load queue: {error}', param_hint='path') from error


@app.command()
def display(
    path: Annotated[
        Path,
        typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True, help='Saved queue JSON file'),
    ],
    kind: Annotated[
        list[str] | None,
        typer.Option(
            metavar='tracks,songs,artists',
            help='Only show these comma-separated targets in a grouped queue',
        ),
    ] = None,
    only_metadata_removals: Annotated[
        bool,
        typer.Option(
            '--only-metadata-removals',
            help='Only show tracks and songs with metadata removals in a grouped queue',
        ),
    ] = False,
) -> None:
    """Display a saved queue on stdout without contacting the database.

    Args:
        path: Saved queue JSON file.
        kind: Comma-separated grouped queue target categories to show, or None for all of them.
        only_metadata_removals: Whether to hide tracks and songs without metadata removals.
    """
    kinds = _parse_kinds(kind)
    queue = _load_queue(path)
    if not isinstance(queue, GroupedQueue):
        if kinds or only_metadata_removals:
            raise typer.BadParameter('Filters are only supported for grouped queues')
        Console().print(queue.display())
        return
    options = GroupedQueueOptions(only_metadata_removals=only_metadata_removals)
    if kinds:
        options['kinds'] = {target.value for target in kinds}
    Console().print(queue.display(options))


@app.command()
def run(
    path: Annotated[
        Path,
        typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True, help='Saved queue JSON file'),
    ],
) -> None:
    """Run a saved queue and write remaining work as JSON to stdout.

    Show progress on stderr. Read AMQ_USERNAME, AMQ_PASSWORD, and SESSION_PATH from the environment or
    the current directory's .env file. Leave the input queue file unchanged.

    Args:
        path: Saved queue JSON file.
    """
    queue = _load_queue(path)
    load_dotenv(Path.cwd() / '.env')
    asyncio.run(_run_queue(queue))


async def _run_queue(queue: Queue[Any]) -> None:
    """Process a restored queue with async workers and write recovery JSON to stdout.

    Args:
        queue: Pending work to process using the environment's client settings.
    """
    session_path = os.getenv('SESSION_PATH')
    if not session_path:
        raise typer.BadParameter('SESSION_PATH is required; run amqcsl init to configure it')
    async with AsyncDBClient(
        username=os.getenv('AMQ_USERNAME'),
        password=os.getenv('AMQ_PASSWORD'),
        session_path=Path(session_path),
    ) as client:
        total = len(queue)
        # Keep stdout for the recovery JSON
        with Progress(
            TextColumn('[progress.description]{task.description}'),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=Console(stderr=True),
            redirect_stdout=False,
        ) as progress:
            task = progress.add_task('Running queue', total=total)
            watcher = asyncio.create_task(_watch_progress(queue, total, progress, task))
            try:
                await client.process_queue(queue)
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                progress.update(task, completed=total - len(queue))


async def _watch_progress(queue: Queue[Any], total: int, progress: Progress, task: TaskID) -> None:
    """Count finished bundles as they leave the queue until cancelled.

    Args:
        queue: Queue being processed.
        total: Pending bundles when processing started.
        progress: Progress display to update.
        task: Progress task tracking the queue.
    """
    while True:
        progress.update(task, completed=total - len(queue))
        await asyncio.sleep(0.2)
