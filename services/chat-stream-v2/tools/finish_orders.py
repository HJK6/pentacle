#!/usr/bin/env python3
"""Run the order test of the thread finish at full length: every order of four actions and long random ones.

    python3 tools/finish_orders.py                          all of it, one worker per part
    python3 tools/finish_orders.py --seed 7 --depth 0       the random orders of an earlier run
    python3 tools/finish_orders.py --order "W J C"          one order, action by action

Exit 0: every order ends as `Model` in tests/test_thread_finish_orders.py says. The letters are explained there."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import subprocess
import sys

SERVICE = Path(__file__).resolve().parents[1]
FIRST = "WwPpDdQqHTLENbnjSsJMIiGAaczOoVvUeKXfZ"
STARTS = ("thread", "chat", "main", "legacy", "plain")
MARK = "FINISH ORDERS "
#: Longer than any part takes. The parts have no other limit.
LIMIT_S = 3000


def run(part):
    env = dict(os.environ, FINISH_ORDERS=json.dumps([part]), PYTHONDONTWRITEBYTECODE="1")
    done = subprocess.run([sys.executable, "-m", "pytest", "-c", "pytest.ini", "-p", "no:cacheprovider", f"--timeout={LIMIT_S}", "--tb=short",
                           "-sq", "tests/test_thread_finish_orders.py"], cwd=SERVICE, env=env, capture_output=True, text=True)
    lines = done.stdout.splitlines()
    found = next((json.loads(line.partition(MARK)[2]) for line in lines if MARK in line), None)
    return part, done.returncode, found, lines


def parts(args):
    if args.order:
        return [dict(start=args.start, orders=args.order)]
    # With the first message in an agent's chat no merge is possible. An old preview matters only for what comes from before.
    orders = [dict(start=start, first=first, depth=args.depth) for start in STARTS for first in ("Uer" if start == "plain" else FIRST)
              if args.depth and not (start == "chat" and first in "MIi")]
    share, rest = divmod(args.random, args.workers)
    shares = [share + (number < rest) for number in range(args.workers)]
    # Every worker has its own seed, made from the one that is printed.
    return orders + [dict(start=STARTS[number % len(STARTS)], random=count, seed=f"{args.seed}/{number}")
                     for number, count in enumerate(shares) if count]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--depth", type=int, default=4, help="length of the complete orders, 0 for none")
    parser.add_argument("--random", type=int, default=21000, help="number of random orders of five to ten actions")
    parser.add_argument("--seed", type=int, default=random.randrange(10**9))
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) * 3 // 4))
    parser.add_argument("--start", choices=STARTS, default="thread")
    parser.add_argument("--order", action="append", help="one order, in letters")
    args = parser.parse_args()
    if not args.order:
        print(f"seed {args.seed}, the same random orders need --seed {args.seed} --random {args.random} --workers {args.workers}", flush=True)
    totals, first, examples, broken = Counter(), Counter(), {}, []
    with ThreadPoolExecutor(args.workers) as pool:
        for part, code, found, lines in pool.map(run, parts(args)):
            if args.order:
                print("\n".join(lines))
            if not found or code != (1 if found["totals"].get("failed") else 0):
                broken.append(part)
                print(json.dumps(part), "did not run to its end:", *lines[-30:], sep="\n", flush=True)
                continue
            totals.update(found["totals"])
            first.update(found["first"])
            for rule, order in found["examples"].items():
                shown = len(order.split()), STARTS.index(part["start"]), order
                examples[rule] = min(shown, examples.get(rule, shown))
    print(json.dumps(dict(sorted(totals.items()))))
    for rule, count in first.most_common():
        print(f"{count} orders break first: {rule}")
    for rule, (_, start, order) in sorted(examples.items()):
        print(f"shortest that breaks '{rule}': --start {STARTS[start]} --order '{order}'")
    return 2 if broken or not totals["orders"] else int(bool(totals["failed"]))


if __name__ == "__main__":
    sys.exit(main())
