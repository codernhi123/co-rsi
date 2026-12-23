#!/bin/sh
set -eu
offline=--offline
if [ "${1:-}" = prepare ]; then
    offline=--prefer-offline
    pnpm install --frozen-lockfile --store-dir /store
fi
pnpm run build:artifacts
pnpm --filter dsh-python-runtime-closure deploy "$offline" --prod \
    --store-dir /store --config.allow-unused-patches=true \
    --config.node-linker=hoisted --config.pnpmfile=/source/scripts/python-runtime-deploy.pnpmfile.mjs \
    --config.link-workspace-packages=true --config.hoist-workspace-packages=false /product/closure
# The Node carrier is used only for source experiments. The public Python SDK
# selects it through the absolute path of this launcher.
cp /usr/local/bin/node /product/node
cat > /product/dsh <<'LAUNCHER'
#!/bin/sh
set -eu
root=${0%/*}
exec "$root/node" "$root/closure/node_modules/@deepseek-ai/dsh/lib/bin.js" "$@"
LAUNCHER
chmod 0555 /product/dsh
DSH_HOME=/tmp/dsh-build-version /product/dsh --version
tar -czf /product/runtime.tar.gz -C /product dsh node closure
