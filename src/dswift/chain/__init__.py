"""The ABCI application every validator runs. It must be deterministic: the same blocks in give the
same state out on every node, so no clock, no randomness, no network. abci.py talks to CometBFT,
rules.py decides what each tx does, state.py holds the replicated state."""
