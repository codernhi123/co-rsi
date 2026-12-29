#!/bin/sh
set -eu
SOURCE_DIR="${CORSI_SOURCE_DIR:-/source}"
STORE_DIR="${CORSI_STORE_DIR:-/store}"
PRODUCT_DIR="${CORSI_PRODUCT_DIR:-/product}"
offline=--offline
if [ "${1:-}" = prepare ]; then
    offline=--prefer-offline
    pnpm install --frozen-lockfile --store-dir "$STORE_DIR"
fi
pnpm run build:artifacts
pnpm --filter dsh-python-runtime-closure deploy "$offline" --prod \
    --store-dir "$STORE_DIR" --config.allow-unused-patches=true \
    --config.node-linker=hoisted --config.pnpmfile="$SOURCE_DIR/scripts/python-runtime-deploy.pnpmfile.mjs" \
    --config.link-workspace-packages=true --config.hoist-workspace-packages=false "$PRODUCT_DIR/closure"
# The Node carrier is used only for source experiments. The public Python SDK
# selects it through the absolute path of this launcher.
NODE_BIN="$(command -v node)"
cp "$NODE_BIN" "$PRODUCT_DIR/node"
if ! "$PRODUCT_DIR/node" --version >/dev/null 2>&1; then
    NODE_ABS="$(cd "$(dirname "$NODE_BIN")" && pwd)/$(basename "$NODE_BIN")"
    rm -f "$PRODUCT_DIR/node"
    printf '#!/bin/sh\nexec "%s" "$@"\n' "$NODE_ABS" > "$PRODUCT_DIR/node"
    chmod 0555 "$PRODUCT_DIR/node"
fi
cat > "$PRODUCT_DIR/dsh" <<'LAUNCHER'
#!/bin/sh
set -eu
root=${0%/*}
exec "$root/node" "$root/closure/node_modules/@deepseek-ai/dsh/lib/bin.js" "$@"
LAUNCHER
chmod 0555 "$PRODUCT_DIR/dsh"
DSH_HOME="${TMPDIR:-/tmp}/dsh-build-version" "$PRODUCT_DIR/dsh" --version
tar -czf "$PRODUCT_DIR/runtime.tar.gz" -C "$PRODUCT_DIR" dsh node closure
