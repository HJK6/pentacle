"""Count observed Codex work flags from hourly logs and reviewed receipt IDs."""
import argparse
import json
import sys


def counts(lines, legitimate):
    flagged = set()
    for line in lines:
        _, marker, value = line.rpartition("edit_gate ")
        if not marker:
            continue
        try:
            record = json.loads(value)
        except ValueError:
            continue  # Other diagnostics and partial lines are not observations.
        if (isinstance(record, dict) and record.get("route") == "codex"
                and record.get("outcome") == "would_refuse" and isinstance(record.get("receipt"), str)
                and record["receipt"]):
            flagged.add(record["receipt"])
    confirmed = set(legitimate)
    return dict(flagged=len(flagged), legitimate=len(flagged & confirmed), unmatched=len(confirmed - flagged))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legitimate", type=argparse.FileType("r"), help="One reviewed receipt per line")
    args = parser.parse_args()
    receipts = (line.strip() for line in args.legitimate or () if line.strip())
    print(json.dumps(counts(sys.stdin, receipts)))
