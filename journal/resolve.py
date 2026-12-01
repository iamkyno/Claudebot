"""Settle an order the bot couldn't confirm. Check Exness first.

python -m journal.resolve                     list unconfirmed orders
python -m journal.resolve ID --ticket TICKET  it was placed: track this position
python -m journal.resolve ID --not-placed     it wasn't placed: unblock the symbol
"""

import argparse

from config.settings import ROOT, load_config
from journal.store import Journal


def main(argv=None, journal=None):
    p = argparse.ArgumentParser(description="Settle an order the bot couldn't confirm.")
    p.add_argument("id", type=int, nargs="?")
    how = p.add_mutually_exclusive_group()
    how.add_argument("--ticket", type=int, help="the order's position ID on Exness")
    how.add_argument("--not-placed", action="store_true")
    args = p.parse_args(argv)
    chosen = args.ticket is not None or args.not_placed
    if (args.id is not None) != chosen:
        p.error("give an order ID with --ticket or --not-placed, or nothing to list orders")
    if args.ticket is not None and args.ticket <= 0:
        p.error("--ticket must be a positive number")
    journal = journal or Journal(ROOT / load_config()["journal"]["path"])
    if args.id is None:
        rows = journal.pending_orders("live")
        for o in rows:
            print(f"#{o['id']}  {o['side']} {o['volume']} {o['symbol']}  sent {o['opened_at']}  "
                  f"operation {o['operation_id'] or 'unknown'}")
        if not rows:
            print("No unconfirmed orders.")
        return
    if args.ticket in journal.tickets("live"):
        p.error(f"ticket {args.ticket} already belongs to another order")
    done = (journal.reject_order(args.id, "marked not placed by hand") if args.not_placed
            else journal.confirm_order(args.id, args.ticket, "ticket set by hand"))
    if not done:
        p.error(f"order #{args.id} isn't unconfirmed")
    print(f"Order #{args.id} settled.")


if __name__ == "__main__":
    main()
