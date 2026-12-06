"""Pedersen commitments and range proofs: the hiding/adding properties the audit tree relies on,
and that a negative value has no proof."""
import pytest

from dswift.core import curve, pedersen
from dswift.core.pedersen import RangeProof, RangeProofError


def test_commitments_add_up() -> None:
    r1, r2 = curve.random_scalar(), curve.random_scalar()
    total = curve.add(pedersen.commit(300, r1), pedersen.commit(700, r2))
    assert total == pedersen.commit(1000, (r1 + r2) % curve.L)


def test_commitment_hides_value() -> None:
    assert pedersen.commit(500, curve.random_scalar()) != pedersen.commit(500, curve.random_scalar())


@pytest.mark.parametrize("value", [0, 1, 12345, 2**64 - 1])
def test_range_proof_verifies(value: int) -> None:
    r = curve.random_scalar()
    proof = pedersen.prove_range(value, r)
    data = proof.to_bytes()
    assert len(data) == pedersen.BITS * pedersen.BIT_PROOF_LEN
    assert pedersen.verify_range(pedersen.commit(value, r), RangeProof.from_bytes(data))


@pytest.mark.parametrize("value", [-1, 2**64])
def test_out_of_range_value_has_no_proof(value: int) -> None:
    with pytest.raises(ValueError):
        pedersen.prove_range(value, curve.random_scalar())


def test_proof_is_bound_to_its_commitment() -> None:
    r = curve.random_scalar()
    proof = pedersen.prove_range(5, r)
    assert not pedersen.verify_range(pedersen.commit(6, r), proof)
    assert not pedersen.verify_range(pedersen.commit(5, curve.random_scalar()), proof)


def test_proof_cannot_be_borrowed_for_a_negative_value() -> None:
    r = curve.random_scalar()
    proof = pedersen.prove_range(5, r)
    assert not pedersen.verify_range(pedersen.commit(-5, r), proof)


def test_tampered_proof_is_rejected() -> None:
    r = curve.random_scalar()
    data = bytearray(pedersen.prove_range(42, r).to_bytes())
    data[200] ^= 1  # inside bit 1's e0
    try:
        proof = RangeProof.from_bytes(bytes(data))
    except RangeProofError:
        return  # also fine: no longer a canonical scalar
    assert not pedersen.verify_range(pedersen.commit(42, r), proof)


def test_wrong_length_is_a_parse_error() -> None:
    with pytest.raises(RangeProofError):
        RangeProof.from_bytes(bytes(100))
