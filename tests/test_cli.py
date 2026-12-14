"""The customer's check behind `dswift verify`: an honest proof passes, a doctored one doesn't."""
import pytest

from dswift.chain.state import AuditRoot
from dswift.core import curve
from dswift.core.liabilities import ProofError, build_audit, proof_to_json, prove
from dswift.tools.cli import check_proof

AUDIT = build_audit({"BANKB-0001": 25_000, "BANKB-0002": 30_000, "BANKB-0003": 20_000})
ROOT = AUDIT.root
ON_CHAIN = AuditRoot("BANKB", 7, ROOT.root_hash, ROOT.commitment, ROOT.total, curve.scalar_bytes(ROOT.blinding))


def saved_proof(account_id: str) -> dict[str, object]:
    return proof_to_json(prove(AUDIT, account_id))


def test_honest_proof_passes() -> None:
    assert check_proof(saved_proof("BANKB-0001"), "BANKB-0001", ON_CHAIN).balance == 25_000


def test_doctored_balance_fails() -> None:
    doctored = saved_proof("BANKB-0001") | {"balance": 99_999}
    with pytest.raises(ProofError, match="not part of the tree"):
        check_proof(doctored, "BANKB-0001", ON_CHAIN)


def test_someone_elses_proof_fails() -> None:
    with pytest.raises(ProofError, match="BANKB-0002"):
        check_proof(saved_proof("BANKB-0002"), "BANKB-0001", ON_CHAIN)


def test_garbage_fails() -> None:
    with pytest.raises(ProofError):
        check_proof({"balance": "lots"}, "BANKB-0001", ON_CHAIN)
