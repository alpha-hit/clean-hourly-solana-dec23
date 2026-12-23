#!/usr/bin/env python3
"""Contract + behaviour tests for Harbourlight on synthetic hourly bars.

Simulates the bars-replay/v1 harness: one hello, then 72 batch messages,
expecting exactly one reply per batch. Fills at the bar close with a
0.1% cost per side so cash, positions and equity evolve like the replay.
"""
import json
import math
import subprocess
import sys

SYMBOLS = ["SOL", "RAY", "WIF", "POPCAT", "JITOSOL", "WETH", "FARTCOIN"]
START_CASH = 10_000 * 10 ** 6


def path(kind, idx, bars=72):
    base = 80.0 + 23 * idx
    out = []
    for t in range(bars):
        if kind == "uptrend":
            p = base * math.exp(0.005 * t) * (1 + 0.008 * math.sin(t / 4 + idx))
        elif kind == "reclaim":
            p = base * math.exp(-0.014 * t) if t < 28 else \
                base * math.exp(-0.392 + 0.011 * (t - 28))
            p *= 1 + 0.006 * math.sin(t / 3 + idx)
        elif kind == "crash":
            p = base * math.exp(-0.022 * t)
        elif kind == "chop":
            p = base * (1 + 0.03 * math.sin(t / 2.5 + idx))
        else:
            p = base * (1 + 0.0015 * math.sin(t / 6 + idx))
        out.append(p)
    return out


def run(kind):
    paths = {s: path(kind, i) for i, s in enumerate(SYMBOLS)}
    proc = subprocess.Popen([sys.executable, "main.py"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    cash, positions, replies, orders = float(START_CASH), {}, [], []

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    send({"type": "hello", "capital": {"quote_scale": 6},
          "symbols": [{"symbol": s, "price_scale": 6, "qty_scale": 6}
                      for s in SYMBOLS]})
    for seq in range(72):
        equity = cash + sum(positions[s] * paths[s][seq] * 10 ** 6
                            for s in positions)
        send({"type": "batch", "seq": seq,
              "bars": [{"symbol": s, "c": str(int(paths[s][seq] * 10 ** 6)),
                        "c_depth": [str(50_000_000 * 10 ** 6)]}
                       for s in SYMBOLS],
              "account": {"equity_quote_units": str(int(equity)),
                          "cash_quote_units": str(int(cash)),
                          "positions": [
                              {"symbol": s,
                               "qty": str(int(positions[s] * 10 ** 6)),
                               "cost_quote_units": "0"}
                              for s in sorted(positions)
                              if positions[s] > 0]}})
        line = proc.stdout.readline()
        assert line, "no reply for batch %d" % seq
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq, reply
        assert len(reply["orders"]) <= 10
        replies.append(reply)
        for order in reply["orders"]:
            orders.append((seq, order, equity))
            price = paths[order["symbol"]][seq]
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                cap = 0.51 if order["symbol"] == "SOL" else 0.19
                assert 0 < notional <= cap * equity, order
                assert notional <= cash + 1, order
                cash -= notional
                positions[order["symbol"]] = \
                    positions.get(order["symbol"], 0.0) \
                    + notional * 0.999 / (price * 10 ** 6)
            else:
                assert order["side"] == "sell", order
                qty = int(order["qty"]) / 10 ** 6
                held = positions.get(order["symbol"], 0.0)
                assert 0 < qty <= held * 1.001 + 1e-9, (order, held)
                cash += qty * price * 10 ** 6 * 0.999
                positions[order["symbol"]] = held - qty
    send({"type": "done"})
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    final = cash + sum(positions[s] * paths[s][-1] * 10 ** 6
                       for s in positions if positions[s] > 0)
    return replies, orders, final


def check_schema(orders):
    ids = set()
    for _seq, order, _eq in orders:
        assert order["side"] in ("buy", "sell")
        assert order["symbol"] in SYMBOLS
        assert order["max_slippage_bps"] == 100
        assert order["client_id"] not in ids
        ids.add(order["client_id"])
        if order["side"] == "buy":
            assert int(order["notional_quote_units"]) >= 1_000_000
            assert "qty" not in order
        else:
            assert int(order["qty"]) > 0
            assert "notional_quote_units" not in order


def main():
    for kind in ("uptrend", "reclaim", "crash", "chop", "flat"):
        replies, orders, equity = run(kind)
        assert len(replies) == 72
        check_schema(orders)
        print("%-8s orders=%3d final_equity=%.2f USDC"
              % (kind, len(orders), equity / 10 ** 6))

    first, _, _ = run("reclaim")
    second, _, _ = run("reclaim")
    assert json.dumps(first, sort_keys=True) == \
        json.dumps(second, sort_keys=True)
    print("deterministic: identical replies on replay")

    _r, orders, equity = run("uptrend")
    assert len(orders) >= 6, len(orders)
    assert equity > START_CASH, equity
    print("uptrend participation + profit: ok (%d orders)" % len(orders))

    _r, _o, equity = run("crash")
    assert equity > 0.65 * START_CASH, equity
    print("crash preservation: ok (kept %.1f%%)"
          % (100.0 * equity / START_CASH))
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
