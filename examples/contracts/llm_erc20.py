# v0.4.0
# { "Depends": "py-genlayer:kzybg95x1gn21dw72m7hyg0maaap04n4nx55j9yt6fkdqxtz6bz0" }

import json

import genlayer as gl
from genlayer.types import *


class LlmErc20(gl.contract.Contract):
    balances: gl.storage.TreeMap[Address, u256]

    def __init__(self, total_supply: int) -> None:
        self.balances[gl.message.sender_address] = total_supply

    @gl.public.write
    def transfer(self, amount: int, to_address: str) -> None:
        # Precompute input string deterministically before non-det block
        current_balances = json.dumps(self.get_balances())
        sender_hex = gl.message.sender_address.as_hex
        recipient_hex = Address(to_address).as_hex

        prompt_input = f"""
You keep track of transactions between users and their balance in coins.
The current balance for all users in JSON format is:
{current_balances}
The transaction to compute is: {{
sender: "{sender_hex}",
recipient: "{recipient_hex}",
amount: {amount},
}}

"""
        task = """For every transaction, validate that the user sending the Coins has
enough balance. If any transaction is invalid, it shouldn't be processed.
Update the balances based on the valid transactions only.
Given the current balance in JSON format and the transaction provided,
please provide the result of your calculation with the following format:
{
"transaction_success": bool,          // Whether the transaction was successful
"transaction_error": str,             // Empty if transaction is successful
"updated_balances": object<str, int>  // Updated balances after the transaction
}

It is mandatory that you respond only using the JSON format above,
nothing else. Don't include any other words or characters,
your output must be only JSON without any formatting prefix or suffix.
This result should be perfectly parsable by a JSON parser without errors.
"""

        criteria = """
The balance of the sender should have decreased by the amount sent.
The balance of the receiver should have increased by the amount sent.
The total sum of all balances should remain the same before and after the transaction"""

        def get_transfer_result() -> str:
            raw = (
                gl.nondet.exec_prompt(prompt_input + task)
                .replace("```json", "")
                .replace("```", "")
            )
            # strict_eq compares bytes: keep only the fields the contract uses,
            # in a canonical form, and reject anything that is not exactly typed
            parsed = json.loads(raw)
            success = parsed["transaction_success"]
            balances = parsed["updated_balances"]
            if not isinstance(success, bool) or not isinstance(balances, dict):
                raise ValueError("malformed transfer result")
            canonical = {}
            for k, v in balances.items():
                if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                    raise ValueError("balance must be a non-negative integer")
                canonical[Address(k).as_hex] = v
            return json.dumps(
                {"transaction_success": success, "updated_balances": canonical},
                sort_keys=True,
            )

        final_result = gl.eq_principle.strict_eq(get_transfer_result)

        print("final_result: ", final_result)
        result_json = json.loads(final_result)
        for k, v in result_json["updated_balances"].items():
            self.balances[Address(k)] = v

    @gl.public.view
    def get_balances(self) -> dict[str, int]:
        return {k.as_hex: v for k, v in self.balances.items()}

    @gl.public.view
    def get_balance_of(self, address: str) -> int:
        return self.balances.get(Address(address), 0)
