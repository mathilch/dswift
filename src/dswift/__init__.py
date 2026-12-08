"""dswift: a permissioned blockchain for private interbank payments ("decentralized SWIFT").

Packages:
  core   shared by everyone: transaction types, keys, payload crypto, pacs.008, proof of liabilities
  chain  the ABCI app every validator runs: deterministic rules, no clock, no network
  bank   a bank's service: customer accounts, HTTP API, chain watcher, private payment flows
  tools  command line tools: the local network, the dswift CLI, fault scenarios, load generator

How a private payment flows (Alice at BANKA pays Bob at BANKB):
  1. BANKA debits Alice and stores the payment             (bank.payments.PaymentEngine.send)
  2. BANKA puts a PaymentCommit on-chain: the payment ID plus a salted hash of the pacs.008 payload
  3. BANKA sends the encrypted payload directly to BANKB   (outbox, retried until delivered)
  4. BANKB decrypts it and checks it against the on-chain hash   (PaymentEngine.receive)
  5. BANKB answers on-chain with a PaymentAck (accept, or reject, e.g. for an unknown account)
  6. both watchers see the ack in a block: BANKB credits Bob, BANKA marks it accepted
     (a rejection or an expiry refunds Alice instead)       (PaymentEngine.handle_block)
  7. later, the two banks settle all accepted payments as one net transfer (co-signed Settle)

Every validator runs chain.rules on every tx, so all agree on payment states and balances, but
none of them sees the amount, the names or the remittance text.
"""
