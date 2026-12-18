#!/bin/sh
set -eu
mkdir -p logs/verifier
if [ -f answer.txt ] && [ "$(cat answer.txt)" = "hello" ]; then
  printf '1.0\n' > logs/verifier/reward.txt
else
  printf '0.0\n' > logs/verifier/reward.txt
fi
