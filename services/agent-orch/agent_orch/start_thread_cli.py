"""A start and a schedule name their thread, or no thread with a reason."""
from __future__ import annotations


def add_arguments(parser) -> None:
    # The daemon refuses both together with its own code, so argparse does not.
    parser.add_argument("--thread", dest="start_thread_id", metavar="THREAD_ID",
                        help="Ordinary thread this start belongs to, stored with it. Give this or --no-thread.")
    parser.add_argument("--home-message-id", metavar="MESSAGE_ID",
                        help="Original Home message for this work. Use with --thread for its open discussion, "
                             "or for a closed thread that this message asks to reopen.")
    parser.add_argument("--no-thread", dest="no_thread_reason", metavar="REASON",
                        help="This start belongs to no thread, and why (at most 1024 characters). A front desk start "
                             "is then listed in 'thread-ledger audit'.")


def fields(args) -> dict[str, str]:
    given = {"thread_id": getattr(args, "start_thread_id", None),
             "home_message_id": getattr(args, "home_message_id", None),
             "no_thread_reason": getattr(args, "no_thread_reason", None)}
    return {key: value for key, value in given.items() if value is not None}
