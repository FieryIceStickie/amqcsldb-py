import os
import shutil
from enum import StrEnum
from importlib.resources import as_file, files
from pathlib import Path
from typing import Annotated

import typer

from amqcsl.clients._client_consts import DEFAULT_SESSION_PATH

from ._queue import app as queue_app

app = typer.Typer(no_args_is_help=True)
app.add_typer(queue_app, name='queue')


@app.command()
def init(
    dest: Annotated[
        Path,
        typer.Argument(
            default_factory=os.getcwd,
            help='Destination path',
            show_default='Current directory',
        ),
    ],
):
    """Initialize an empty directory with logs, an env file, a gitignore, and a scripts directory.
    If the directory log/ exists, it will error, but otherwise it will append.

    Args:
        dest: Path to script directory, defaults to cwd
        force: Flag to overwrite existing files
    """
    dest.mkdir(parents=True, exist_ok=True)
    template_dir = files('amqcsl') / '_templates'
    with as_file(template_dir) as dir:
        try:
            shutil.copytree(dir / 'log', dest / 'log')
        except FileExistsError:
            typer.echo(f'Error: {dest / "log"} already exists.', err=True)
            raise typer.Exit(code=1)
    with open(dest / '.env', 'a') as file:
        username = input('Enter AMQ bot username (for .env file): ')
        print(f'AMQ_USERNAME="{username}"', file=file)
        password = input('Enter AMQ bot password (for .env file): ')
        print(f'AMQ_PASSWORD="{password}"', file=file)
        session_path = (
            input(
                f'Enter path to file for storing session id (for .env file, defaults to {DEFAULT_SESSION_PATH}, press Enter to skip): '
            )
            or DEFAULT_SESSION_PATH
        )
        print(f'SESSION_PATH="{session_path}"', file=file)
    with open(dest / '.gitignore', 'a') as file:
        for name in (session_path, '.env', 'logs'):
            print(name, file=file)
    os.makedirs(dest / 'logs', exist_ok=True)
    os.makedirs(dest / 'scripts', exist_ok=True)


class Templates(StrEnum):
    simple = 'simple'
    character = 'character'
    async_ = 'async'


@app.command()
def make(
    dest: Annotated[str, typer.Argument(help='Name of the file')],
    template: Annotated[
        Templates,
        typer.Option(
            '--template',
            '-t',
            help='Template to choose from',
            case_sensitive=False,
        ),
    ] = Templates.simple,
):
    """Create a script file from a template

    Args:
        dest: Path to the file
        template: The template to use for the file, defaults to simple

    Raises:
        FileExistsError: File already exists
    """
    dest_path = Path.cwd() / dest
    if dest_path.exists():
        raise FileExistsError(dest_path)

    template_file = files('amqcsl') / f'_templates/scripts/{template}.py.txt'
    with as_file(template_file) as path, open(path, 'r') as file, open(dest_path, 'w') as dest_file:
        dest_file.write(file.read().replace('TEMPLATE_SCRIPT_NAME', dest_path.stem))


@app.command()
def mcp(
    session_path: Annotated[
        Path,
        typer.Option(help='File holding the session cookie'),
    ] = Path(DEFAULT_SESSION_PATH),
    allow_list_edits: Annotated[
        bool,
        typer.Option(help='Allow creating and editing lists, confirming each change with you first'),
    ] = False,
):
    """Run a read-only MCP server over stdio.

    Rereads the session file before every tool call, so an expired cookie can be replaced without a restart.
    """
    try:
        from amqcsl.mcp import build_server
    except ImportError:
        typer.echo(
            'Error: the MCP server needs the mcp extra, install it with: pip install "amqcsldb-py[mcp]"', err=True
        )
        raise typer.Exit(code=1)
    if not session_path.is_file():
        typer.echo(f'Error: session file {session_path} does not exist', err=True)
        raise typer.Exit(code=1)
    build_server(session_path.resolve(), allow_list_edits=allow_list_edits).run()


@app.callback()
def callback():
    """
    Set up scripts and display or run saved queues.
    """
