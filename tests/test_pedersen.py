"""Pedersen commitments: the hiding and adding properties the audit tree relies on."""
from dswift.core import curve, pedersen


def test_commitments_add_up() -> None:
    r1, r2 = curve.random_scalar(), curve.random_scalar()
    total = curve.add(pedersen.commit(300, r1), pedersen.commit(700, r2))
    assert total == pedersen.commit(1000, (r1 + r2) % curve.L)


def test_commitment_hides_value() -> None:
    assert pedersen.commit(500, curve.random_scalar()) != pedersen.commit(500, curve.random_scalar())


def test_negative_value_wraps_around() -> None:
    """Why range proofs matter (future work): a negative value is just a huge number mod L, and it
    adds like any other, so a hidden -40 lowers a sum by 40."""
    r1, r2 = curve.random_scalar(), curve.random_scalar()
    assert pedersen.commit(-40, r1) == pedersen.commit(curve.L - 40, r1)
    total = curve.add(pedersen.commit(100, r1), pedersen.commit(-40, r2))
    assert total == pedersen.commit(60, (r1 + r2) % curve.L)
