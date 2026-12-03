"""
SafeHodl paymaster JSON-RPC service.

Signs paymasterAndData for SafeHodlPaymaster (EntryPoint v0.6). Layout expected by the contract:
    [0:20]    paymaster address
    [20:40]   token address
    [40:41]   sponsoring mode (0 GAS_AND_FEE, 1 GAS_ONLY, 2 FREE)
    [41:47]   validUntil (uint48)
    [47:79]   fee (uint256)
    [79:111]  exchangeRate (uint256, token units per 1e18 wei of native coin)
    [111:]    signature (65 bytes, eth_sign over getHash(userOp, paymasterData))

The contract pulls the worst-case token cost from the account DURING VALIDATION, so a wallet must
have approved the paymaster in an EARLIER op. A first-time wallet gets that approve op sponsored
for free (mode FREE) when SPONSOR_APPROVE is on.

The signature covers the gas fields, so clients must call pm_sponsorUserOperation again whenever
callGasLimit / verificationGasLimit / preVerificationGas / maxFeePerGas / maxPriorityFeePerGas change.
"""
import json
import logging
import math
import time
from pathlib import Path

import environ
import requests
from django.http import HttpResponse, HttpResponseNotAllowed
from django.views.decorators.csrf import csrf_exempt
from eth_abi import decode
from eth_abi.packed import encode_packed
from eth_account import Account
from eth_account.messages import encode_defunct
from jsonrpcserver import Error, Result, Success, dispatch, method
from web3 import Web3
from web3.middleware import geth_poa_middleware

from .models import ERC20ApprovedToken
from .serializers import OperationSerialzer

logger = logging.getLogger(__name__)
env = environ.Env()

BASE_DIR = Path(__file__).resolve().parent.parent
with open(BASE_DIR / "abi" / "SafeHodlPaymaster.json") as f:
    PAYMASTER_ABI = json.load(f)["abi"]

ERC20_ABI = [
    {"inputs": [{"name": "owner", "type": "address"}], "name": "balanceOf",
     "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}, {"name": "spender", "type": "address"}], "name": "allowance",
     "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "decimals",
     "outputs": [{"name": "", "type": "uint8"}], "stateMutability": "view", "type": "function"},
]
ENTRYPOINT_ABI = [
    {"inputs": [{"name": "account", "type": "address"}], "name": "balanceOf",
     "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
]

MODE_GAS_AND_FEE, MODE_GAS_ONLY, MODE_FREE = 0, 1, 2

# chainId -> (paymaster env var, provider env var, CoinGecko id of the chain's native coin)
CHAIN_CONFIG = {
    "97": ("BSC_TESTNET_PM", "BSC_TESTNET_PROVIDER", "binancecoin"),
    "56": ("BSC_PM", "BSC_PROVIDER", "binancecoin"),
    "11155111": ("SEPOLIA_PM", "SEPOLIA_PROVIDER", "ethereum"),
    "80002": ("AMOY_PM", "AMOY_PROVIDER", "polygon-ecosystem-token"),
}

ENTRYPOINT = env("entryPoint_add", default="0x5FF137D4b0FDCD49DcA30c7CF57E578a026d2789")
SIGNATURE_VALID_SECONDS = env.int("SIGNATURE_VALID_SECONDS", default=180)
RATE_CACHE_SECONDS = env.int("RATE_CACHE_SECONDS", default=60)
RATE_STALE_MAX_SECONDS = env.int("RATE_STALE_MAX_SECONDS", default=600)  # serve a cached rate this long if the price API is down
RATE_MARGIN_BPS = env.int("RATE_MARGIN_BPS", default=200)  # +2% on top of the market rate
SPONSOR_APPROVE = env.bool("SPONSOR_APPROVE", default=True)  # sponsor a wallet's first approve(paymaster) for free
FREE_OP_MAX_GAS = env.int("FREE_OP_MAX_GAS", default=3_000_000)  # cap on cgl + vgl + pvg for FREE ops
COINGECKO_API_KEY = env("COINGECKO_API_KEY", default="")
HTTP_TIMEOUT = 5


def _load_chains():
    chains = {}
    for chain_id, (pm_var, provider_var, native_id) in CHAIN_CONFIG.items():
        pm, provider = env(pm_var, default=""), env(provider_var, default="")
        if pm and provider:
            chains[chain_id] = {"address": Web3.to_checksum_address(pm), "provider": provider, "native": native_id}
    return chains


SUPPORTED_CHAINS = _load_chains()


def _selector(signature):
    return bytes(Web3.keccak(text=signature)[:4])


SEL_EXECUTE = _selector("execute(address,uint256,bytes,address,bytes)")
SEL_EXECUTE_BATCH = _selector("executeBatch(address[],uint256[],bytes[])")
SEL_TRANSFER = _selector("transfer(address,uint256)")
SEL_TRANSFER_FROM = _selector("transferFrom(address,address,uint256)")
SEL_APPROVE = _selector("approve(address,uint256)")

_w3_cache = {}
_rate_cache = {}       # (chainId, token) -> (rate, fetched_at)
_decimals_cache = {}   # (chainId, token) -> decimals
_static_cache = {}     # (chainId, name) -> value  (owner, COST_OF_POST)


class RpcFailure(Exception):
    def __init__(self, code, message, data=""):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------

def _w3(chain_id):
    if chain_id not in _w3_cache:
        w3 = Web3(Web3.HTTPProvider(SUPPORTED_CHAINS[chain_id]["provider"], request_kwargs={"timeout": 10}))
        w3.middleware_onion.inject(geth_poa_middleware, layer=0)  # BSC / Polygon use PoA extraData
        _w3_cache[chain_id] = w3
    return _w3_cache[chain_id]


def _chain(chain_id):
    chain_id = str(chain_id)
    if chain_id not in SUPPORTED_CHAINS:
        raise RpcFailure(2, "Unsupported ChainID", f"Supported chains are: {', '.join(SUPPORTED_CHAINS)}")
    return chain_id


def _find_token(chain_id, token_address):
    """Exact (case-insensitive) match on the token address configured for this chain."""
    wanted = str(token_address).lower()
    for row in ERC20ApprovedToken.objects.filter(chains__has_key=chain_id):
        token = row.chains[chain_id]
        if token.get("address", "").lower() == wanted:
            if not token.get("enabled", False):
                break
            return dict(token, address=Web3.to_checksum_address(token["address"]))
    raise RpcFailure(2, "Unsupported token")


def _token_decimals(chain_id, token):
    key = (chain_id, token["address"])
    if key not in _decimals_cache:
        erc20 = _w3(chain_id).eth.contract(address=token["address"], abi=ERC20_ABI)
        _decimals_cache[key] = erc20.functions.decimals().call()
    return _decimals_cache[key]


def _paymaster_static(chain_id, name):
    key = (chain_id, name)
    if key not in _static_cache:
        pm = _w3(chain_id).eth.contract(address=SUPPORTED_CHAINS[chain_id]["address"], abi=PAYMASTER_ABI)
        _static_cache[key] = getattr(pm.functions, name)().call()
    return _static_cache[key]


def _coingecko_usd(ids):
    headers = {"x-cg-demo-api-key": COINGECKO_API_KEY} if COINGECKO_API_KEY else {}
    resp = requests.get(
        "https://api.coingecko.com/api/v3/simple/price",
        params={"ids": ",".join(ids), "vs_currencies": "usd"}, headers=headers, timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    body = resp.json()
    return [float(body[i]["usd"]) for i in ids]


def _native_per_token_legacy(token):
    """Old seed format: exchangeRateSource returning a price in ETH. Only correct on ETH-native chains."""
    resp = requests.get(token["exchangeRateSource"], timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    entry = next(iter(resp.json().values()))
    return float(entry["eth"])


def _fetch_tokens_per_native(chain_id, token):
    """How many whole tokens one whole native coin buys."""
    if "fixedRate" in token:  # testnet tokens without a market price
        return float(token["fixedRate"])
    if "coingeckoId" in token:
        token_usd, native_usd = _coingecko_usd([token["coingeckoId"], SUPPORTED_CHAINS[chain_id]["native"]])
        return native_usd / token_usd
    return 1 / _native_per_token_legacy(token)


def _get_token_rate(chain_id, token):
    """Token units (with decimals) per 1e18 wei of native coin, plus RATE_MARGIN_BPS. Cached."""
    key = (chain_id, token["address"])
    cached = _rate_cache.get(key)
    now = time.time()
    if cached and now - cached[1] < RATE_CACHE_SECONDS:
        return cached[0]
    try:
        tokens_per_native = _fetch_tokens_per_native(chain_id, token)
        if not tokens_per_native > 0:
            raise ValueError("non-positive rate")
        decimals = _token_decimals(chain_id, token)
        rate = math.ceil(tokens_per_native * (10 ** decimals) * (10_000 + RATE_MARGIN_BPS) / 10_000)
    except Exception as exc:  # price API down / rate-limited / malformed
        logger.warning("rate fetch failed for %s on %s: %s", token["address"], chain_id, exc)
        if cached and now - cached[1] < RATE_STALE_MAX_SECONDS:
            return cached[0]
        raise RpcFailure(7, "Exchange rate unavailable, try again later")
    _rate_cache[key] = (rate, now)
    return rate


def classify_call_data(call_data, gas_token, paymaster, sender):
    """
    Decode SafeHodl AccountFacet execute / executeBatch callData.
    Returns (is_approve_only, approve_amount, token_outflow) where token_outflow is how many gas tokens
    the op itself moves out of the wallet (transfer / transferFrom from the wallet).
    Raises ValueError for callData this service does not understand.
    """
    call_data = bytes(call_data)
    selector, args = call_data[:4], call_data[4:]
    if selector == SEL_EXECUTE:
        dest, value, func, approve_token, approve_func = decode(["address", "uint256", "bytes", "address", "bytes"], args)
        calls = [(dest, value, func)]
        if int(approve_token, 16) != 0:
            calls.append((approve_token, 0, approve_func))
    elif selector == SEL_EXECUTE_BATCH:
        dests, values, funcs = decode(["address[]", "uint256[]", "bytes[]"], args)
        calls = list(zip(dests, values, funcs))
    else:
        raise ValueError("callData is not execute / executeBatch")

    gas_token, paymaster, sender = gas_token.lower(), paymaster.lower(), sender.lower()
    outflow = 0
    for dest, _value, func in calls:
        if dest.lower() != gas_token or len(func) < 4:
            continue
        sel, fargs = bytes(func[:4]), bytes(func[4:])
        if sel == SEL_TRANSFER:
            outflow += decode(["address", "uint256"], fargs)[1]
        elif sel == SEL_TRANSFER_FROM:
            frm, _to, amount = decode(["address", "address", "uint256"], fargs)
            if frm.lower() == sender:
                outflow += amount

    approve_amount = 0
    is_approve_only = False
    if len(calls) == 1:
        dest, value, func = calls[0]
        if dest.lower() == gas_token and value == 0 and bytes(func[:4]) == SEL_APPROVE:
            spender, amount = decode(["address", "uint256"], bytes(func[4:]))
            if spender.lower() == paymaster and amount > 0:
                is_approve_only, approve_amount = True, amount
    return is_approve_only, approve_amount, outflow


def required_gas(op):
    """requiredGas the v0.6 EntryPoint locks when a paymaster is used (verification counts x3)."""
    return op["callGasLimit"] + op["verificationGasLimit"] * 3 + op["preVerificationGas"]


def required_precharge(op, exchange_rate, cost_of_post, fee=0, mode=MODE_GAS_ONLY):
    """Exactly what SafeHodlPaymaster pulls with transferFrom during validation."""
    native = required_gas(op) * op["maxFeePerGas"] + cost_of_post * op["maxFeePerGas"]
    cost = native * exchange_rate // 10 ** 18
    if mode == MODE_GAS_AND_FEE:
        cost += fee
    return cost


def build_paymaster_and_data(paymaster, token, mode, valid_until, fee, exchange_rate, signature):
    packed = encode_packed(
        ["address", "address", "uint8", "uint48", "uint256", "uint256", "bytes"],
        [paymaster, token, mode, valid_until, fee, exchange_rate, bytes(signature)],
    )
    return "0x" + packed.hex()


def _sign(chain_id, op_tuple, token_address, mode, valid_until, fee, exchange_rate):
    signer = Account.from_key(env("paymaster_pk"))
    owner = _paymaster_static(chain_id, "owner")
    if signer.address.lower() != owner.lower():
        logger.error("paymaster_pk (%s) is not the paymaster owner (%s) on chain %s", signer.address, owner, chain_id)
        raise RpcFailure(1, "Paymaster signer misconfigured")
    pm = _w3(chain_id).eth.contract(address=SUPPORTED_CHAINS[chain_id]["address"], abi=PAYMASTER_ABI)
    digest = pm.functions.getHash(op_tuple, [token_address, mode, valid_until, fee, exchange_rate, b""]).call()
    return signer.sign_message(encode_defunct(primitive=bytes(digest))).signature


def _parse_op(request):
    serializer = OperationSerialzer(data=request)
    if not serializer.is_valid():
        raise RpcFailure(400, "BAD REQUEST", serializer.errors)
    d = serializer.validated_data

    def num(field):
        return int.from_bytes(bytes(d[field]), "big")

    return {
        "sender": Web3.to_checksum_address(d["sender"]),
        "nonce": num("nonce"),
        "initCode": bytes(d["initCode"]),
        "callData": bytes(d["callData"]),
        "callGasLimit": num("callGasLimit"),
        "verificationGasLimit": num("verificationGasLimit"),
        "preVerificationGas": num("preVerificationGas"),
        "maxFeePerGas": num("maxFeePerGas"),
        "maxPriorityFeePerGas": num("maxPriorityFeePerGas"),
        "paymasterAndData": bytes(d["paymasterAndData"]),
        "signature": bytes(d["signature"]),
    }


OP_FIELDS = ("sender", "nonce", "initCode", "callData", "callGasLimit", "verificationGasLimit",
             "preVerificationGas", "maxFeePerGas", "maxPriorityFeePerGas", "paymasterAndData", "signature")


# ---------------------------------------------------------------------------------------------
# JSON-RPC methods
# ---------------------------------------------------------------------------------------------

@method
def pm_sponsorUserOperation(request, token_address, chainId) -> Result:
    try:
        return Success(_sponsor(request, token_address, chainId))
    except RpcFailure as f:
        return Error(f.code, f.message, data=f.data)
    except requests.RequestException as exc:
        logger.exception("upstream HTTP error")
        return Error(1, "Upstream request failed", data=str(exc))


def _sponsor(request, token_address, chain_id):
    chain_id = _chain(chain_id)
    token = _find_token(chain_id, token_address)
    w3 = _w3(chain_id)
    paymaster_address = SUPPORTED_CHAINS[chain_id]["address"]

    op = _parse_op(request)
    op_tuple = tuple(op[k] for k in OP_FIELDS)

    try:
        is_approve_only, approve_amount, outflow = classify_call_data(
            op["callData"], token["address"], paymaster_address, op["sender"])
    except Exception:
        raise RpcFailure(4, "Unsupported callData", "Only AccountFacet execute / executeBatch can be sponsored")

    exchange_rate = _get_token_rate(chain_id, token)
    cost_of_post = _paymaster_static(chain_id, "COST_OF_POST")
    precharge = required_precharge(op, exchange_rate, cost_of_post)

    erc20 = w3.eth.contract(address=token["address"], abi=ERC20_ABI)
    balance = erc20.functions.balanceOf(op["sender"]).call()
    allowance = erc20.functions.allowance(op["sender"], paymaster_address).call()

    if is_approve_only and SPONSOR_APPROVE and allowance < precharge:
        # First-time setup: sponsor the approve itself so the wallet can pay in tokens afterwards.
        mode = MODE_FREE
        if op["callGasLimit"] + op["verificationGasLimit"] + op["preVerificationGas"] > FREE_OP_MAX_GAS:
            raise RpcFailure(8, "Gas limits too high for a sponsored approve")
        if approve_amount < precharge:
            raise RpcFailure(9, "Approve amount too small", {"minimum": str(precharge)})
    else:
        mode = MODE_GAS_ONLY
        if balance < precharge + outflow:
            raise RpcFailure(3, "Insufficient token", {
                "required": str(precharge + outflow), "gasCost": str(precharge), "balance": str(balance)})
        if allowance < precharge:
            raise RpcFailure(5, "Paymaster not approved", {
                "required": str(precharge), "allowance": str(allowance),
                "hint": f"Send execute({token['address']}, 0, approve({paymaster_address}, amount), 0x0, 0x) "
                        "first; that op is sponsored for free."})

    prefund = required_gas(op) * op["maxFeePerGas"]
    entrypoint = w3.eth.contract(address=Web3.to_checksum_address(ENTRYPOINT), abi=ENTRYPOINT_ABI)
    if entrypoint.functions.balanceOf(paymaster_address).call() < prefund:
        logger.error("paymaster %s deposit below prefund %s on chain %s", paymaster_address, prefund, chain_id)
        raise RpcFailure(6, "Paymaster temporarily unavailable", "Paymaster deposit too low")

    valid_until = w3.eth.get_block("latest").timestamp + SIGNATURE_VALID_SECONDS
    signed_rate = 0 if mode == MODE_FREE else exchange_rate
    signature = _sign(chain_id, op_tuple, token["address"], mode, valid_until, 0, signed_rate)

    logger.info("sponsored op sender=%s nonce=%s mode=%s chain=%s", op["sender"], op["nonce"], mode, chain_id)
    return build_paymaster_and_data(paymaster_address, token["address"], mode, valid_until, 0, signed_rate, signature)


@method
def pm_getApprovedTokens(chainId) -> Result:
    try:
        chain_id = _chain(chainId)
    except RpcFailure as f:
        return Error(f.code, f.message, data=f.data)
    paymaster_address = SUPPORTED_CHAINS[chain_id]["address"]
    result = []
    for row in ERC20ApprovedToken.objects.filter(chains__has_key=chain_id):
        token = row.chains[chain_id]
        if not token.get("enabled", False):
            continue
        token = dict(token, address=Web3.to_checksum_address(token["address"]))
        try:
            rate = _get_token_rate(chain_id, token)
        except RpcFailure:
            continue  # leave out tokens we cannot price right now
        result.append({
            "name": row.name,
            "address": token["address"],
            "decimals": _token_decimals(chain_id, token),
            "paymaster": paymaster_address,
            "exchangeRate": str(rate),  # string: 18-decimal rates exceed JS Number precision
        })
    return Success(result)


@method
def pm_chainId() -> Result:
    return Success(env("chainId", default=next(iter(SUPPORTED_CHAINS), "")))


@method
def pm_supportedEntryPoints() -> Result:
    return Success([ENTRYPOINT])


@method
def get_supported_tokens() -> Result:
    return Success([{"name": t.name, "chains": t.chains} for t in ERC20ApprovedToken.objects.all()])


@csrf_exempt
def jsonrpc(request):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    return HttpResponse(dispatch(request.body.decode()), content_type="application/json")
