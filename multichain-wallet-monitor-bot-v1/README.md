# Multi-chain Wallet Monitor Bot - 95TRADING

A small Python bot that watches selected wallets across EVM chains and Solana, then sends Telegram alerts for new wallet activity.

## What it does

- monitors specific wallets on Ethereum, Base, Arbitrum, Optimism, Polygon, BSC, and Solana
- fetches recent native transfers and token transfers on EVM chains
- fetches recent SOL balance-changing transactions on Solana
- prints alerts to the terminal or sends them to Telegram
- stores local state to avoid repeating the same alerts

## Why this is a strong sample project

This is a practical web3 utility that is easy to explain, useful for treasury monitoring or wallet watchlists, and still simple enough to clone and customize.

## Data sources

- Etherscan V2 API for EVM chains
- Solana RPC for Solana wallets

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

Fill in `.env`:

```env
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_CHAT_ID=your_chat_id
ETHERSCAN_API_KEY=your_etherscan_v2_key
SOLANA_RPC_URL=https://api.mainnet-beta.solana.com
WATCHED_WALLETS_FILE=wallets.txt
```

Add wallets to `wallets.txt`, one per line:

```text
ethereum|Vitalik|0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045
base|Treasury|0x1234...
solana|Ops Wallet|YourSolanaAddress
```

You can still use `WATCHED_WALLETS` in `.env` if you prefer, but the file-based format is easier to manage.

## Usage

Run one scan in the terminal:

```bash
python wallet_monitor_bot.py --no-telegram
```

Run every 10 minutes:

```bash
python wallet_monitor_bot.py --interval-minutes 10
```

## Notes

- Etherscan V2 uses one API key across many supported EVM chains.
- Solana RPC works well for light monitoring. Higher-volume production systems usually need stronger indexing infrastructure.
- This repo does not include any production secrets.
