import argparse
import os
import platform
import sys

__all__ = [
    "COMMAND_LINE_ARGS"
]


COMMAND_LINE_ARGS = None

# The programs this module defines arguments for.  Only these may consume the process argv:
# any other importer (pytest, `python -m ...`, an embedder) owns its own flags, and parsing
# them here kills the host process with a SystemExit(2) no `except Exception` can catch.
OWNED_PROGRAMS = {'run.py', 'update.py', 'install.py', 'mizedit.py', 'restore.py', 'testdriver.py'}


def add_setup_arguments(parser: argparse.ArgumentParser, *, ignored: bool = False) -> None:
    """Declare the setup console's three switches on *parser*.

    They decide whether ``run.py`` starts the setup console. Every launcher forwards its WHOLE
    argument list to the program it starts next — ``run.sh`` / ``run.cmd`` hand the same argv to
    ``update.py`` after an autoupdate, ``install.sh`` / ``install.cmd`` hand it to ``install.py`` —
    so those two must ACCEPT these switches and ignore them. An undeclared argument is argparse's
    exit 2, which turns a working launcher flag into an error message halfway through a boot.
    """
    suffix = " Ignored here; only run.py acts on it." if ignored else ""
    parser.add_argument('--setup', action='store_true', default=False,
                        help='Start the setup console for an unconfigured installation '
                             '(local only). Ignored on a configured one, where the setup '
                             'window is closed.' + suffix)
    parser.add_argument('--no-web-setup', action='store_true', default=False, dest='no_web_setup',
                        help='Never start the setup console; use the command line installer '
                             '(headless/CI)' + suffix)
    parser.add_argument('--no-browser', action='store_true', default=False, dest='no_browser',
                        help='Do not open a browser for the setup console' + suffix)


if not COMMAND_LINE_ARGS:
    program = os.path.basename(sys.argv[0])
    parser = argparse.ArgumentParser(prog=program, description="Welcome to DCSServerBot!",
                                     epilog='If unsure about the parameters, please check the documentation.')
    parser.add_argument('-c', '--config', help='Path to configuration', default='config')
    if program == 'run.py':
        parser.add_argument('-n', '--node', help='Node name', default=platform.node())
        parser.add_argument('-x', '--noupdate', action='store_true', help='Do not autoupdate')
        parser.add_argument('-s', '--secret', action='store_true', help='Reveal all stored passwords')
        parser.add_argument('-a', '--restarted', action='store_true', help='Indicates if the bot was restarted')
        parser.add_argument('-p', '--ping', action='store_true', help='Ping Google DNS on startup to assure internet connection')
        add_setup_arguments(parser)
    elif program == 'update.py':
        parser.add_argument('-n', '--node', help='Node name', default=platform.node())
        parser.add_argument('-r', '--no-restart', action='store_true', default=False,
                            help="don't start DCSServerBot after the update")
        parser.add_argument('-i', '--install', action='store_true', default=False,
                            help='Install requirements.txt only')
        parser.add_argument('-a', '--restarted', action='store_true', help='Indicates if the bot was restarted')
        parser.add_argument('-p', '--ping', action='store_true', help='Ping Google DNS on startup to assure internet connection')
        # a launcher forwards its whole argv here after an autoupdate (see add_setup_arguments)
        add_setup_arguments(parser, ignored=True)
    elif program == 'install.py':
        parser.add_argument('-n', '--node', help='Node name', default=platform.node())
        parser.add_argument('-u', '--user', help='Database username', default='dcsserverbot')
        parser.add_argument('-d', '--database', help='Database name', default='dcsserverbot')
        # a launcher forwards its whole argv here (see add_setup_arguments)
        add_setup_arguments(parser, ignored=True)
    elif program == 'mizedit.py':
        parser.add_argument('-m', '--mizfile', help='Mission to patch', required=True)
        parser.add_argument('-p', '--preset', help='Preset to use, can be comma-separated')
        parser.add_argument('-f', '--presets-file', help='Presets file', default='presets.yaml')
    elif program == 'restore.py':
        parser.add_argument('-n', '--node', help='Node name', default=platform.node())
    elif program == 'testdriver.py':
        parser.add_argument('-n', '--node', help='Node name', default='TestNode')
    if program in OWNED_PROGRAMS:
        COMMAND_LINE_ARGS = parser.parse_args()
    else:
        COMMAND_LINE_ARGS = parser.parse_args([])
