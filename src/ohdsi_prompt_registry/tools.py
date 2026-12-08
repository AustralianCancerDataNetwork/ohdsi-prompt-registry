"""Thin MCP resource and reach-tool registration."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from mcp.types import CallToolResult, ResourceLink

from ohdsi_prompt_registry.content import get_content
from ohdsi_prompt_registry.elicitation import validate_elicitation_response
from ohdsi_prompt_registry.service import CATALOGUE_URI, PromptRegistryService


def _json(value: object) -> str:
    return json.dumps(value, indent=2)


def register_resources(server: Any, service: PromptRegistryService) -> None:
    """Register the already de-duplicated concrete resource surface."""

    @server.resource(
        CATALOGUE_URI,
        description=(
            "Index of active prompt packs, their applicability tags, declared "
            "content, required tools, and concrete resource URIs."
        ),
    )
    def prompt_registry_catalogue_resource() -> str:
        return _json(service.catalogue())

    for pack in service.packs:
        name = pack.manifest.name
        server.resource(
            f"prompt-registry://{name}/manifest",
            description=pack.manifest.scope_summary,
        )(_manifest_reader(service, name))

        for key, spec in pack.manifest.documents.items():
            server.resource(
                f"prompt-registry://{name}/{key}", description=spec.description
            )(_document_reader(service, name, key))

        for key, spec in pack.manifest.schemas.items():
            server.resource(
                f"prompt-registry://{name}/schema/{key}", description=spec.description
            )(_schema_reader(service, name, key))


def _manifest_reader(service: PromptRegistryService, pack: str) -> Callable[[], str]:
    def read_manifest() -> str:
        return _json(service.manifest(pack))

    return read_manifest


def _document_reader(
    service: PromptRegistryService,
    pack: str,
    key: str,
) -> Callable[[], str]:
    def read_document() -> str:
        value = service.document(pack, key)
        return value if isinstance(value, str) else _json(value)

    return read_document


def _schema_reader(
    service: PromptRegistryService,
    pack: str,
    key: str,
) -> Callable[[], str]:
    def read_schema() -> str:
        return _json(service.schema(pack, key))

    return read_schema


def register_capability_tools(server: Any, service: PromptRegistryService) -> None:
    """Register selected content and paired interaction checks."""

    @server.tool("ohdsi_prompt_registry_get", effect_class="read")
    def ohdsi_prompt_registry_get(
        pack: str,
        key: str = "instructions",
        kind: str = "document",
        arguments: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Read one pack item. Default: core instructions, without reference bodies.

        Choose kind=document, prompt, or schema and its declared key. Prompt
        arguments are string values. Read orientation or topic documents only
        when needed. A complete=false result contains no usable content.
        """
        return get_content(service, pack, key, kind, arguments)

    @server.tool("ohdsi_prompt_registry_validate_elicitation", effect_class="read")
    def ohdsi_prompt_registry_validate_elicitation(
        request: str, result: str
    ) -> dict[str, Any]:
        """Check elicitation request/result schemas, matching IDs/revisions and choices.

        Does not prove human presence, current workflow revision, or domain validity.
        """
        return validate_elicitation_response(service, request, result)


def register_tools(
    server: Any,
    service: PromptRegistryService,
    readiness: Callable[[], dict[str, object]],
) -> None:
    """Register resource-blind discovery/link tools and readiness status."""
    register_capability_tools(server, service)

    @server.tool("ohdsi_prompt_registry_catalogue", effect_class="read")
    def ohdsi_prompt_registry_catalogue(
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Discover active prompt packs, optionally filtered by applicability tags."""

        return service.catalogue(tags)

    @server.tool("ohdsi_prompt_registry_links", effect_class="read")
    def ohdsi_prompt_registry_links(pack: str) -> CallToolResult:
        """Return protocol-native links for every published resource in one pack."""

        plain_links = service.link_payload(pack)
        links = [
            ResourceLink(
                name=link["name"],
                title=link["title"],
                uri=link["uri"],
                description=link["description"],
                mimeType=link["mime_type"],
                type="resource_link",
            )
            for link in plain_links
        ]
        return CallToolResult(
            content=links,
            structuredContent={"links": plain_links},
        )

    @server.tool("ohdsi_prompt_registry_validate", effect_class="read")
    def ohdsi_prompt_registry_validate(
        pack: str,
        schema: str,
        document: str,
    ) -> dict[str, Any]:
        """Validate a JSON document against one schema declared by a prompt pack."""

        return service.validate(pack, schema, document)

    @server.tool("ohdsi_prompt_registry_render", effect_class="read")
    def ohdsi_prompt_registry_render(
        pack: str,
        render: str,
        document: str,
        format: str = "markdown",
    ) -> str | dict[str, Any]:
        """Validate and render a document using one pack's declarative renderer."""

        return service.render(pack, render, document, format)

    @server.tool("ohdsi_prompt_registry_status", effect_class="read")
    def ohdsi_prompt_registry_status() -> dict[str, object]:
        """Return the same read-only readiness report used by the host UI."""

        return readiness()
