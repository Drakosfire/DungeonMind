#!/usr/bin/env python3
"""Generate/check the deterministic DungeonMind vNext contract bundle.

Contract identity =
  structural JSON Schema
  + canonical semantic-invariant manifest
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from dungeonmind.contracts import vnext
from dungeonmind.contracts.vnext.common import canonical_json, sha256
from dungeonmind.contracts.vnext.invariants import (
    assert_runtime_matches_manifest,
    semantic_invariant_manifest,
)


def public_contract_models(revision: str) -> tuple[type, ...]:
    models = {
        "v1": vnext.PUBLIC_CONTRACT_MODELS,
        "v2": (
            vnext.AssertionV2,
            vnext.GovernedNativeSourcePublicationV2,
            vnext.IdentityAliasV2,
            vnext.KnowledgeContributionV2,
            vnext.ProspectiveAliasContributionV2,
            vnext.ProspectiveKnowledgeContributionV2,
            vnext.ProjectionRequestV2,
            vnext.ProjectionSnapshotV2,
        ),
    }[revision]
    exported = set(vnext.__all__)
    missing = [model.__name__ for model in models if model.__name__ not in exported]
    if missing:
        raise RuntimeError(f"PUBLIC_CONTRACT_MODELS not covered by vnext.__all__: {missing}")
    return models


def make_bundle(
    *,
    revision: str = "v1",
    invariants: tuple[dict[str, Any], ...] | None = None,
    verify_runtime: bool = True,
) -> dict[str, Any]:
    if verify_runtime and revision == "v1":
        assert_runtime_matches_manifest(invariants=invariants)
    contracts = []
    for model in sorted(public_contract_models(revision), key=lambda item: item.__name__):
        schema = model.model_json_schema(by_alias=True, ref_template="#/$defs/{model}")
        schema_bytes = canonical_json(schema)
        contracts.append(
            {
                "public_name": model.__name__,
                "schema_version": schema.get("properties", {})
                .get("schema_version", {})
                .get("const"),
                "canonical_json_schema": schema,
                "schema_sha256": sha256(schema_bytes),
            }
        )
    bundle = {
        "bundle_schema": (
            "dm_vnext_contract_bundle_v1"
            if revision == "v1"
            else "dm_vnext_structural_schema_catalog_v1"
        ),
        "contract_family": "dungeonmind-vnext",
        "contract_revision": revision,
        "contracts": contracts,
    }
    if revision == "v1":
        bundle["semantic_invariants"] = semantic_invariant_manifest(invariants=invariants)
    else:
        bundle["validation_scope"] = "structural_only"
    bundle["aggregate_sha256"] = sha256(canonical_json(bundle))
    return bundle


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--revision", choices=("v1", "v2"), default="v1")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--check",
        type=Path,
        nargs="?",
        const=True,
    )
    args = parser.parse_args()
    if bool(args.output) == bool(args.check):
        parser.error("provide exactly one of --output or --check")
    check_path = (
        Path(f"Docs/Contracts/vnext/dm_vnext_contract_{args.revision}.json")
        if args.check is True
        else args.check
    )
    payload = canonical_json(make_bundle(revision=args.revision)) + b"\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(payload)
        return 0
    if not check_path.exists() or check_path.read_bytes() != payload:
        print(f"schema bundle is stale: {check_path}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
