#!/bin/sh
# Docker secrets and env files without a secret in the compose file: for each name below, when NAME_FILE is set (a
# path such as /run/secrets/cc_secret_key) and NAME is not, NAME is read from the file (trailing newline removed).
# Then the real command runs. A named file that cannot be read stops the container with a clear message instead of
# starting with the secret missing. The value is never printed.
set -eu

for name in CC_SECRET_KEY CC_ADMIN_PASSWORD CC_DASHBOARD_PUSH_TOKEN CC_METRICS_DSN CC_PROXY_DSN CC_VAULT_KEY \
            CC_SINGLE_USE_KEY CC_ENCRYPTION_KEY CC_RUNTIME_SIGNING_KEY CC_A2A_SIGNING_KEY CC_A2A_PAIRWISE_KEY \
            ANTHROPIC_API_KEY OPENAI_API_KEY; do
    eval "file=\${${name}_FILE:-}"
    eval "cur=\${${name}:-}"
    if [ -n "$file" ] && [ -z "$cur" ]; then
        if [ ! -r "$file" ]; then
            echo "entrypoint: ${name}_FILE is set but $file cannot be read" >&2
            exit 78
        fi
        value=$(cat "$file")
        export "$name=$value"
    fi
done
# CC_CHECKPOINT_KEY already has its own CC_CHECKPOINT_KEY_FILE in the proxy: it is not handled here.

exec "$@"
