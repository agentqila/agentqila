#!/bin/sh
# Writes ./secrets/* for docker-compose.prod.yml: random values, mode 600, never overwriting a file that exists (a
# rotated or restored secret is kept). Prints file names, never values. Needs only sh and /dev/urandom.
#
# You supply by hand (the script writes an empty file you must fill, or you place your own before running):
#   secrets/anthropic_api_key, secrets/openai_api_key   provider keys (leave empty for a provider you do not use)
#   secrets/tls/fullchain.pem, secrets/tls/privkey.pem  your certificate and key (see the customer guide, "TLS")
set -eu
umask 077
dir="${1:-secrets}"
mkdir -p "$dir/tls"

rand_hex()   { head -c "$1" /dev/urandom | od -An -vtx1 | tr -d ' \n'; }
rand_pass()  { head -c 48 /dev/urandom | od -An -vtx1 | tr -d ' \n' | head -c "$1"; }
put() {      # put NAME VALUE: only when the file does not exist
    if [ -e "$dir/$1" ]; then echo "kept     $dir/$1"; else printf '%s' "$2" > "$dir/$1"; echo "created  $dir/$1"; fi
}

pg=$(rand_pass 32)
if [ -e "$dir/pg_password" ]; then pg=$(cat "$dir/pg_password"); fi
put pg_password "$pg"
if [ -e "$dir/cc_dsn" ]; then echo "kept     $dir/cc_dsn"; else
    printf 'postgresql://cc:%s@postgres:5432/ccdb' "$pg" > "$dir/cc_dsn"; echo "created  $dir/cc_dsn"; fi
put cc_secret_key        "$(rand_hex 32)"      # 64 hex: signs dashboard sessions and workspace tokens; same on every service
put cc_admin_password    "$(rand_pass 24)"     # the dashboard's first admin password (change it after signing in)
put cc_push_token        "$(rand_hex 24)"      # proxies -> dashboard event push
put cc_encryption_key    "$(rand_hex 32)"      # 64 hex: encrypts vault values at rest
put cc_vault_key         "$(rand_hex 32)"      # 64 hex: PII token derivation, same on every proxy replica
put cc_single_use_key    "$(rand_hex 32)"      # 64 hex: single-use digests, same on every proxy replica
put cc_checkpoint_key    "$(rand_hex 32)"      # 64 hex: compile checkpoint, same on every proxy replica
for f in anthropic_api_key openai_api_key; do
    if [ -e "$dir/$f" ]; then echo "kept     $dir/$f"; else : > "$dir/$f"; echo "empty    $dir/$f   <- fill in, or leave empty"; fi
done
for f in tls/fullchain.pem tls/privkey.pem; do
    [ -e "$dir/$f" ] || echo "MISSING  $dir/$f   <- put your certificate here (docs/deployment/customer-guide.md, TLS)"
done
echo "Back up $dir/ with your secrets manager, not with the database backup: it holds the keys that read it."
