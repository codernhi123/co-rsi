#!/bin/sh
set -eu
export npm_config_cache=/store/npm
if [ "${1:-}" = prepare ]; then
    npm ci --ignore-scripts --no-audit --no-fund
    npm run hydrate:model-data
fi
for package in telemetry schema chord tui codemode mcp ai durable env agent coding-agent; do
    (
        cd "packages/$package"
        if [ "$package" = ai ]; then
            ../../node_modules/.bin/tsc -p tsconfig.build.json
            node ../../scripts/package-files.mjs clean dist/providers/data
            node ../../scripts/package-files.mjs copy src/providers/data dist/providers
        else
            npm run build
        fi
    )
done
node packages/coding-agent/dist/bundle/cli.js --version
tar -czf /product/runtime.tar.gz -C packages/coding-agent package.json dist
