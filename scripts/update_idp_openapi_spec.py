#!/usr/bin/env python3
"""
Script to update Authlete IdP OpenAPI spec.

The IdP no longer publishes its own OpenAPI document, so the IdP operations are
extracted from the same OpenAPI spec the Authlete SDKs are generated from
(authlete/openapi spec_next.yaml): every path whose `servers` points to the IdP
server. The result is written to resources/idp-openapi-spec.{json,yaml}.
"""

import asyncio
import copy
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import yaml

# Same source as the Authlete SDKs (.speakeasy/workflow.yaml in authlete-*-sdk)
AUTHLETE_SPEC_URL = "https://raw.githubusercontent.com/authlete/openapi/refs/heads/main/spec_next.yaml"
IDP_SERVER_ID = "idp"
IDP_SERVER_URL = "https://login.authlete.com"
RESOURCES_DIR = Path(__file__).parent.parent / "resources"
IDP_OPENAPI_SPEC_FILE = RESOURCES_DIR / "idp-openapi-spec.yaml"
IDP_OPENAPI_SPEC_JSON_FILE = RESOURCES_DIR / "idp-openapi-spec.json"


def compute_spec_hash(spec_data: dict) -> str:
    """Compute a stable hash of the specification for change detection."""
    normalized = json.dumps(spec_data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


async def download_openapi_spec(max_retries: int = 3, retry_delay: float = 5.0) -> dict:
    """Download the Authlete OpenAPI spec (YAML) the SDKs are generated from."""
    print(f"Downloading OpenAPI spec from {AUTHLETE_SPEC_URL}...")

    last_error: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                response = await client.get(AUTHLETE_SPEC_URL)
                response.raise_for_status()

                print(f"Downloaded {len(response.content)} bytes")

                spec_data = yaml.safe_load(response.text)
                if not isinstance(spec_data, dict):
                    raise ValueError("Downloaded spec is not a mapping")
                return spec_data
        except (httpx.HTTPStatusError, httpx.RequestError, yaml.YAMLError, ValueError) as exc:
            last_error = exc
            print(f"Attempt {attempt}/{max_retries} failed: {type(exc).__name__}: {exc}")
            if attempt < max_retries:
                print(f"Retrying in {retry_delay}s...")
                await asyncio.sleep(retry_delay)

    raise RuntimeError(
        f"Failed to download OpenAPI spec after {max_retries} attempts: {type(last_error).__name__}: {last_error}"
    )


def _is_idp_server(server: Any) -> bool:
    if not isinstance(server, dict):
        return False
    url = str(server.get("url", "")).rstrip("/")
    return server.get("x-speakeasy-server-id") == IDP_SERVER_ID or url == IDP_SERVER_URL


def _is_idp_path(path_item: dict) -> bool:
    """True when the path, or any of its operations, is served by the IdP."""
    servers = list(path_item.get("servers") or [])
    for operation in path_item.values():
        if isinstance(operation, dict):
            servers.extend(operation.get("servers") or [])
    return any(_is_idp_server(server) for server in servers)


def _collect_refs(node: Any, refs: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/"):
            refs.add(ref)
        for value in node.values():
            _collect_refs(value, refs)
    elif isinstance(node, list):
        for value in node:
            _collect_refs(value, refs)


def extract_idp_spec(full_spec: dict) -> dict:
    """Build a standalone OpenAPI document holding only the IdP operations."""
    paths = {
        path: copy.deepcopy(item)
        for path, item in (full_spec.get("paths") or {}).items()
        if isinstance(item, dict) and _is_idp_path(item)
    }
    if not paths:
        raise RuntimeError(f"No IdP paths (servers: {IDP_SERVER_URL}) found in {AUTHLETE_SPEC_URL}")

    # Copy every component the IdP paths reference, transitively.
    components_src = full_spec.get("components") or {}
    components: dict[str, dict] = {}
    pending: set[str] = set()
    _collect_refs(paths, pending)
    seen: set[str] = set()
    while pending:
        ref = pending.pop()
        if ref in seen:
            continue
        seen.add(ref)
        _, _, section, name = ref.split("/", 3)
        target = (components_src.get(section) or {}).get(name)
        if target is None:
            raise RuntimeError(f"Unresolved reference {ref} in IdP paths")
        components.setdefault(section, {})[name] = copy.deepcopy(target)
        _collect_refs(target, pending)

    # Keep the security schemes the document's security requirements use.
    security = copy.deepcopy(full_spec.get("security") or [])
    schemes_src = components_src.get("securitySchemes") or {}
    scheme_names = {name for requirement in security for name in requirement}
    for item in paths.values():
        for operation in item.values():
            if isinstance(operation, dict):
                for requirement in operation.get("security") or []:
                    scheme_names.update(requirement)
    for name in sorted(scheme_names):
        if name in schemes_src:
            components.setdefault("securitySchemes", {})[name] = copy.deepcopy(schemes_src[name])

    info = copy.deepcopy(full_spec.get("info") or {})
    info["title"] = f"{info.get('title', 'Authlete API')} (IdP)"

    idp_spec: dict[str, Any] = {
        "openapi": full_spec.get("openapi", "3.0.3"),
        "info": info,
        "servers": [{"url": IDP_SERVER_URL, "description": "IDP Server"}],
    }
    if security:
        idp_spec["security"] = security
    idp_spec["paths"] = dict(sorted(paths.items()))
    idp_spec["components"] = {section: dict(sorted(items.items())) for section, items in sorted(components.items())}
    return idp_spec


def save_idp_openapi_spec(spec_data: dict) -> None:
    """Save the IdP OpenAPI spec to resources/idp-openapi-spec.{json,yaml}."""
    # Ensure resources directory exists
    RESOURCES_DIR.mkdir(exist_ok=True)

    # Save JSON version
    with open(IDP_OPENAPI_SPEC_JSON_FILE, "w", encoding="utf-8") as f:
        json.dump(spec_data, f, indent=2, ensure_ascii=False)

    # Save YAML for readability/reference
    with open(IDP_OPENAPI_SPEC_FILE, "w", encoding="utf-8") as f:
        yaml.dump(spec_data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

    print(f"IdP OpenAPI spec saved to {IDP_OPENAPI_SPEC_JSON_FILE} and {IDP_OPENAPI_SPEC_FILE}")


def load_existing_spec() -> dict | None:
    """Load the previously stored IdP spec if it exists."""
    if IDP_OPENAPI_SPEC_JSON_FILE.exists():
        loader = json.load
        source = IDP_OPENAPI_SPEC_JSON_FILE
    elif IDP_OPENAPI_SPEC_FILE.exists():
        loader = yaml.safe_load
        source = IDP_OPENAPI_SPEC_FILE
    else:
        return None

    try:
        with open(source, encoding="utf-8") as handle:
            return loader(handle)
    except (json.JSONDecodeError, yaml.YAMLError, OSError):
        return None


def extract_metadata(spec_data: dict | None) -> tuple[str, int]:
    """Return version and path count metadata."""
    if not isinstance(spec_data, dict):
        return ("unknown", 0)

    info = spec_data.get("info") or {}
    version = info.get("version", "unknown")
    paths_count = len(spec_data.get("paths", {}) or {})
    return (version, paths_count)


def emit_github_outputs(outputs: dict[str, Any]) -> None:
    """Emit outputs for GitHub Actions, if available."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return

    with open(output_path, "a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            if value is None:
                continue
            handle.write(f"{key}={value}\n")


async def main():
    """Main function to update the IdP OpenAPI spec."""
    try:
        print("Starting IdP OpenAPI spec update...")

        full_spec = await download_openapi_spec()
        spec_data = extract_idp_spec(full_spec)
        print(f"Extracted {len(spec_data['paths'])} IdP paths: {', '.join(spec_data['paths'])}")

        existing_spec = load_existing_spec()
        new_spec_hash = compute_spec_hash(spec_data)
        existing_spec_hash = compute_spec_hash(existing_spec) if existing_spec else ""
        current_version, current_paths = extract_metadata(existing_spec)
        new_version, new_paths = extract_metadata(spec_data)

        has_changes = new_spec_hash != existing_spec_hash

        if not has_changes:
            print("No changes detected - IdP OpenAPI spec is up to date")
            emit_github_outputs(
                {
                    "has-changes": "false",
                    "current-version": current_version,
                    "current-paths": current_paths,
                    "new-version": new_version,
                    "new-paths": new_paths,
                    "spec-sha256": new_spec_hash,
                }
            )
            return

        # Save the spec
        save_idp_openapi_spec(spec_data)

        # Print some info about the spec
        info = spec_data.get("info", {})

        print("Updated IdP OpenAPI spec:")
        print(f"  Title: {info.get('title', 'Unknown')}")
        print(f"  Version: {new_version}")
        print(f"  Paths: {new_paths}")

        print("IdP OpenAPI spec update completed successfully!")

        emit_github_outputs(
            {
                "has-changes": "true",
                "current-version": current_version,
                "current-paths": current_paths,
                "new-version": new_version,
                "new-paths": new_paths,
                "spec-sha256": new_spec_hash,
            }
        )

    except Exception as e:
        print(f"ERROR: Failed to update IdP OpenAPI spec: {type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
