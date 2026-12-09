"""Shared typed input materialization and parameters for native and external tools."""
from __future__ import annotations

import base64
import json
import pathlib
import re
from typing import Any, Dict
from urllib.parse import urlparse

import httpx


class WorkflowInputResolver:
    """The runtime supplies immutable input bytes; both hosts resolve them identically."""

    def __init__(self, runtime):
        self.runtime = runtime

    @staticmethod
    def _input_resource_binding(value: Any) -> bool:
        if isinstance(value, dict):
            return value.get('source_type') == 'input_resource'
        if isinstance(value, list) and value:
            return all(
                isinstance(item, dict) and item.get('source_type') == 'input_resource'
                for item in value
            )
        return False

    @staticmethod
    def _artifact_binding(value: Any) -> bool:
        if isinstance(value, dict):
            return value.get('source_type') == 'artifact'
        if isinstance(value, list) and value:
            return all(
                isinstance(item, dict) and item.get('source_type') == 'artifact'
                for item in value
            )
        return False

    @classmethod
    def _infer_artifact_input_type(cls, binding: Any, items: list[Dict[str, Any]]) -> str:
        """Recover typed artifact envelopes from older Core context responses."""
        if not cls._artifact_binding(binding) or not items:
            return ''
        values = []
        for item in items:
            if str(item.get('mime_type') or '').lower() != 'application/json':
                return ''
            try:
                value = json.loads(base64.b64decode(str(item.get('content_base64') or '')))
            except (ValueError, TypeError, json.JSONDecodeError):
                return ''
            if not isinstance(value, dict):
                return ''
            values.append(value)
        if all(isinstance(value.get('text'), str) for value in values):
            return 'text'
        if all('data' in value for value in values):
            return 'json'
        image_suffixes = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tif', '.tiff'}
        paths = [
            value.get('path') or value.get('image_url') or value.get('url')
            for value in values
        ]
        if all(
            isinstance(path, str)
            and pathlib.Path(urlparse(path).path).suffix.lower() in image_suffixes
            for path in paths
        ):
            return 'image'
        return ''

    @classmethod
    def _direct_input_value_slots(cls, context: Dict[str, Any]) -> set[str]:
        input_types = context.get('declared_input_types') or {}
        input_transports = context.get('declared_input_transports') or {}
        bindings = context.get('inputs') or {}
        if not isinstance(input_types, dict) or not isinstance(bindings, dict):
            return set()
        return {
            str(material) for material in bindings
            if str(input_transports.get(str(material)) or 'auto').strip().lower() != 'path'
            if str(input_types.get(str(material)) or '').strip().lower()
            in {'text', 'json', 'image'}
        }

    @staticmethod
    def _resolved_input_transports(
        context: Dict[str, Any], inputs: Dict[str, Any],
    ) -> Dict[str, str]:
        input_types = context.get('declared_input_types') or {}
        declared = context.get('declared_input_transports') or {}
        result: Dict[str, str] = {}
        for material, value in inputs.items():
            material_type = str(input_types.get(str(material)) or '').strip().lower()
            transport = str(declared.get(str(material)) or 'auto').strip().lower()
            if transport != 'auto':
                result[str(material)] = transport
                continue
            if material_type in {'text', 'json'}:
                result[str(material)] = 'value'
                continue
            if material_type == 'image':
                items = value if isinstance(value, list) else [value]
                result[str(material)] = (
                    'reference' if items and all(isinstance(item, dict) for item in items)
                    else 'path'
                )
                continue
            result[str(material)] = 'path'
        return result

    @staticmethod
    def _decode_input_value(item: Dict[str, Any], material_type: str) -> Any:
        content = base64.b64decode(str(item.get('content_base64') or ''))
        try:
            text = content.decode('utf-8')
        except UnicodeDecodeError as exc:
            if material_type == 'image':
                return None
            raise ValueError('scalar Workflow input must be valid UTF-8') from exc
        parsed: Any = None
        parsed_ok = False
        try:
            parsed = json.loads(text)
            parsed_ok = True
        except json.JSONDecodeError:
            pass
        if material_type == 'json':
            if not parsed_ok:
                raise ValueError('json Workflow input must contain valid JSON')
            # Durable JSON artifacts use {"data": ...} as their storage envelope.
            if isinstance(parsed, dict) and 'data' in parsed:
                return parsed['data']
            return parsed
        if material_type == 'text':
            # Durable text artifacts use {"text": ...}; external text resources
            # remain ordinary UTF-8 strings even when their contents look like JSON.
            mime_type = str(item.get('mime_type') or '').lower()
            if mime_type == 'application/json' and isinstance(parsed, dict):
                if isinstance(parsed.get('text'), str):
                    return parsed['text']
                if 'data' in parsed and isinstance(parsed['data'], str):
                    return parsed['data']
            return text
        if material_type == 'image':
            # Public image artifacts are sent by Core as a small JSON reference;
            # uploaded images are binary and must still be materialized locally.
            if isinstance(parsed, dict):
                path = parsed.get('path') or parsed.get('image_url') or parsed.get('url')
                if isinstance(path, str) and path.strip():
                    value = dict(parsed)
                    value['path'] = path.strip()
                    return value
            return None
        return text

    async def _resolve_inputs(self, client: httpx.AsyncClient, attempt: str, lease: str,
                              context: Dict[str, Any], workspace: str) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        root = pathlib.Path(workspace) / 'inputs'
        direct_slots = self._direct_input_value_slots(context)
        input_types = context.get('declared_input_types') or {}
        input_transports = context.get('declared_input_transports') or {}
        if not isinstance(input_types, dict):
            input_types = {}
        if not isinstance(input_transports, dict):
            input_transports = {}
        bindings = context.get('inputs') or {}
        for material, binding in bindings.items():
            value = await self.runtime.input(client, attempt, lease, str(material))
            is_list = isinstance(value.get('items'), list)
            items = value.get('items') if is_list else [value]
            material_type = str(input_types.get(str(material)) or '').strip().lower()
            inferred_type = ''
            if not material_type:
                inferred_type = self._infer_artifact_input_type(binding, items)
                if inferred_type:
                    material_type = inferred_type
                    input_types[str(material)] = inferred_type
                    context['declared_input_types'] = input_types
            transport = str(input_transports.get(str(material)) or 'auto').strip().lower()
            if transport != 'path' and (
                transport == 'value' or str(material) in direct_slots or inferred_type
            ) and material_type in {'text', 'json'}:
                values = [self._decode_input_value(item, material_type) for item in items]
                result[str(material)] = values if is_list else values[0]
                continue
            if transport != 'path' and material_type == 'image':
                references = [self._decode_input_value(item, material_type) for item in items]
                if all(reference is not None for reference in references):
                    result[str(material)] = references if is_list else references[0]
                    continue
                if transport == 'reference':
                    raise ValueError(
                        f'image Workflow input {material!r} does not contain a durable reference'
                    )
            paths = []
            list_root = root
            if is_list:
                safe_material = re.sub(r'[^0-9A-Za-z_.-]+', '_', str(material)).strip('._') or 'input'
                list_root = root / safe_material
                list_root.mkdir(parents=True, exist_ok=True)
            else:
                list_root.mkdir(parents=True, exist_ok=True)
            for index, item in enumerate(items, start=1):
                if material_type == 'image':
                    image_reference = self._decode_input_value(item, material_type)
                    if image_reference is not None:
                        paths.append(image_reference)
                        continue
                name = pathlib.Path(str(item.get('name') or material)).name or str(material)
                if is_list:
                    name = f'{index:04d}_{name}'
                target = list_root / name
                target.write_bytes(base64.b64decode(str(item.get('content_base64') or '')))
                paths.append(str(target))
            result[str(material)] = paths if is_list else paths[0]
        return result


def workflow_execution_params(context, inputs, params=None):
    """Overlay authoritative attempt fields on native host configuration."""
    result = dict(params or {})
    transports = WorkflowInputResolver._resolved_input_transports(context, inputs)
    result.update({
        'remote_inputs': inputs, 'remote_input_bindings': context.get('inputs') or {},
        'remote_input_types': context.get('declared_input_types') or {},
        'remote_prior_outputs': dict(context.get('prior_outputs') or {}),
        'remote_input_transports': transports,
        'remote_input_value_slots': sorted(key for key, value in transports.items()
                                           if value in {'value', 'reference'}),
    })
    # Older native contexts carry these fields only in their execution spec.
    # A field present on the current Attempt always wins, including empty values.
    for source, target in {
        'session_id': 'session_id', 'step_id': 'step_id', 'workflow_revision': 'revision_id',
        'launch_request': 'launch_user_input', 'user_request': 'current_user_input',
        'declared_output_types': 'output_slot_types', 'required_outputs': 'required_output_artifact_keys',
        'partial_selector': 'partial_indices',
    }.items():
        if source in context:
            result[target] = context[source]
    if 'user_request' in context or 'launch_request' in context:
        result['user_input'] = context.get('user_request') or context.get('launch_request') or ''
    return result
