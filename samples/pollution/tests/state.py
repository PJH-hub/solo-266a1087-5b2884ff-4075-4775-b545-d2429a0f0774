"""Cross-module shared state used to demonstrate test-order pollution.

Real projects usually get this state via environment variables, module-level
caches, leftover files or shared singletons.  Here a plain module global stands
in for any of those mechanisms.
"""

# Whether the "environment" has been initialized by an earlier test.
ENV_INITIALIZED = False

# Whether the account record has been created by an earlier test.
ACCOUNT_CREATED = False


def reset() -> None:
    """Test helper: put the shared state back to a clean slate."""
    global ENV_INITIALIZED, ACCOUNT_CREATED
    ENV_INITIALIZED = False
    ACCOUNT_CREATED = False
