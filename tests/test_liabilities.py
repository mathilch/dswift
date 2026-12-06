"""Proof of liabilities: honest proofs verify, and each way a bank could cheat is caught."""
from dataclasses import replace

import pytest

from dswift.core import curve, pedersen
from dswift.core.liabilities import (
    Audit,
    ProofError,
    build_audit,
    proof_from_json,
    proof_to_json,
    prove,
    verify,
)

BALANCES = {"BANKB-0001": 250, "BANKB-0002": 700, "BANKB-0003": 50}


@pytest.fixture(scope="module")
def audit() -> Audit:
    return build_audit(BALANCES)  # ~0.4 s: six range proofs


def test_every_account_verifies(audit: Audit) -> None:
    assert audit.root.total == 1000
    for account, balance in BALANCES.items():
        proof = prove(audit, account)
        assert proof.balance == balance
        verify(proof, audit.root)


def test_padded_to_power_of_two(audit: Audit) -> None:
    assert len(audit.levels[0]) == 4
    assert len(audit.levels[-1]) == 1


def test_json_round_trip(audit: Audit) -> None:
    verify(proof_from_json(proof_to_json(prove(audit, "BANKB-0002"))), audit.root)


def test_malformed_json_is_rejected() -> None:
    with pytest.raises(ProofError):
        proof_from_json({"account_id": "BANKB-0001"})


def test_claiming_a_higher_balance_fails(audit: Audit) -> None:
    proof = replace(prove(audit, "BANKB-0001"), balance=251)
    with pytest.raises(ProofError, match="not part of the tree"):
        verify(proof, audit.root)


def test_lowered_total_fails(audit: Audit) -> None:
    with pytest.raises(ProofError, match="doesn't open"):
        verify(prove(audit, "BANKB-0001"), replace(audit.root, total=999))


def test_negative_sibling_fails(audit: Audit) -> None:
    """A bank hiding a negative account would need a range proof for it; borrowing one doesn't work."""
    proof = prove(audit, "BANKB-0001")
    fake = replace(proof.path[0], commitment=pedersen.commit(-500, curve.random_scalar()))
    with pytest.raises(ProofError, match="range proof is invalid"):
        verify(replace(proof, path=(fake, *proof.path[1:])), audit.root)


def test_swapped_sibling_hash_fails(audit: Audit) -> None:
    proof = prove(audit, "BANKB-0001")
    step = replace(proof.path[0], hash=bytes(32))
    with pytest.raises(ProofError, match="not part of the tree"):
        verify(replace(proof, path=(step, *proof.path[1:])), audit.root)


def test_proof_from_another_tree_fails(audit: Audit) -> None:
    """The bank shows this customer a private tree; the root on-chain is a different one."""
    private = build_audit({"BANKB-0001": 250})
    with pytest.raises(ProofError, match="not part of the tree"):
        verify(prove(private, "BANKB-0001"), audit.root)


def test_unknown_account(audit: Audit) -> None:
    with pytest.raises(KeyError):
        prove(audit, "BANKB-9999")


@pytest.mark.parametrize("balances", [{"BANKB-0001": -1}, {"": 10}])
def test_bad_input_is_refused(balances: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        build_audit(balances)
