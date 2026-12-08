#!/usr/bin/env bash
# Regenerate the Python protobuf code from proto/ into src/ (dswiftpb, tendermint, gogoproto, next to
# the dswift package: the generated imports are absolute).
set -euo pipefail
uv run python -m grpc_tools.protoc -I proto \
  --python_out=src --pyi_out=src  \
  $(find proto -name '*.proto')
