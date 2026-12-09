"""Execute trusted builtin package callables using the native SubAgent context.

Core owns provenance, immutable inputs, execution fencing and publication. This
module owns only request-local execution; it never acknowledges durable saves.
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import mimetypes
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import lazyllm
import yaml
from lazyllm.tools.agent import ToolExecutionError

from lazymind.chat.engine.subagent.context import SubAgentContext, execution_context
from lazymind.chat.engine.tools.workspace_context import (
    WorkspaceContext, workflow_execution_scope, workspace_permission_scope,
)
from .execution_context import WorkflowInputResolver, workflow_execution_params
from .external_ppt_tools import ExternalToolError
from .external_tool_context import external_package_scope


def validate_context(request):
    envelope = request.execution_context or {}
    attempt = envelope.get('attempt') or {}
    if (envelope.get('version') != '1' or envelope.get('source_type') != 'builtin'
            or envelope.get('tree_hash') != request.tree_hash
            or attempt.get('workflow_revision') != request.revision_id
            or attempt.get('step_id') != request.step_id
            or not attempt.get('session_id') or not attempt.get('attempt_id')):
        raise ExternalToolError('TOOL_NOT_ALLOWED', 'A matching Core-owned builtin execution context is required.')
    return attempt


class _BoundInputs:
    def __init__(self, values):
        self.values = values

    async def input(self, client, attempt, lease, material):
        if material not in self.values:
            raise ExternalToolError('INVALID_ARGUMENT', 'An immutable bound input is missing.')
        return self.values[material]


def _inline_file(path, workspace):
    target = Path(path).resolve()
    if not target.is_relative_to(Path(workspace).resolve()) or not target.is_file():
        raise ExternalToolError('INVALID_ARGUMENT', 'Published files must belong to this tool workspace.')
    if not 0 < target.stat().st_size <= 20 * 1024 * 1024:
        raise ExternalToolError('INVALID_ARGUMENT', 'Published files must be nonempty and at most 20 MiB.')
    return {'storage': 'inline_base64', 'name': target.name,
            'mime_type': mimetypes.guess_type(target.name)[0] or 'application/octet-stream',
            'content_base64': base64.b64encode(target.read_bytes()).decode()}


def _publication(event, workspace):
    value = dict(event['value'])
    kind = event['content_type']
    if kind == 'file' and value.get('type') in {'text', 'json'}:
        # Native saves offload large scalar artifacts. Restore their typed wire
        # value so a temporary Python path never reaches Core.
        path = Path(value['path']).resolve()
        if not path.is_relative_to(Path(workspace).resolve()):
            raise ExternalToolError('INVALID_ARGUMENT', 'Artifact path is outside the execution workspace.')
        body = path.read_text(encoding='utf-8')
        kind = value.pop('type')
        value.pop('path', None)
        value.pop('size', None)
        value['data' if kind == 'json' else 'text'] = json.loads(body) if kind == 'json' else body
    elif kind in {'file', 'image'}:
        path = value.get('path')
        if path and Path(path).is_file():
            value.update(_inline_file(path, workspace))
            value.pop('path', None)
    elif kind == 'file_list':
        value['paths'] = [_inline_file(path, workspace) for path in value.get('paths', [])]
    return {'slot': event['slot'], 'content_type': kind, 'value': value, 'seq': event['seq']}


def _public_result(value, workspace):
    if isinstance(value, dict):
        return {key: _public_result(item, workspace) for key, item in value.items()
                if not (key == 'path' and isinstance(item, str) and item.startswith(workspace))}
    if isinstance(value, (list, tuple)):
        return [_public_result(item, workspace) for item in value]
    return value


def call_package_tool(request, function, arguments, files):
    attempt = validate_context(request)
    runtime = yaml.safe_load(files['workflow.yaml']).get('runtime') or {}
    values = request.execution_context.get('input_values') or {}
    with TemporaryDirectory(prefix='lm-tool-') as workspace:
        resolver = WorkflowInputResolver(_BoundInputs(values))
        inputs = asyncio.run(resolver._resolve_inputs(None, attempt['attempt_id'], '', attempt, workspace))
        params = dict(request.execution_context.get('params') or {})
        params['workflow_runtime'] = runtime
        params = workflow_execution_params(attempt, inputs, params)
        events = []
        ctx = SubAgentContext(
            task_id=attempt['attempt_id'], conversation_id=params.get('conversation_id') or attempt['session_id'],
            agent_type='workflow_step', objective=attempt.get('objective') or attempt.get('prompt') or '',
            params=params, workspace_path=workspace, input_slots=list(inputs),
            output_slots=attempt.get('declared_outputs') or [], db=None, emit=events.append,
        )
        # Package helpers also use lazyllm globals. Bind a private session and
        # restore the caller's session even on exceptions or concurrent calls.
        sid = 'workflow-tool-' + uuid4().hex
        with lazyllm.globals._bind_sid(sid), lazyllm.locals._scope(), execution_context(ctx), \
                workflow_execution_scope(), external_package_scope(files):
            try:
                lazyllm.globals['agentic_config'] = {
                    **params, 'workflow_session_id': attempt['session_id'],
                    'workspace_path': workspace, 'task_id': attempt['attempt_id'],
                }
                permission = WorkspaceContext.from_snapshot(
                    {}, user_id=params.get('user_id') or '', conversation_id=ctx.conversation_id, cwd=workspace,
                )
                with workspace_permission_scope(permission):
                    result = function(**arguments)
                    if inspect.isawaitable(result):
                        result = asyncio.run(result)
                publications = [_publication(event, workspace) for event in events if event.get('type') == 'artifact']
                return {'result': _public_result(result, workspace), 'publications': publications}
            except ToolExecutionError as exc:
                raise ExternalToolError('INVALID_ARGUMENT', str(exc)[:1024], public=True) from exc
            finally:
                lazyllm.globals._clear_sid(sid)
