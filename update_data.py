#!/usr/bin/env python3
"""
Incremental $STATCHY ($ETCHY) Buyback & Burn data updater for GitHub Actions.
Zero external dependencies — Python 3 standard library only.

Environment variables:
  SOLANA_RPC_URL   Optional custom Solana mainnet RPC endpoint
                   (default: https://api.mainnet-beta.solana.com)

Usage:
  python3 update_data.py
  python3 update_data.py --force
"""

import argparse
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

ETCHY_MINT = "GM8EysYT8NRSsoULdeYShbRsUdhoUoiB9EN4eW3YETCH"
WBTC_MINT = "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh"
FEE_WALLET = "CwvyvNt9DrvcVjtaPCmkdhsquoNshxFRta7HyzJxSVEw"
DEFAULT_ATA = "7inWQXqiqZ4JVo9jYsWzchLBSoRwsbadMTpw5R4xibr7"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
COINBASE_CANDLES_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=86400"
USER_AGENT = "statchy-updater/1.0 (+https://statchy.fun)"


def log(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def rpc_call(method, params, rpc_url, max_retries=6):
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params,
    }).encode("utf-8")

    last_err = None
    for attempt in range(max_retries):
        req = urllib.request.Request(
            rpc_url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if "error" in body and body["error"] is not None:
                    err_obj = body["error"]
                    code = err_obj.get("code") if isinstance(err_obj, dict) else None
                    # Retry rate limits (-32005, 429) or transient server errors
                    if code in (429, -32005, -32004) and attempt < max_retries - 1:
                        wait = min(30.0, 2.0 * (2 ** attempt))
                        log(f"RPC {method} throttled ({err_obj}); retrying in {wait:.1f}s...")
                        time.sleep(wait)
                        continue
                    raise RuntimeError(f"RPC error on {method}: {err_obj}")
                return body.get("result")
        except urllib.error.HTTPError as e:
            last_err = e
            retry_after = e.headers.get("Retry-After") if e.headers else None
            if e.code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                if retry_after and retry_after.isdigit():
                    wait = min(45.0, float(retry_after))
                else:
                    wait = min(30.0, 2.0 * (2 ** attempt))
                log(f"HTTP {e.code} on {method}; retrying in {wait:.1f}s...")
                time.sleep(wait)
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < max_retries - 1:
                wait = min(20.0, 1.5 * (attempt + 1))
                log(f"Error on {method} ({e}); retrying in {wait:.1f}s...")
                time.sleep(wait)
                continue
            raise
    raise last_err


def fetch_token_supply(rpc_url):
    res = rpc_call("getTokenSupply", [ETCHY_MINT], rpc_url)
    val = res.get("value", {})
    if "uiAmountString" in val and val["uiAmountString"] is not None:
        return float(val["uiAmountString"])
    if "uiAmount" in val and val["uiAmount"] is not None:
        return float(val["uiAmount"])
    decimals = int(val.get("decimals", 6))
    return float(val["amount"]) / (10 ** decimals)


def fetch_new_signatures(ata, until_sig, rpc_url, max_pages=10):
    all_sigs = []
    before = None
    for _ in range(max_pages):
        opts = {"limit": 1000}
        if until_sig:
            opts["until"] = until_sig
        if before:
            opts["before"] = before
        page = rpc_call("getSignaturesForAddress", [ata, opts], rpc_url) or []
        if not page:
            break
        all_sigs.extend(page)
        if len(page) < 1000:
            break
        before = page[-1]["signature"]
        time.sleep(0.3)
    return all_sigs


def summarize_tx(tx, fallback_block_time=None):
    if not tx or not tx.get("meta") or tx["meta"].get("err") is not None:
        return None
    burns = []
    msg = tx.get("transaction", {}).get("message", {})
    all_ins = list(msg.get("instructions") or [])
    for group in (tx["meta"].get("innerInstructions") or []):
        all_ins.extend(group.get("instructions") or [])

    for ins in all_ins:
        p = ins.get("parsed")
        if not isinstance(p, dict):
            continue
        ix_type = str(p.get("type", "")).lower()
        if ix_type.startswith("burn"):
            info = p.get("info") or {}
            if info.get("mint") == ETCHY_MINT:
                ta = info.get("tokenAmount")
                if isinstance(ta, dict) and ta.get("uiAmountString") is not None:
                    burns.append(float(ta["uiAmountString"]))
                elif isinstance(ta, dict) and ta.get("uiAmount") is not None:
                    burns.append(float(ta["uiAmount"]))
                elif info.get("amount") is not None:
                    burns.append(float(info["amount"]) / 1e6)

    def bal_map(lst):
        out = {}
        for b in (lst or []):
            key = (b.get("mint"), b.get("owner"), b.get("accountIndex"))
            uta = b.get("uiTokenAmount") or {}
            val = uta.get("uiAmountString")
            if val is None:
                val = uta.get("uiAmount") or 0
            out[key] = float(val)
        return out

    pre = bal_map(tx["meta"].get("preTokenBalances"))
    post = bal_map(tx["meta"].get("postTokenBalances"))
    etchy_delta = 0.0
    wbtc_delta = 0.0
    for key in set(pre) | set(post):
        mint, owner, _ = key
        if owner != FEE_WALLET:
            continue
        dv = post.get(key, 0.0) - pre.get(key, 0.0)
        if mint == ETCHY_MINT:
            etchy_delta += dv
        elif mint == WBTC_MINT:
            wbtc_delta += dv

    bt = tx.get("blockTime")
    if bt is None:
        bt = fallback_block_time
    return {
        "t": int(bt) if bt is not None else int(time.time()),
        "burns": burns,
        "etchy_delta": round(etchy_delta, 8),
        "wbtc_delta": round(wbtc_delta, 8),
    }


def fetch_coinbase_btc_prices(existing_prices):
    prices = dict(existing_prices or {})
    try:
        req = urllib.request.Request(
            COINBASE_CANDLES_URL,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            candles = json.loads(resp.read().decode("utf-8"))
        updated_days = 0
        for c in candles:
            if not isinstance(c, list) or len(c) < 5:
                continue
            day_iso = datetime.datetime.fromtimestamp(
                int(c[0]), tz=datetime.timezone.utc
            ).strftime("%Y-%m-%d")
            if day_iso < "2026-10-13":
                continue
            close_px = round(float(c[4]), 2)
            if close_px > 0:
                if day_iso not in prices or prices[day_iso] != close_px:
                    prices[day_iso] = close_px
                    updated_days += 1
        log(f"Coinbase BTC/USD candles fetched ({len(candles)} days, {updated_days} updated).")
    except Exception as e:
        log(f"Warning: Coinbase BTC/USD fetch failed ({e}); keeping existing prices.")
    return prices


def compute_hourly24(pairs_list, unmatched_list):
    all_ts = [p[1] for p in pairs_list] + [u[0] for u in unmatched_list]
    if not all_ts:
        return []
    end_ts = max(all_ts)
    start_ts = end_ts - 24 * 3600
    cum_bb = sum(p[2] for p in pairs_list if p[1] <= start_ts)
    cum_sm = sum(u[1] for u in unmatched_list if u[0] <= start_ts)
    out = []
    for k in range(24):
        b_start = start_ts + k * 3600
        b_end = b_start + 3600
        bb = [p[2] for p in pairs_list if b_start < p[1] <= b_end]
        sm = [u[1] for u in unmatched_list if b_start < u[0] <= b_end]
        bb_sum = sum(bb)
        sm_sum = sum(sm)
        cum_bb += bb_sum
        cum_sm += sm_sum
        out.append([
            b_end,
            len(bb),
            round(bb_sum, 2),
            len(sm),
            round(sm_sum, 2),
            round(cum_bb, 2),
            round(cum_bb + cum_sm, 2),
        ])
    return out


def utc_day(ts):
    return datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc).strftime("%Y-%m-%d")


def main():
    parser = argparse.ArgumentParser(description="Update Statchy burn data.json incrementally.")
    parser.add_argument("--force", action="store_true", help="Write data.json even if no new burns or supply change.")
    parser.add_argument("--data", default=None, help="Path to data.json (default: ./data.json beside script)")
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    data_path = args.data or os.path.join(script_dir, "data.json")
    rpc_url = os.environ.get("SOLANA_RPC_URL", DEFAULT_RPC).strip() or DEFAULT_RPC

    if not os.path.exists(data_path):
        log(f"Error: {data_path} not found.")
        sys.exit(1)

    with open(data_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    ata = data.get("tokenAccount") or DEFAULT_ATA
    until_sig = data.get("latestAtaSignature")
    old_supply = float(data.get("onchainSupply", 0.0))
    old_btc_prices = dict(data.get("btcPrices") or {})

    log(f"Loaded {data_path}: {len(data.get('pairs', []))} buybacks, {len(data.get('unmatched', []))} smaller burns, latestSig={str(until_sig)[:10]}...")

    # 1. Fetch current on-chain SPL token supply
    new_supply = round(fetch_token_supply(rpc_url), 6)
    supply_changed = abs(new_supply - old_supply) > 1e-6
    log(f"On-chain $ETCHY supply: {new_supply:,.6f} (prev: {old_supply:,.6f}, changed={supply_changed})")

    # 2. Fetch new signatures since latestAtaSignature
    raw_sigs = fetch_new_signatures(ata, until_sig, rpc_url)
    ok_sigs = [s for s in raw_sigs if s.get("err") is None]
    log(f"Found {len(raw_sigs)} new ATA signatures ({len(ok_sigs)} succeeded).")

    # 3. Fetch and summarize each new transaction (newest-first order)
    tx_summaries = {}
    order = []
    for idx, entry in enumerate(ok_sigs):
        sig = entry["signature"]
        order.append(sig)
        tx = rpc_call(
            "getTransaction",
            [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
            rpc_url,
        )
        tx_summaries[sig] = summarize_tx(tx, fallback_block_time=entry.get("blockTime"))
        if idx < len(ok_sigs) - 1:
            time.sleep(0.2)

    # 4. Match new burns to buys (exact verified logic from recent.py / scan_ata.py)
    existing_pair_sigs = {p[4] for p in data.get("pairs", [])}
    existing_small_sigs = {u[2] for u in data.get("unmatched", [])}

    new_pairs = []
    new_small = []
    newest_burn_sig = None

    burn_indices = [
        (i, s) for i, s in enumerate(order)
        if tx_summaries.get(s) and tx_summaries[s]["burns"]
    ]

    for i, b_sig in burn_indices:
        if newest_burn_sig is None:
            newest_burn_sig = b_sig
        if b_sig in existing_pair_sigs or b_sig in existing_small_sigs:
            continue

        b_info = tx_summaries[b_sig]
        amt = round(sum(b_info["burns"]), 6)
        if amt <= 0:
            continue

        buy_sig = None
        spent_wbtc = 0.0

        # Check older txs in the window (newest-first, so older = higher index)
        for j in range(i + 1, min(i + 40, len(order))):
            cand_sig = order[j]
            cand = tx_summaries.get(cand_sig)
            if not cand:
                break
            if cand["burns"]:
                break
            g = cand["etchy_delta"]
            w = cand["wbtc_delta"]
            if abs(g - amt) < 1e-4 and w < -0.0001:
                buy_sig = cand_sig
                spent_wbtc = round(-w, 8)
                break

        # Fallback: same-tx buy + burn
        if buy_sig is None and b_info["wbtc_delta"] < -0.0001:
            buy_sig = b_sig
            spent_wbtc = round(-b_info["wbtc_delta"], 8)

        if buy_sig is not None and abs(spent_wbtc - 0.0025) < 1e-4:
            new_pairs.append({
                "t": b_info["t"],
                "burned": amt,
                "buySig": buy_sig,
                "burnSig": b_sig,
            })
            existing_pair_sigs.add(b_sig)
        else:
            new_small.append([b_info["t"], amt, b_sig])
            existing_small_sigs.add(b_sig)

    log(f"Parsed {len(new_pairs)} new buyback rounds and {len(new_small)} new smaller burns.")

    # 5. Fetch latest Coinbase BTC/USD daily candles
    btc_prices = fetch_coinbase_btc_prices(old_btc_prices)

    # Check if any day with burns was missing a BTC price and is now filled
    all_burn_days = {utc_day(p[1]) for p in data.get("pairs", [])} | {utc_day(p["t"]) for p in new_pairs}
    missing_btc_filled = any(
        (d not in old_btc_prices) and (d in btc_prices) for d in all_burn_days
    )

    if not new_pairs and not new_small and not supply_changed and not missing_btc_filled and not args.force:
        log("No new burns, no supply change, and no missing BTC prices filled. Skipping write.")
        return

    # 6. Merge & sort chronologically, assigning sequential round numbers
    pairs = list(data.get("pairs", []))
    max_round = max((int(p[0]) for p in pairs), default=0)
    new_pairs.sort(key=lambda x: (x["t"], x["burnSig"]))
    for np in new_pairs:
        max_round += 1
        pairs.append([max_round, np["t"], np["burned"], np["buySig"], np["burnSig"]])

    unmatched = list(data.get("unmatched", []))
    unmatched.extend(new_small)
    unmatched.sort(key=lambda x: (x[0], x[2]))

    # 7. Recompute aggregates, Est. USD, and hourly24
    latest_ts = max(
        [p[1] for p in pairs] + [u[0] for u in unmatched],
        default=int(time.time()),
    )
    updated_at = datetime.datetime.fromtimestamp(
        latest_ts, tz=datetime.timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    latest_px = btc_prices[max(btc_prices.keys())] if btc_prices else 0.0
    est_usd = sum(0.0025 * btc_prices.get(utc_day(p[1]), latest_px) for p in pairs)
    hourly24 = compute_hourly24(pairs, unmatched)

    # Advance latestAtaSignature only to the newest processed burn signature
    # so any in-flight buy tx without its burn yet will be picked up next run.
    new_latest_sig = newest_burn_sig or until_sig

    updated_data = {
        "updatedAt": updated_at,
        "latestAtaSignature": new_latest_sig,
        "tokenAccount": ata,
        "onchainSupply": new_supply,
        "buybackRounds": len(pairs),
        "buybackBurned": round(sum(p[2] for p in pairs), 6),
        "totalWbtc": round(len(pairs) * 0.0025, 6),
        "smallBurnCount": len(unmatched),
        "smallBurned": round(sum(u[1] for u in unmatched), 6),
        "reportedUsd": round(est_usd, 2),
        "pairs": pairs,
        "unmatched": unmatched,
        "hourly24": hourly24,
        "btcPrices": dict(sorted(btc_prices.items())),
    }

    tmp_path = data_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(updated_data, f, separators=(",", ":"))
    os.replace(tmp_path, data_path)

    log(
        f"Updated {data_path}: round #{updated_data['buybackRounds']} "
        f"({updated_data['updatedAt']}), supply={updated_data['onchainSupply']:,.2f}, "
        f"size={os.path.getsize(data_path):,} bytes."
    )


if __name__ == "__main__":
    main()
