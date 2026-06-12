"""Multi-chain wallet monitor bot.

Monitors watched wallets across EVM chains via Etherscan V2 and on Solana via
Solana RPC. Emits concise alerts for new native/token transfers.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv()

ETHERSCAN_API = "https://api.etherscan.io/v2/api"
SOLANA_RPC = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
DEFAULT_STATE_FILE = "state.json"
DEFAULT_WATCHLIST_FILE = "wallets.txt"

EVM_CHAINS = {
    "ethereum": {"chainid": "1", "symbol": "ETH"},
    "base": {"chainid": "8453", "symbol": "ETH"},
    "arbitrum": {"chainid": "42161", "symbol": "ETH"},
    "optimism": {"chainid": "10", "symbol": "ETH"},
    "polygon": {"chainid": "137", "symbol": "MATIC"},
    "bsc": {"chainid": "56", "symbol": "BNB"},
}

EXPLORER_TX_URLS = {
    "ethereum": "https://etherscan.io/tx/{tx_hash}",
    "base": "https://basescan.org/tx/{tx_hash}",
    "arbitrum": "https://arbiscan.io/tx/{tx_hash}",
    "optimism": "https://optimistic.etherscan.io/tx/{tx_hash}",
    "polygon": "https://polygonscan.com/tx/{tx_hash}",
    "bsc": "https://bscscan.com/tx/{tx_hash}",
    "solana": "https://solscan.io/tx/{tx_hash}",
}


@dataclass
class WalletConfig:
    chain: str
    label: str
    address: str


@dataclass
class WalletEvent:
    chain: str
    label: str
    address: str
    event_type: str
    direction: str
    asset_symbol: str
    amount: str
    counterparty: str
    tx_hash: str
    explorer_url: str
    timestamp: int
    note: str = ""


class TelegramSender:
    def __init__(self, token: str, chat_id: str) -> None:
        self.token = token
        self.chat_id = chat_id
        self.enabled = bool(token and chat_id)
        self.client = httpx.Client(timeout=15)

    def send(self, text: str) -> bool:
        if not self.enabled:
            return False
        try:
            response = self.client.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={
                    "chat_id": self.chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            return response.json().get("ok", False)
        except Exception as exc:
            print(f"[telegram] Send failed: {exc}")
            return False

    def close(self) -> None:
        self.client.close()


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data = self._load()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"seen": {}}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {"seen": {}}

    def has_seen(self, scope: str, item_id: str) -> bool:
        return item_id in self.data.setdefault("seen", {}).setdefault(scope, [])

    def mark_seen(self, scope: str, item_id: str, max_items: int = 200) -> None:
        seen = self.data.setdefault("seen", {}).setdefault(scope, [])
        if item_id in seen:
            return
        seen.insert(0, item_id)
        del seen[max_items:]

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")


class ExplorerClient:
    def __init__(self, etherscan_api_key: str) -> None:
        self.etherscan_api_key = etherscan_api_key
        self.client = httpx.Client(
            timeout=20,
            headers={"User-Agent": "multichain-wallet-monitor-bot/1.0"},
        )

    def fetch_evm_native_transfers(self, chain: str, address: str, limit: int) -> list[WalletEvent]:
        if not self._can_query_evm(chain):
            return []
        config = EVM_CHAINS[chain]
        items = self._fetch_evm_account_items(chain, address, "txlist", limit)
        events: list[WalletEvent] = []

        for item in items:
            tx_hash = str(item.get("hash", ""))
            if not tx_hash:
                continue
            value_wei = Decimal(item.get("value", "0"))
            if value_wei <= 0:
                continue
            amount = format_decimal(value_wei / Decimal(10**18))
            direction, counterparty = resolve_direction_and_counterparty(address, item)
            events.append(
                WalletEvent(
                    chain=chain,
                    label="",
                    address=address,
                    event_type="native_transfer",
                    direction=direction,
                    asset_symbol=config["symbol"],
                    amount=amount,
                    counterparty=counterparty,
                    tx_hash=tx_hash,
                    explorer_url="",
                    timestamp=parse_int(item.get("timeStamp")),
                    note="Native transfer",
                )
            )
        return events

    def fetch_evm_token_transfers(self, chain: str, address: str, limit: int) -> list[WalletEvent]:
        if not self._can_query_evm(chain):
            return []
        items = self._fetch_evm_account_items(chain, address, "tokentx", limit)
        events: list[WalletEvent] = []

        for item in items:
            tx_hash = str(item.get("hash", ""))
            if not tx_hash:
                continue
            token_decimal = int(item.get("tokenDecimal", "0") or 0)
            raw_value = Decimal(item.get("value", "0"))
            if raw_value <= 0:
                continue
            divisor = Decimal(10**token_decimal) if token_decimal >= 0 else Decimal(1)
            amount = format_decimal(raw_value / divisor if divisor else raw_value)
            direction, counterparty = resolve_direction_and_counterparty(address, item)
            symbol = str(item.get("tokenSymbol", "TOKEN"))
            token_name = str(item.get("tokenName", symbol))
            events.append(
                WalletEvent(
                    chain=chain,
                    label="",
                    address=address,
                    event_type="token_transfer",
                    direction=direction,
                    asset_symbol=symbol,
                    amount=amount,
                    counterparty=counterparty,
                    tx_hash=tx_hash,
                    explorer_url="",
                    timestamp=parse_int(item.get("timeStamp")),
                    note=f"Token transfer ({token_name})",
                )
            )
        return events

    def _can_query_evm(self, chain: str) -> bool:
        return chain in EVM_CHAINS and bool(self.etherscan_api_key)

    def _fetch_evm_account_items(
        self,
        chain: str,
        address: str,
        action: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        response = self.client.get(
            ETHERSCAN_API,
            params={
                "chainid": EVM_CHAINS[chain]["chainid"],
                "module": "account",
                "action": action,
                "address": address,
                "page": 1,
                "offset": limit,
                "sort": "desc",
                "apikey": self.etherscan_api_key,
            },
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            return []
        result = payload.get("result", [])
        return result if isinstance(result, list) else []

    def fetch_solana_signatures(self, address: str, limit: int) -> list[dict]:
        response = self.client.post(
            SOLANA_RPC,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getSignaturesForAddress",
                "params": [address, {"limit": limit, "commitment": "confirmed"}],
            },
        )
        response.raise_for_status()
        payload = response.json()
        return payload.get("result", []) if isinstance(payload, dict) else []

    def fetch_solana_transaction(self, signature: str) -> dict | None:
        response = self.client.post(
            SOLANA_RPC,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getTransaction",
                "params": [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            },
        )
        response.raise_for_status()
        payload = response.json()
        return payload.get("result") if isinstance(payload, dict) else None

    def close(self) -> None:
        self.client.close()


def parse_watchlist(raw: str) -> list[WalletConfig]:
    wallets: list[WalletConfig] = []
    normalized = raw.replace(";", "\n")
    for line in normalized.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 3:
            continue
        wallets.append(WalletConfig(chain=parts[0].lower(), label=parts[1], address=parts[2]))
    return wallets


def load_watchlist() -> list[WalletConfig]:
    watchlist_file = os.getenv("WATCHED_WALLETS_FILE", DEFAULT_WATCHLIST_FILE).strip()
    if watchlist_file:
        path = Path(watchlist_file)
        if path.exists():
            try:
                return parse_watchlist(path.read_text(encoding="utf-8"))
            except Exception:
                pass

    return parse_watchlist(os.getenv("WATCHED_WALLETS", ""))


def short_address(address: str) -> str:
    if len(address) <= 12:
        return address
    return f"{address[:6]}...{address[-4:]}"


def build_explorer_url(chain: str, tx_hash: str) -> str:
    template = EXPLORER_TX_URLS.get(chain)
    return template.format(tx_hash=tx_hash) if template else ""


def format_decimal(value: Decimal) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def parse_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def resolve_direction_and_counterparty(address: str, item: dict[str, Any]) -> tuple[str, str]:
    watched = address.lower()
    from_addr = str(item.get("from", "")).lower()
    to_addr = str(item.get("to", "")).lower()
    direction = "OUT" if from_addr == watched else "IN"
    counterparty = to_addr if direction == "OUT" else from_addr
    return direction, counterparty or "unknown"


def enrich_evm_events(wallet: WalletConfig, events: list[WalletEvent]) -> list[WalletEvent]:
    for event in events:
        event.label = wallet.label
        event.explorer_url = build_explorer_url(wallet.chain, event.tx_hash)
    return events


def parse_solana_event(wallet: WalletConfig, tx_result: dict, signature_info: dict) -> WalletEvent | None:
    meta = tx_result.get("meta") or {}
    transaction = tx_result.get("transaction") or {}
    message = transaction.get("message") or {}
    account_keys = message.get("accountKeys") or []
    watched = wallet.address

    signer = ""
    for key in account_keys:
        pubkey = key.get("pubkey") if isinstance(key, dict) else key
        if pubkey and pubkey != watched:
            signer = pubkey
            break

    pre_balances = meta.get("preBalances") or []
    post_balances = meta.get("postBalances") or []
    if not pre_balances or not post_balances:
        return None

    watched_index = None
    for idx, key in enumerate(account_keys):
        pubkey = key.get("pubkey") if isinstance(key, dict) else key
        if pubkey == watched:
            watched_index = idx
            break
    if watched_index is None:
        return None

    delta_lamports = (post_balances[watched_index] or 0) - (pre_balances[watched_index] or 0)
    if delta_lamports == 0:
        return None

    direction = "IN" if delta_lamports > 0 else "OUT"
    amount = Decimal(abs(delta_lamports)) / Decimal(1_000_000_000)
    block_time = parse_int(signature_info.get("blockTime"))
    signature = str(signature_info.get("signature", ""))

    return WalletEvent(
        chain="solana",
        label=wallet.label,
        address=wallet.address,
        event_type="native_transfer",
        direction=direction,
        asset_symbol="SOL",
        amount=f"{amount:.6f}".rstrip("0").rstrip("."),
        counterparty=short_address(signer) if signer else "unknown",
        tx_hash=signature,
        explorer_url=build_explorer_url("solana", signature),
        timestamp=block_time,
        note="Native balance change",
    )


def format_timestamp(timestamp: int) -> str:
    if not timestamp:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def build_alert(event: WalletEvent) -> str:
    lines = [
        "<b>Multi-chain Wallet Monitor</b>",
        f"<i>{format_timestamp(event.timestamp)}</i>",
        "",
        f"<b>{event.label}</b> on {event.chain}",
        f"Type: {event.note}",
        f"Direction: {event.direction}",
        f"Asset: {event.amount} {event.asset_symbol}",
        f"Counterparty: {event.counterparty}",
        "",
        event.explorer_url,
    ]
    return "\n".join(lines)


def fetch_wallet_events(
    client: ExplorerClient,
    wallet: WalletConfig,
    per_source_limit: int,
) -> list[WalletEvent]:
    if wallet.chain in EVM_CHAINS:
        native_events = enrich_evm_events(
            wallet,
            client.fetch_evm_native_transfers(wallet.chain, wallet.address, per_source_limit),
        )
        token_events = enrich_evm_events(
            wallet,
            client.fetch_evm_token_transfers(wallet.chain, wallet.address, per_source_limit),
        )
        return native_events + token_events

    if wallet.chain == "solana":
        signatures = client.fetch_solana_signatures(wallet.address, per_source_limit)
        events: list[WalletEvent] = []
        for sig in signatures:
            signature = str(sig.get("signature", ""))
            if not signature:
                continue
            tx = client.fetch_solana_transaction(signature)
            if not tx:
                continue
            event = parse_solana_event(wallet, tx, sig)
            if event:
                events.append(event)
        return events

    return []


def run_once(args: argparse.Namespace, telegram: TelegramSender, store: StateStore) -> int:
    wallets = load_watchlist()
    if not wallets:
        print("[error] No wallets configured. Add wallets to wallets.txt or set WATCHED_WALLETS.")
        return 1

    client = ExplorerClient(os.getenv("ETHERSCAN_API_KEY", ""))
    try:
        all_events: list[WalletEvent] = []
        for wallet in wallets:
            try:
                events = fetch_wallet_events(client, wallet, args.limit)
            except Exception as exc:
                print(f"[warn] Failed to fetch {wallet.label} on {wallet.chain}: {exc}")
                continue
            all_events.extend(events)

        all_events.sort(key=lambda item: item.timestamp, reverse=True)
        fresh_events: list[tuple[str, str, WalletEvent]] = []
        for event in all_events:
            scope = f"{event.chain}:{event.address}"
            item_id = f"{event.event_type}:{event.tx_hash}:{event.direction}:{event.asset_symbol}:{event.amount}"
            if store.has_seen(scope, item_id):
                continue
            fresh_events.append((scope, item_id, event))

        if not fresh_events:
            print("[scan] No new wallet activity.")
            return 0

        for scope, item_id, event in fresh_events[: args.max_alerts]:
            message = build_alert(event)
            plain = message.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", "")
            print("\n" + plain)
            if telegram.enabled:
                if telegram.send(message):
                    print("[telegram] Alert sent")
                else:
                    print("[telegram] Alert failed")
            store.mark_seen(scope, item_id)

        store.save()
        return 0
    finally:
        client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Monitor watched wallets across EVM chains and Solana.")
    parser.add_argument("--limit", type=int, default=5, help="Transactions/signatures to inspect per wallet source.")
    parser.add_argument("--max-alerts", type=int, default=10, help="Maximum alerts to emit per scan.")
    parser.add_argument("--interval-minutes", type=int, default=0, help="Repeat every N minutes. Default 0 runs once.")
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Path to local state file.")
    parser.add_argument("--no-telegram", action="store_true", help="Disable Telegram and print only.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    telegram = TelegramSender(
        token="" if args.no_telegram else os.getenv("TELEGRAM_BOT_TOKEN", ""),
        chat_id="" if args.no_telegram else os.getenv("TELEGRAM_CHAT_ID", ""),
    )
    store = StateStore(Path(args.state_file))

    try:
        if args.interval_minutes <= 0:
            return run_once(args, telegram, store)

        print(f"[loop] Scanning every {args.interval_minutes} minutes...")
        while True:
            exit_code = run_once(args, telegram, store)
            if exit_code != 0:
                return exit_code
            time.sleep(args.interval_minutes * 60)
    except KeyboardInterrupt:
        print("\n[system] Stopped")
        return 0
    finally:
        telegram.close()


if __name__ == "__main__":
    sys.exit(main())
