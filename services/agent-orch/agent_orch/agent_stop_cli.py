"""Commands for agents the service has stopped. A lead can report a refusal, all else is for the front desk."""

from __future__ import annotations

import argparse


def register(subparsers: argparse._SubParsersAction, request) -> None:
    parser = subparsers.add_parser("agent-stop", help="list stopped agents, report a refusal, rule on one or lift a model stop")
    commands = parser.add_subparsers(dest="agent_stop_command", required=True)
    commands.add_parser("list", help="stopped agents and refusals without a ruling, with incident, thread and cause")
    lift = commands.add_parser("lift", help="after a changed model, let an agent work again; a refusal takes a ruling")
    lift.add_argument("stream_id")
    lift.add_argument("--cause", required=True, choices=("model", "refusal"), help="the cause you have judged")
    lift.add_argument("--reason", required=True)
    report = commands.add_parser("report", help="stop an agent whose provider refused a turn in plain words; for the desk and the agent's lead")
    report.add_argument("stream_id")
    report.add_argument("--reason", required=True, help="name the place and the time in one line, never paste the answer")
    rule = commands.add_parser("rule", help="record the independent ruling on a refusal; the refused agent stays stopped")
    rule.add_argument("--incident", required=True, help="from the message or agent-stop list")
    rule.add_argument("--result", required=True, choices=("clean", "refused"),
                      help="clean lets the thread get a new agent, refused upholds the refusal")
    rule.add_argument("--evidence", required=True, help="where the written review is")
    rule.add_argument("--same-work", help="needed after an earlier refusal on the thread: its incident, or no")
    rule.add_argument("--operator", help="the operator's message, or the question card they answered, that allows clean after a second rejection")

    def run(args: argparse.Namespace) -> int:
        payload = {"type": f"agent.stop.{args.agent_stop_command}"}
        if args.agent_stop_command == "lift":
            payload.update(stream_id=args.stream_id, cause=args.cause, reason=args.reason)
        elif args.agent_stop_command == "report":
            payload.update(stream_id=args.stream_id, reason=args.reason)
        elif args.agent_stop_command == "rule":
            payload.update(incident=args.incident, result=args.result, evidence=args.evidence)
            payload.update({name: value for name in ("same_work", "operator") if (value := getattr(args, name))})
        return request(args, payload)

    for command in commands.choices.values():
        command.add_argument("--from", dest="from_stream_id")
        command.add_argument("--timeout", type=float, default=30.0)
        command.set_defaults(func=run)
