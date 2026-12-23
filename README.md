# Thirsty-Lang Local Commerce Microservices

Five real loopback services: fixture identity, inventory, payment simulation,
local notification inbox, and checkout. Each request goes through native
Thirsty-Lang 0.9.25 admission. Every component has separate SQLite state.
Order retries reuse the same idempotency key and cannot repeat already
recorded effects.

The payment service records synthetic units only; no card, SMS, email, or
remote checkout is contacted. Local service ports are pinned at startup.
See [service contract](contracts/services.md) and [the end-to-end recipe](tests/verify.py)
for live deployment and rolling restart on loopback. External registry,
orchestrators, and production integrations are tracked separately. MIT.
