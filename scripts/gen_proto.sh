#!/usr/bin/env bash
# Regenerate Python protobuf/gRPC code from proto/ into the project root.
# Output lands in ./tendermint and ./gogoproto, because the generated imports are absolute.
set -euo pipefail
uv run python -m grpc_tools.protoc -I proto \
  --python_out=src --pyi_out=src  \
  $(find proto -name '*.proto')
