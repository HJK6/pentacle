"""Accept retired command-line arguments without exposing a setting."""
import argparse


class _Discard(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        pass


def accept_retired_option(parser: argparse.ArgumentParser, name: str, *, takes_value: bool = False) -> None:
    parser.add_argument(name, action=_Discard, nargs=None if takes_value else 0,
                        default=argparse.SUPPRESS, help=argparse.SUPPRESS)
