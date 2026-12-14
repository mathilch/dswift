"""Proof of liabilities: a Merkle sum tree whose sums are hidden in Pedersen commitments.

The bank commits to every customer balance, the tree adds the commitments up to the root, and the
bank opens only the root: its total liabilities (public). Each customer gets an inclusion proof for
their own leaf and checks it without learning anyone else's balance:
  1. their own leaf: commit(balance, blinding) and hash(salt, commitment, account)
  2. each parent: commitment = left + right, hash = H(left hash, left commitment, right hash, right commitment)
  3. the result equals the root posted on-chain, and the posted total opens the root commitment
The hash covers the commitments (the lesson from the plain sum tree), so every customer checks against
the same single tree. Leaves are shuffled and padded with zero-value dummies to a power of two; the tree
size still hints at the number of accounts.

Not covered: a hidden value could be negative. A bank could add a fake account with a negative
balance and so publish a smaller total, and no customer would notice. Range proofs (a proof with
every node that its value is between 0 and 2^64) close that gap; they are future work.
"""
import hashlib
import random
import secrets
from collections.abc import Mapping
from dataclasses import dataclass

from dswift.core import curve, pedersen
from dswift.core.jsonpath import get_bool, get_hex, get_int, get_list, get_str

MIN_LEAVES = 4
_LEAF_TAG = b"dswift/pol/leaf/v1"
_NODE_TAG = b"dswift/pol/node/v1"


class ProofError(Exception):
    """An inclusion proof does not check out. The message says which check failed."""


def leaf_hash(salt: bytes, commitment: bytes, account_id: str) -> bytes:
    """Hash of a leaf. Salt and commitment have fixed lengths, so the account ID can go last."""
    return hashlib.sha256(_LEAF_TAG + salt + commitment + account_id.encode()).digest()


def node_hash(left_hash: bytes, left_commitment: bytes, right_hash: bytes, right_commitment: bytes) -> bytes:
    """Hash of an inner node: covers both children's hashes AND commitments."""
    return hashlib.sha256(_NODE_TAG + left_hash + left_commitment + right_hash + right_commitment).digest()


# ---------- the bank's side ----------

@dataclass(frozen=True)
class Node:
    hash: bytes
    commitment: bytes
    value: int     # known only to the bank
    blinding: int  # known only to the bank


@dataclass(frozen=True)
class PublishedRoot:
    """What goes on-chain (PostAuditRoot) and what customers check against."""
    root_hash: bytes
    commitment: bytes
    total: int     # the bank's total liabilities, public
    blinding: int  # opens the root commitment to `total`


@dataclass(frozen=True)
class PathStep:
    sibling_on_left: bool
    hash: bytes
    commitment: bytes


@dataclass(frozen=True)
class InclusionProof:
    """What one customer gets: their own leaf's secrets, plus the siblings along the path."""
    account_id: str
    balance: int
    blinding: int
    salt: bytes
    path: tuple[PathStep, ...]  # from the leaf's sibling up to the root's children


@dataclass(frozen=True)
class Audit:
    levels: tuple[tuple[Node, ...], ...]  # levels[0] = leaves, levels[-1] = (root,)
    salts: tuple[bytes, ...]              # one per leaf
    leaf_of: Mapping[str, int]            # account ID -> leaf index

    @property
    def root(self) -> PublishedRoot:
        r = self.levels[-1][0]
        return PublishedRoot(r.hash, r.commitment, r.value, r.blinding)


def build_audit(balances: Mapping[str, int]) -> Audit:
    """Build the tree over all accounts. Raises ValueError for a negative balance or an empty
    account ID."""
    entries = [(account, value) for account, value in balances.items()]
    for account, value in entries:
        if not account:
            raise ValueError("account IDs must be non-empty (empty marks a dummy leaf)")
        if value < 0:
            raise ValueError(f"negative balance for {account}")
    size = MIN_LEAVES
    while size < len(entries):
        size *= 2
    entries += [("", 0)] * (size - len(entries))  # zero-value dummies
    random.SystemRandom().shuffle(entries)         # positions reveal nothing about accounts

    salts = tuple(secrets.token_bytes(16) for _ in entries)
    leaves: list[Node] = []
    for (account, value), salt in zip(entries, salts, strict=True):
        blinding = curve.random_scalar()
        commitment = pedersen.commit(value, blinding)
        leaves.append(Node(leaf_hash(salt, commitment, account), commitment, value, blinding))

    levels: list[tuple[Node, ...]] = [tuple(leaves)]
    while len(levels[-1]) > 1:
        below = levels[-1]
        level: list[Node] = []
        for left, right in zip(below[0::2], below[1::2], strict=True):
            value = left.value + right.value
            blinding = (left.blinding + right.blinding) % curve.L
            level.append(Node(
                hash=node_hash(left.hash, left.commitment, right.hash, right.commitment),
                commitment=curve.add(left.commitment, right.commitment),  # = commit(value, blinding)
                value=value, blinding=blinding))
        levels.append(tuple(level))
    leaf_of = {account: i for i, (account, _) in enumerate(entries) if account}
    return Audit(tuple(levels), salts, leaf_of)


def prove(audit: Audit, account_id: str) -> InclusionProof:
    """The inclusion proof for one account. KeyError if the account isn't in this audit."""
    index = audit.leaf_of[account_id]
    leaf = audit.levels[0][index]
    path: list[PathStep] = []
    for level in audit.levels[:-1]:
        sibling = level[index ^ 1]
        path.append(PathStep(sibling_on_left=index % 2 == 1, hash=sibling.hash, commitment=sibling.commitment))
        index //= 2
    return InclusionProof(account_id, leaf.value, leaf.blinding, audit.salts[audit.leaf_of[account_id]], tuple(path))


# ---------- the customer's side ----------

def verify(proof: InclusionProof, root: PublishedRoot) -> None:
    """Check an inclusion proof against the root read from the chain. Raises ProofError naming the
    failed check; returns None if the customer's balance is counted in the bank's posted total."""
    if not 0 <= proof.balance < pedersen.VALUE_LIMIT:
        raise ProofError("balance out of range")
    commitment = pedersen.commit(proof.balance, proof.blinding)
    node = leaf_hash(proof.salt, commitment, proof.account_id)
    for level, step in enumerate(proof.path):
        try:
            sibling = curve.point(step.commitment)
        except curve.InvalidPoint as e:
            raise ProofError(f"level {level}: malformed sibling ({e})") from e
        if step.sibling_on_left:
            node = node_hash(step.hash, sibling, node, commitment)
        else:
            node = node_hash(node, commitment, step.hash, sibling)
        commitment = curve.add(commitment, sibling)
    if node != root.root_hash:
        raise ProofError("this leaf is not part of the tree posted on-chain")
    if commitment != root.commitment:
        raise ProofError("commitments don't add up to the posted root")
    if pedersen.commit(root.total, root.blinding) != root.commitment:
        raise ProofError("the posted total doesn't open the root commitment")


# ---------- JSON transport (bank -> customer) ----------

def proof_to_json(proof: InclusionProof) -> dict[str, object]:
    """Hashes, points and scalars as hex."""
    return {
        "account_id": proof.account_id, "balance": proof.balance,
        "blinding": curve.scalar_bytes(proof.blinding).hex(), "salt": proof.salt.hex(),
        "path": [{"sibling_on_left": s.sibling_on_left, "hash": s.hash.hex(), "commitment": s.commitment.hex()}
                 for s in proof.path],
    }


def proof_from_json(data: object) -> InclusionProof:
    """Parse and type-check a proof received as JSON. Raises ProofError if malformed."""
    try:
        steps = tuple(PathStep(get_bool(s, "sibling_on_left"), get_hex(s, "hash"), get_hex(s, "commitment"))
                      for s in get_list(data, "path"))
        return InclusionProof(get_str(data, "account_id"), get_int(data, "balance"),
                              curve.scalar_from_bytes(get_hex(data, "blinding")), get_hex(data, "salt"), steps)
    except ValueError as e:  # JsonError, or a non-canonical scalar
        raise ProofError(f"malformed proof: {e}") from e
