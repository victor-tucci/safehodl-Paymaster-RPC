<!-- PROJECT LOGO -->

<div align="center">
  <h1 align="center">Account Abstraction paymaster- ERC-4337</h1>
</div>
<br/><br/>

# About

SafeHodl Wallet is a smart contract wallet for Ethereum Mainnet and EVM compatible rollups.<br/>
This repo includes the paymaster RPC service.

# Features
- a paymaster RPC that approves and signs operation to allow for gas sponsorship and paying gas with ERC-20 tokens.
- admin control panel to view processed operations

# How to use this repo

### Setup env
```
cd paymaster
mv .env.example .env
cd ../
```

### Generate DJANGO secret key
```
python3 -c 'import random; result = "".join([random.choice("abcdefghijklmnopqrstuvwxyz0123456789!@#$%^&*(-_=+)") for i in range(50)]); print(result)'
```

### Create a virtual environment
```
python3 -m venv .venv
```

### Run virtual environment (linux)
```
source .venv/bin/activate
```

### Install required libs
```
pip install wheel
pip install -r requirements.txt
```

### Setup the database
```
python manage.py makemigrations paymaster
python manage.py migrate
python manage.py loaddata paymaster/tokenSeed.json
```

### Update the database
```
python manage.py flush
python manage.py loaddata paymaster/tokenSeed.json
```

### Change .env variables if needed 
the defaults work with the <a href='https://github.com/victor-tucci/safehodl-contract'>SafeHodlContracts</a> repo for testing

### Create Super user for admin panel
```
python manage.py createsuperuser
```

### Run the server with default os.environ
```
python manage.py runserver
```

### Run the server with a custom os.environ
```
python3 manage.py runserver --port 1337
```

### Access the control panel
```
http://127.0.0.1:8000/admin/
```

## Using Docker:
```
docker compose up -d
```

## Client flow (pm_sponsorUserOperation)

`pm_sponsorUserOperation(userOp, tokenAddress, chainId)` returns the full `paymasterAndData`
(`0x` + paymaster address + token + mode + validUntil + fee + exchangeRate + signature, 176 bytes).
Put it in the UserOp as-is; do not prepend the paymaster address.

1. **First op of a wallet:** `execute(token, 0, approve(paymaster, amount), 0x0, 0x)`. While the
   allowance is below the gas cost, this op is sponsored for free (mode FREE).
2. **Every later op:** gas is paid in the token (mode GAS_ONLY). The paymaster takes the worst-case cost
   during validation and refunds the unused part after execution, so the wallet needs
   `allowance >= cost` and `balance >= cost + any token it transfers in the same op`.
3. The signature covers the gas fields: estimate gas with a first `paymasterAndData`, then call
   `pm_sponsorUserOperation` again with the final gas values, then sign the userOpHash.

Error codes: `2` unsupported chain/token, `3` insufficient token, `4` unsupported callData,
`5` paymaster not approved, `6` paymaster deposit too low, `7` exchange rate unavailable,
`8` free op gas too high, `9` approve amount too small.

Token rates come from CoinGecko (`coingeckoId` in `tokenSeed.json`, priced against the chain's native coin)
or from a fixed `fixedRate` (tokens per 1 native coin) for testnet tokens without a market price.

<!-- LICENSE -->
## License

MIT

<!-- ACKNOWLEDGMENTS -->
## Acknowledgments
* <a href='https://github.com/eth-infinitism/account-abstraction'>eth-infinitism/account-abstraction</a>
* <a href='https://github.com/safe-global/safe-eth-py'>Gnosis-py</a>
* <a href='https://eips.ethereum.org/EIPS/eip-4337'>EIP-4337: Account Abstraction via Entry Point Contract specification </a>
