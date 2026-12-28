"""Commands of the front desk for agents the service has stopped."""

from __future__ import annotations

import argparse


def register(subparsers: argparse._SubParsersAction, request) -> None:
    parser = subparsers.add_parser("agent-stop", help="front desk only: list stopped agents, or lift one stop")
    commands = parser.add_subparsers(dest="agent_stop_command", required=True)
    commands.add_parser("list", help="agents the service has stopped, with cause and time")
    lift = commands.add_parser("lift", help="let an agent work again; its ordered model stays the same")
    lift.add_argument("stream_id")
    lift.add_argument("--cause", required=True, choices=("model", "refusal"), help="the cause you have judged")
    lift.add_argument("--reason", required=True)

    def run(args: argparse.Namespace) -> int:
        payload = {"type": f"agent.stop.{args.agent_stop_command}"}
        if args.agent_stop_command == "lift":
            payload.update(stream_id=args.stream_id, cause=args.cause, reason=args.reason)
        return request(args, payload)

    for command in commands.choices.values():
        command.add_argument("--from", dest="from_stream_id")
        command.add_argument("--timeout", type=float, default=30.0)
        command.set_defaults(func=run)
