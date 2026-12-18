"""Direct-mode tests for example contracts.

Validates that example contracts deploy and execute correctly without
needing validators or external services.
"""

import json
from pathlib import Path

EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples" / "contracts"
TEST_CONTRACTS_DIR = (
    Path(__file__).resolve().parents[1] / "integration" / "icontracts" / "contracts"
)


def _addr_hex(addr_bytes: bytes) -> str:
    return "0x" + addr_bytes.hex()


class TestStorage:
    def test_deploy_and_read(self, direct_vm, direct_deploy, direct_alice):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(EXAMPLES_DIR / "storage.py"), "hello")
        assert contract.get_storage() == "hello"

    def test_update_storage(self, direct_vm, direct_deploy, direct_alice):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(EXAMPLES_DIR / "storage.py"), "initial")
        contract.update_storage("updated")
        assert contract.get_storage() == "updated"


class TestUserStorage:
    def test_deploy_and_update(self, direct_vm, direct_deploy, direct_alice):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(EXAMPLES_DIR / "user_storage.py"))
        contract.update_storage("my_data")
        result = contract.get_account_storage(_addr_hex(direct_alice))
        assert result == "my_data"


class TestLlmErc20:
    def test_deploy_and_balances(self, direct_vm, direct_deploy, direct_alice):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(EXAMPLES_DIR / "llm_erc20.py"), 1000)
        balances = contract.get_balances()
        alice_hex = _addr_hex(direct_alice)
        # Balance keys use checksummed hex from Address.as_hex
        assert any(k.lower() == alice_hex.lower() for k in balances)

    def test_transfer(self, direct_vm, direct_deploy, direct_alice, direct_bob):
        direct_vm.sender = direct_alice
        alice_hex = _addr_hex(direct_alice)
        bob_hex = _addr_hex(direct_bob)
        contract = direct_deploy(str(EXAMPLES_DIR / "llm_erc20.py"), 1000)

        # Wrap in ```json fences so .replace("```json","").replace("```","")
        # in contract code strips them and json.loads gets a plain string
        mock_json = (
            '{"transaction_success": true, "transaction_error": "", '
            '"updated_balances": {"' + alice_hex + '": 900, "' + bob_hex + '": 100}}'
        )
        direct_vm.mock_llm(r".*", "```json\n" + mock_json + "\n```")

        contract.transfer(100, bob_hex)
        assert contract.get_balance_of(alice_hex) == 900
        assert contract.get_balance_of(bob_hex) == 100

    def test_strict_eq_input_ignores_llm_formatting(
        self, direct_vm, direct_deploy, direct_alice, direct_bob
    ):
        """The value validators compare under strict_eq must not depend on
        whitespace or key order in the LLM answer (DEVOPS-134).

        Direct mode only runs the leader, so the final balances cannot show
        this. Instead capture what the contract hands to strict_eq for two
        semantically identical answers and require the strings to be equal.
        """
        from unittest import mock

        direct_vm.sender = direct_alice
        alice_hex = _addr_hex(direct_alice)
        bob_hex = _addr_hex(direct_bob)

        compact = (
            '{"transaction_success": true, "transaction_error": "", '
            '"updated_balances": {"' + alice_hex + '": 900, "' + bob_hex + '": 100}}'
        )
        reformatted = (
            "```json\n{\n"
            '  "updated_balances": {\n'
            f'    "{bob_hex}": 100,\n'
            f'    "{alice_hex}": 900\n'
            "  },\n"
            '  "transaction_error": "",\n'
            '  "transaction_success": true\n'
            "}\n```"
        )

        compared = []

        def capture_strict_eq(fn):
            value = fn()
            compared.append(value)
            return value

        # direct_deploy loads the GenVM SDK; `genlayer` is importable only after
        # the deploy. Only one contract may be deployed per test, so reuse it:
        # the mocked answers are absolute, so the second transfer needs no reset.
        contract = direct_deploy(str(EXAMPLES_DIR / "llm_erc20.py"), 1000)
        import genlayer as gl

        noisy = (
            '{"transaction_success": true, "transaction_error": "n/a", "note": "ok", '
            '"updated_balances": {"'
            + alice_hex.upper().replace("0X", "0x")
            + '": 900, "'
            + bob_hex.upper().replace("0X", "0x")
            + '": 100}}'
        )

        for answer in (compact, reformatted, noisy):
            with mock.patch.object(
                gl.nondet, "exec_prompt", return_value=answer
            ), mock.patch.object(gl.eq_principle, "strict_eq", capture_strict_eq):
                contract.transfer(100, bob_hex)

        assert len(compared) == 3
        assert compared[0] == compared[1] == compared[2]

    def test_strict_eq_input_rejects_or_distinguishes_bad_results(
        self, direct_vm, direct_deploy, direct_alice, direct_bob
    ):
        """Canonicalisation must not coerce malformed values, and materially
        different valid results must not compare equal (DEVOPS-134)."""
        from unittest import mock

        import pytest

        direct_vm.sender = direct_alice
        alice_hex = _addr_hex(direct_alice)
        bob_hex = _addr_hex(direct_bob)
        contract = direct_deploy(str(EXAMPLES_DIR / "llm_erc20.py"), 1000)
        import genlayer as gl

        def answer(success, alice, bob):
            return json.dumps(
                {
                    "transaction_success": success,
                    "transaction_error": "",
                    "updated_balances": {alice_hex: alice, bob_hex: bob},
                }
            )

        compared = []

        def capture_strict_eq(fn):
            value = fn()
            compared.append(value)
            return value

        def run(text):
            with mock.patch.object(
                gl.nondet, "exec_prompt", return_value=text
            ), mock.patch.object(gl.eq_principle, "strict_eq", capture_strict_eq):
                contract.transfer(100, bob_hex)

        # Malformed or ambiguous values are rejected, not coerced.
        for bad in (
            answer("true", 900, 100),
            answer(1, 900, 100),
            answer(True, 900.0, 100),
            answer(True, "900", 100),
            answer(True, True, 100),
            answer(True, -1, 100),
            answer(True, 900, None),
        ):
            with pytest.raises(Exception):
                run(bad)
        assert compared == []

        # Exact integers survive, including ones a float would round.
        big = 2**60 + 1
        run(answer(True, big, 100))
        balances = {
            k.lower(): v
            for k, v in json.loads(compared[-1])["updated_balances"].items()
        }
        assert balances[alice_hex] == big

        # Materially different valid results never compare equal.
        compared.clear()
        run(answer(True, 900, 100))
        run(answer(True, 901, 99))
        run(answer(False, 900, 100))
        assert len(set(compared)) == 3

    def test_validator_replay_accepts_equivalent_serialisation(
        self, direct_vm, direct_deploy, direct_alice, direct_bob
    ):
        """Run the real strict_eq: the leader's transfer is accepted and a
        validator that sees the same result serialised differently agrees,
        while a materially different result is rejected (DEVOPS-134).

        Direct mode records the leader/validator pair of each
        gl.vm.run_nondet call; run_validator() replays the validator side
        against the current LLM mocks.
        """
        direct_vm.sender = direct_alice
        alice_hex = _addr_hex(direct_alice)
        bob_hex = _addr_hex(direct_bob)
        contract = direct_deploy(str(EXAMPLES_DIR / "llm_erc20.py"), 1000)

        compact = json.dumps(
            {
                "transaction_success": True,
                "transaction_error": "",
                "updated_balances": {alice_hex: 900, bob_hex: 100},
            }
        )
        reformatted = (
            "```json\n"
            + json.dumps(
                {
                    "updated_balances": {bob_hex: 100, alice_hex: 900},
                    "transaction_success": True,
                    "transaction_error": "",
                },
                indent=2,
            )
            + "\n```"
        )
        different = json.dumps(
            {
                "transaction_success": True,
                "transaction_error": "",
                "updated_balances": {alice_hex: 899, bob_hex: 101},
            }
        )

        # fenced: the mock auto-parses bare JSON into a dict
        direct_vm.mock_llm(r".*", "```json\n" + compact + "\n```")
        contract.transfer(100, bob_hex)
        assert contract.get_balance_of(alice_hex) == 900
        assert contract.get_balance_of(bob_hex) == 100

        import genlayer as gl
        from unittest import mock

        def run_in_process(fn):
            # direct mode has no sandbox; run the validator's fn in-process.
            # The strict_eq comparison itself is the SDK's, unmodified.
            return gl.vm.Return(calldata=fn())

        with mock.patch.object(gl.vm, "spawn_sandbox", run_in_process):
            direct_vm.clear_mocks()
            direct_vm.mock_llm(r".*", reformatted)
            assert direct_vm.run_validator() is True

            direct_vm.clear_mocks()
            direct_vm.mock_llm(r".*", "```json\n" + different + "\n```")
            assert direct_vm.run_validator() is False


class TestPayableEscrow:
    def test_deploy(self, direct_vm, direct_deploy, direct_alice):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(TEST_CONTRACTS_DIR / "payable_escrow.py"))
        assert contract.get_deposited() == 0

    def test_deposit_with_value(self, direct_vm, direct_deploy, direct_alice):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(TEST_CONTRACTS_DIR / "payable_escrow.py"))

        direct_vm.value = 500
        contract.deposit()
        direct_vm.value = 0

        assert contract.get_deposited() == 500

    def test_deposit_zero_value_rejected(self, direct_vm, direct_deploy, direct_alice):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(TEST_CONTRACTS_DIR / "payable_escrow.py"))

        direct_vm.value = 0
        with direct_vm.expect_revert("zero value"):
            contract.deposit()

    def test_multiple_deposits_accumulate(self, direct_vm, direct_deploy, direct_alice):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(TEST_CONTRACTS_DIR / "payable_escrow.py"))

        direct_vm.value = 300
        contract.deposit()
        direct_vm.value = 200
        contract.deposit()
        direct_vm.value = 0

        assert contract.get_deposited() == 500

    def test_withdraw_not_depositor(
        self, direct_vm, direct_deploy, direct_alice, direct_bob
    ):
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(TEST_CONTRACTS_DIR / "payable_escrow.py"))

        direct_vm.value = 500
        contract.deposit()
        direct_vm.value = 0

        direct_vm.sender = direct_bob
        with direct_vm.expect_revert("not depositor"):
            contract.withdraw(direct_bob)

    def test_withdraw_nothing_as_depositor(
        self, direct_vm, direct_deploy, direct_alice
    ):
        """Depositor is zero address initially — alice can't withdraw because she's not depositor."""
        direct_vm.sender = direct_alice
        contract = direct_deploy(str(TEST_CONTRACTS_DIR / "payable_escrow.py"))

        with direct_vm.expect_revert("not depositor"):
            contract.withdraw(direct_alice)
