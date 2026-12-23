# Local commerce service contract

Run each executable role with its own SQLite file and a short-lived
`TL_COMMERCE_FIXTURE_KEY` (24–128 ASCII letters, digits, underscore or hyphen).
Do not reuse production credentials. The example tests generate a random key
in memory, start all five actual subprocesses, and tear them down. All
components bind only to 127.0.0.1. The checkout server receives each upstream
port as an explicit startup option. No dynamic remote discovery is present.

POST /checkout expects exactly order, customer, sku and integer quantity.
IDs are short safe tokens. The fixture customer is fixture-reader, and
the stocked SKU is notebook. The native policy requires authority and
limits checkout/fulfillment to 1–5 items per request. An order ID can be
retried only with exactly the same order data. A retry can complete after a
transient dependency outage without repeating any already recorded
component effect. Payment emits dummy credits only, notices are persisted
locally, and the synthetic initial stock is 100. There is no compensation
protocol for a permanently stuck partial order; do not model this as
production-grade settlement.

GET /health verifies each local process is ready. POST replies use a bounded
JSON body and echo an opaque validated trace ID. The forwarded ID is a
correlation fixture, not a formal distributed tracing implementation.
Duplicate and denial tests inspect actual SQLite effect rows. Rolling
restart in the suite stops a separate local process then restarts it against
the same storage and endpoint; no container or remote deployment is claimed.
