"""Who may ask the broker for what: a reviewed constant. A new consumer is a PR.

Each connection holds one credential, so `read` and `write` return the same token;
the purpose labels the audit row and is where a later narrowing would go.
"""

PROVIDERS = ("github", "linear", "slack", "google")
PURPOSES = ("read", "write")

# (client, provider, purpose) triples that may receive a token from POST /v1/token.
TOKEN = frozenset(
    {("activity", provider, "read") for provider in PROVIDERS}
    | {("agent", "github", purpose) for purpose in PURPOSES}
    | {
        ("mcp-gateway", provider, purpose)
        for provider in PROVIDERS
        for purpose in PURPOSES
    }
)
# Clients that may read webhook secrets (GET /v1/webhook-secrets/{provider}).
WEBHOOK_SECRETS = frozenset({"activity"})
# Clients that may store a secret (POST /v1/import).
IMPORT = frozenset({"accounts-cli"})
# Clients that may ask for a provider-side reconcile (POST /v1/reconcile/{provider}).
RECONCILE = frozenset({"activity"})
# Every client the broker knows; GET /v1/connections (metadata) is open to these.
CLIENTS = frozenset(
    {client for client, _, _ in TOKEN}
    | WEBHOOK_SECRETS
    | IMPORT
    | RECONCILE
    | {"accounts-web"}
)


def may_take_token(client: str, provider: str, purpose: str) -> bool:
    return (client, provider, purpose) in TOKEN
