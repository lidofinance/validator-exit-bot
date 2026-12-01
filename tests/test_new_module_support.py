"""Tests for new staking module support (ExitPenalties-based, non-NOR)."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from eth_typing import ChecksumAddress, HexStr
from structlog.testing import capture_logs
from web3 import Web3

from src.blockchain.contracts.exit_penalties import ExitPenaltiesContract
from src.blockchain.web3_extentions.lido_contracts import ZERO_ADDRESS, LidoContracts
from src.trigger_exit_bot import TriggerExitBot

PUBKEY = HexStr("0x" + "ab" * 48)
MODULE_ID = 3
NODE_OP_ID = 7
EXIT_PENALTIES_ADDR = Web3.to_checksum_address("0x" + "12" * 20)
MODULE_ADDR = Web3.to_checksum_address("0x" + "aa" * 20)
DATA_KEY = "deadbeef" * 8


def _make_bot(exit_penalties_map=None, nor_map=None) -> Any:
    w3 = Mock()
    w3.lido.exit_penalties_map = exit_penalties_map or {}
    w3.lido.node_operator_registry_map = nor_map or {}
    bot = TriggerExitBot.__new__(TriggerExitBot)
    bot.w3 = w3
    bot.cl_client = Mock()
    bot.validators_map = {}
    bot.data_format_map = {}
    bot.data_bytes_map = {}
    bot.vebo = Mock()
    bot.transaction_utils = Mock()
    bot._trigger_exits_transaction = Mock()
    return bot


def _make_validator(pubkey=PUBKEY, module_id=MODULE_ID, node_op_id=NODE_OP_ID):
    return {
        "pubkey": pubkey,
        "moduleId": module_id,
        "nodeOpId": node_op_id,
        "valIndex": 0,
        "index": 0,
    }


def _assert_report_dropped(bot):
    assert DATA_KEY not in bot.validators_map
    assert DATA_KEY not in bot.data_format_map
    assert DATA_KEY not in bot.data_bytes_map


def _seed_bot_state(bot, validators):
    bot.validators_map[DATA_KEY] = list(validators)
    bot.data_format_map[DATA_KEY] = 1
    bot.data_bytes_map[DATA_KEY] = b"\x00" * 64


class TestExitPenaltiesContractIsApplicable:
    def _mock_contract(self, delay_fee_is_value: bool):
        mock = Mock()
        mock.functions.getExitPenaltyInfo.return_value.call.return_value = (
            (0, delay_fee_is_value),  # delayFee: (value, isValue)
            (0, False),  # strikesPenalty
            (0, False),  # elWithdrawalRequestFee
        )
        return mock

    def test_true_when_delay_fee_is_set(self):
        mock_self = self._mock_contract(True)
        assert (
            ExitPenaltiesContract.is_exit_delay_applicable(
                mock_self, NODE_OP_ID, PUBKEY
            )
            is True
        )

    def test_false_when_delay_fee_not_set(self):
        mock_self = self._mock_contract(False)
        assert (
            ExitPenaltiesContract.is_exit_delay_applicable(
                mock_self, NODE_OP_ID, PUBKEY
            )
            is False
        )

    def test_pubkey_passed_as_bytes_without_0x(self):
        mock_self = self._mock_contract(False)
        ExitPenaltiesContract.is_exit_delay_applicable(
            mock_self, NODE_OP_ID, HexStr("0xabcd")
        )
        called_pubkey = mock_self.functions.getExitPenaltyInfo.call_args[0][1]
        assert isinstance(called_pubkey, bytes)
        assert called_pubkey == bytes.fromhex("abcd")

    def test_pubkey_with_and_without_0x_produce_same_bytes(self):
        mock_self = self._mock_contract(False)
        ExitPenaltiesContract.is_exit_delay_applicable(
            mock_self, NODE_OP_ID, HexStr("0xabcd")
        )
        ExitPenaltiesContract.is_exit_delay_applicable(
            mock_self, NODE_OP_ID, HexStr("abcd")
        )
        calls = mock_self.functions.getExitPenaltyInfo.call_args_list
        assert calls[0][0][1] == calls[1][0][1]


class TestProbeExitPenalties:
    def _make_instance(self) -> Any:
        instance = Mock(spec=LidoContracts)
        instance.w3 = Mock()
        return instance

    def test_returns_address_for_new_style_module(self):
        instance = self._make_instance()
        instance.w3.eth.contract.return_value.exit_penalties.return_value = (
            EXIT_PENALTIES_ADDR
        )

        result = LidoContracts._probe_exit_penalties(instance, MODULE_ADDR)

        assert result == EXIT_PENALTIES_ADDR

    def test_returns_none_when_call_reverts(self):
        from web3.exceptions import ContractLogicError

        instance = self._make_instance()
        instance.w3.eth.contract.return_value.exit_penalties.side_effect = (
            ContractLogicError("execution reverted")
        )

        result = LidoContracts._probe_exit_penalties(instance, MODULE_ADDR)

        assert result is None

    def test_returns_none_for_zero_address(self):
        instance = self._make_instance()
        instance.w3.eth.contract.return_value.exit_penalties.return_value = ZERO_ADDRESS

        result = LidoContracts._probe_exit_penalties(instance, MODULE_ADDR)

        assert result is None


class TestCheckAndTriggerExitsNewModule:
    def test_triggers_exit_when_delay_fee_is_set(self):
        mock_exit_penalties = Mock()
        mock_exit_penalties.is_exit_delay_applicable.return_value = True

        bot = _make_bot(exit_penalties_map={MODULE_ID: mock_exit_penalties})
        bot.cl_client.is_validator_exited.return_value = (False, False)
        _seed_bot_state(bot, [_make_validator()])

        bot._check_and_trigger_exits(DATA_KEY)

        bot._trigger_exits_transaction.assert_called_once()
        _, _, validators_to_trigger = bot._trigger_exits_transaction.call_args[0]
        assert len(validators_to_trigger) == 1

    def test_no_trigger_when_delay_fee_not_set(self):
        mock_exit_penalties = Mock()
        mock_exit_penalties.is_exit_delay_applicable.return_value = False

        bot = _make_bot(exit_penalties_map={MODULE_ID: mock_exit_penalties})
        bot.cl_client.is_validator_exited.return_value = (False, False)
        _seed_bot_state(bot, [_make_validator()])

        bot._check_and_trigger_exits(DATA_KEY)

        bot._trigger_exits_transaction.assert_not_called()
        assert len(bot.validators_map[DATA_KEY]) == 1

    def test_nor_path_not_reached_for_new_module(self):
        mock_exit_penalties = Mock()
        mock_exit_penalties.is_exit_delay_applicable.return_value = False
        mock_nor = Mock()

        bot = _make_bot(
            exit_penalties_map={MODULE_ID: mock_exit_penalties},
            nor_map={MODULE_ID: mock_nor},
        )
        bot.cl_client.is_validator_exited.return_value = (False, False)
        _seed_bot_state(bot, [_make_validator()])

        bot._check_and_trigger_exits(DATA_KEY)

        mock_nor.is_validator_exiting_key_reported.assert_not_called()

    def test_unknown_module_removed_from_state(self):
        # Module registered after bot started — not in either map, remove to avoid state accumulation
        bot = _make_bot()
        bot.cl_client.is_validator_exited.return_value = (False, False)
        _seed_bot_state(bot, [_make_validator()])

        bot._check_and_trigger_exits(DATA_KEY)

        bot._trigger_exits_transaction.assert_not_called()
        _assert_report_dropped(bot)

    def test_exited_validator_removed_from_state(self):
        mock_exit_penalties = Mock()

        bot = _make_bot(exit_penalties_map={MODULE_ID: mock_exit_penalties})
        bot.cl_client.is_validator_exited.return_value = (True, False)
        _seed_bot_state(bot, [_make_validator()])

        bot._check_and_trigger_exits(DATA_KEY)

        bot._trigger_exits_transaction.assert_not_called()
        mock_exit_penalties.is_exit_delay_applicable.assert_not_called()
        _assert_report_dropped(bot)


class TestFullyExitedReportCleanup:
    """A report whose validators are all gone must leave the state, not linger as []."""

    def test_report_kept_while_some_validators_remain(self):
        exited = _make_validator(pubkey=HexStr("0x" + "01" * 48))
        pending = _make_validator(pubkey=HexStr("0x" + "02" * 48))
        mock_exit_penalties = Mock()
        mock_exit_penalties.is_exit_delay_applicable.return_value = False

        bot = _make_bot(exit_penalties_map={MODULE_ID: mock_exit_penalties})
        bot.cl_client.is_validator_exited.side_effect = lambda pubkey: (
            pubkey == exited["pubkey"],
            False,
        )
        _seed_bot_state(bot, [exited, pending])

        bot._check_and_trigger_exits(DATA_KEY)

        assert bot.validators_map[DATA_KEY] == [pending]
        assert DATA_KEY in bot.data_format_map
        assert DATA_KEY in bot.data_bytes_map

    def test_next_cycle_does_not_warn_about_fully_exited_report(self):
        bot = _make_bot()
        bot.cl_client.is_validator_exited.return_value = (True, False)
        _seed_bot_state(bot, [_make_validator()])

        bot._check_and_trigger_exits(DATA_KEY)
        with capture_logs() as logs:
            for data_key in list(bot.validators_map.keys()):
                bot._check_and_trigger_exits(data_key)

        assert [log for log in logs if log["log_level"] == "warning"] == []

    def test_empty_report_dropped_without_warning(self):
        bot = _make_bot()
        _seed_bot_state(bot, [])

        with capture_logs() as logs:
            bot._check_and_trigger_exits(DATA_KEY)

        _assert_report_dropped(bot)
        bot.cl_client.is_validator_exited.assert_not_called()
        assert [log for log in logs if log["log_level"] == "warning"] == []

    def test_missing_report_still_warns(self):
        bot = _make_bot()

        with capture_logs() as logs:
            bot._check_and_trigger_exits(DATA_KEY)

        warnings = [log["event"] for log in logs if log["log_level"] == "warning"]
        assert [w["msg"] for w in warnings] == [
            "No validators or data_format found for data_key"
        ]


class TestRefreshModules:
    """Staking modules are re-read every cycle, not only at startup."""

    NOR_MODULE_ADDR = Web3.to_checksum_address("0x" + "11" * 20)
    CSM_MODULE_ADDR = Web3.to_checksum_address("0x" + "66" * 20)
    CSM_EXIT_PENALTIES_ADDR = Web3.to_checksum_address("0x" + "77" * 20)

    def _make_contracts(self, module_addresses: dict[int, ChecksumAddress]) -> Any:
        contracts = LidoContracts.__new__(LidoContracts)
        contracts.exit_penalties_map = {}
        contracts.node_operator_registry_map = {}
        contracts.staking_router = Mock()
        contracts.staking_router.get_staking_module_ids.side_effect = lambda: list(
            module_addresses
        )
        contracts.staking_router.get_staking_module.side_effect = (
            lambda module_id: module_addresses[module_id]
        )
        contracts.w3 = Mock()
        # Keep the address so _modules_snapshot() can tell contracts apart.
        contracts.w3.eth.contract.side_effect = lambda address, **_: SimpleNamespace(
            address=address
        )
        contracts._probe_exit_penalties = Mock(return_value=None)
        return contracts

    def test_picks_up_module_added_after_startup(self):
        modules = {1: self.NOR_MODULE_ADDR}
        contracts = self._make_contracts(modules)
        contracts.refresh_modules()
        assert sorted(contracts.node_operator_registry_map) == [1]
        assert contracts.exit_penalties_map == {}

        # CSM 0x02 registered in StakingRouter while the bot is running.
        modules[6] = self.CSM_MODULE_ADDR
        contracts._probe_exit_penalties.side_effect = (
            lambda address: self.CSM_EXIT_PENALTIES_ADDR
            if address == self.CSM_MODULE_ADDR
            else None
        )

        contracts.refresh_modules()

        assert sorted(contracts.exit_penalties_map) == [6]
        assert sorted(contracts.node_operator_registry_map) == [1]

    def test_module_switching_to_exit_penalties_leaves_nor_map(self):
        contracts = self._make_contracts({1: self.NOR_MODULE_ADDR})
        contracts.refresh_modules()
        assert sorted(contracts.node_operator_registry_map) == [1]

        contracts._probe_exit_penalties.return_value = self.CSM_EXIT_PENALTIES_ADDR

        contracts.refresh_modules()

        assert sorted(contracts.exit_penalties_map) == [1]
        assert contracts.node_operator_registry_map == {}

    def test_keeps_previous_maps_when_refresh_fails(self):
        modules = {1: self.NOR_MODULE_ADDR, 6: self.CSM_MODULE_ADDR}
        contracts = self._make_contracts(modules)
        contracts.refresh_modules()
        loaded = dict(contracts.node_operator_registry_map)
        assert sorted(loaded) == [1, 6]

        # Fail after the first module resolved, so a map published as it is
        # built would end up holding only module 1.
        def fail_on_second(module_id: int) -> ChecksumAddress:
            if module_id != 1:
                raise ConnectionError("node unreachable")
            return modules[module_id]

        contracts.staking_router.get_staking_module.side_effect = fail_on_second

        with pytest.raises(ConnectionError):
            contracts.refresh_modules()

        # A half-built view would make known modules look unknown and their
        # validators get dropped.
        assert contracts.node_operator_registry_map == loaded
