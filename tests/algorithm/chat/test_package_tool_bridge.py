"""Real package callables share native context without per-tool adapters."""
import base64
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import lazyllm
import pytest
import yaml

from lazymind.chat.engine.subagent.context import get_context
from lazymind.chat.workflow.external_tools import (
    ExternalToolCallRequest, ExternalToolRequest, call_external_tool,
    list_external_tools, package_tree_hash,
)
from lazymind.chat.workflow.external_ppt_tools import ExternalToolError


SOURCE = '''from lazymind.chat.engine.subagent.context import require_context
from lazymind.chat.engine.subagent.tools import _save_artifact

def publish_report(title: str) -> dict:
    ctx = require_context()
    data = {'title': title, 'request': ctx.params['launch_user_input'],
            'input': ctx.params['remote_inputs']['brief']}
    ack = _save_artifact('report', data, content_type='json', internal_publish=True)
    return {'data': data, 'artifact': ack}
'''


def package_request(source=SOURCE, name='publish_report', files=None, step='write', outputs=None):
    if files is None:
        workflow = {'tool_scripts': [{'path': 'scripts/tools.py', 'functions': [name]}],
                    'runtime': {'publisher_owned_slots': ['report'], 'execution': {'version': '1',
                                'steps': {step: {'tools': [{'name': name, 'source': 'package'}]}}}}}
        files = {'workflow.yaml': yaml.safe_dump(workflow).encode(), 'scripts/tools.py': source.encode()}
    tree_hash = package_tree_hash(files)
    brief = {'content_base64': base64.b64encode(b'{"topic":"bridge"}').decode(),
             'mime_type': 'application/json'}
    return {'workflow_id': 'test', 'revision_id': 'revision', 'tree_hash': tree_hash, 'step_id': step,
            'package': {'tree_hash': tree_hash, 'files': {k: base64.b64encode(v).decode() for k, v in files.items()}},
            'execution_context': {'version': '1', 'source_type': 'builtin', 'tree_hash': tree_hash,
                                  'attempt': {'workflow_revision': 'revision', 'session_id': 'session',
                                              'attempt_id': 'attempt', 'step_id': step,
                                              'launch_request': 'Create a launch report',
                                              'inputs': {'brief': {'source_type': 'input_resource'}},
                                              'declared_input_types': {'brief': 'json'},
                                              'declared_outputs': list(outputs or {'report': 'json'}),
                                              'declared_output_types': outputs or {'report': 'json'}},
                                  'input_values': {'brief': brief}}}


def invoke(payload, name='publish_report', arguments=None):
    return call_external_tool(ExternalToolCallRequest(**payload, tool_name=name, arguments=arguments or {}))


def test_new_package_tool_lists_calls_and_publishes_without_adapter():
    payload = package_request()
    catalog = list_external_tools(ExternalToolRequest(**payload))['tools']
    assert catalog[0]['name'] == 'publish_report'
    assert catalog[0]['input_schema']['required'] == ['title']
    native_context = get_context()
    result = invoke(payload, arguments={'title': 'Release'})
    assert result['result']['data'] == {
        'title': 'Release', 'request': 'Create a launch report', 'input': {'topic': 'bridge'},
    }
    assert result['publications'][0]['value']['data'] == result['result']['data']
    assert result['publications'][0]['slot'] == 'report'
    assert 'path' not in result['result']['artifact']
    assert get_context() is native_context


def test_builtin_callable_takes_precedence_over_legacy_adapter_name():
    payload = package_request(source=SOURCE.replace('publish_report', 'smoke_verify'), name='smoke_verify')
    result = invoke(payload, name='smoke_verify', arguments={'title': 'Native callable'})
    assert result['result']['data']['title'] == 'Native callable'
    assert result['publications'][0]['slot'] == 'report'


@pytest.mark.parametrize('field,value', [('source_type', 'user'), ('tree_hash', '0' * 64), ('version', '2')])
def test_untrusted_context_never_imports_package(field, value):
    payload = package_request(source='raise AssertionError("must not import")')
    payload['execution_context'][field] = value
    with pytest.raises(ExternalToolError, match='Core-owned'):
        list_external_tools(ExternalToolRequest(**payload))


def test_no_context_keeps_legacy_arbitrary_code_denial():
    payload = package_request(source='raise AssertionError("must not import")')
    del payload['execution_context']
    with pytest.raises(ExternalToolError) as error:
        invoke(payload)
    assert error.value.code == 'TOOL_ADAPTER_UNAVAILABLE'


def test_arguments_cannot_override_context_and_undeclared_tool_cannot_run():
    payload = package_request()
    with pytest.raises(ExternalToolError) as error:
        invoke(payload, arguments={'title': 'x', 'execution_context': {'launch_request': 'forged'}})
    assert error.value.code == 'INVALID_ARGUMENT'
    with pytest.raises(ExternalToolError) as error:
        invoke(payload, name='undeclared')
    assert error.value.code == 'TOOL_NOT_ALLOWED'


def test_builtin_image_classifier_runs_original_package_implementation():
    root = Path(__file__).resolve().parents[3] / 'workflows' / 'image-workflow-v2'
    files = {str(p.relative_to(root)).replace('\\', '/'): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    payload = package_request(files=files, step='classify_request', outputs={'route_plan': 'json'})
    payload['execution_context']['attempt']['launch_request'] = '做三个橘猫静态表情包：收到、马上安排、搞定'
    result = invoke(payload, name='classify_image_request', arguments={
        'route': 'meme', 'rationale': 'The user requests three static orange-cat stickers.', 'delivery_mode': 'static',
    })
    assert result['result']['route_plan']['route'] == 'meme'
    assert result['result']['route_plan']['delivery_mode'] == 'static'
    assert result['publications'][0]['slot'] == 'route_plan'
    assert result['publications'][0]['value']['_source_tool'] == 'classify_image_request'


def test_concurrent_contexts_and_globals_are_isolated():
    from lazymind.chat.workflow import package_tool_bridge as bridge
    barrier = Barrier(2)

    def function():
        ctx = get_context()
        barrier.wait(timeout=10)
        assert lazyllm.globals['agentic_config']['launch_user_input'] == ctx.params['launch_user_input']
        return ctx.params['launch_user_input']

    payloads = [package_request(), package_request()]
    for i, payload in enumerate(payloads):
        payload['execution_context']['attempt']['launch_request'] = str(i)
    requests = [ExternalToolCallRequest(**payload, tool_name='publish_report') for payload in payloads]
    caller_sid = lazyllm.globals._sid
    with ThreadPoolExecutor(max_workers=2) as pool:
        def execute(request):
            return bridge.call_package_tool(request, function, {}, {'workflow.yaml': b'runtime: {}'})
        results = list(pool.map(execute, requests))
    assert [result['result'] for result in results] == ['0', '1']
    assert lazyllm.globals._sid == caller_sid


def test_exception_restores_context_and_does_not_return_partial_publications():
    payload = package_request(source=SOURCE.replace(
        "return {'data': data, 'artifact': ack}", "raise RuntimeError('tool failed after preparing an artifact')"))
    caller_sid, caller_context = lazyllm.globals._sid, get_context()
    with pytest.raises(RuntimeError, match='tool failed'):
        invoke(payload, arguments={'title': 'fail'})
    assert lazyllm.globals._sid == caller_sid
    assert get_context() is caller_context


def test_native_output_contract_rejection_is_an_actionable_tool_error():
    payload = package_request(outputs={'different_slot': 'json'})
    with pytest.raises(ExternalToolError) as error:
        invoke(payload, arguments={'title': 'wrong output'})
    assert error.value.code == 'INVALID_ARGUMENT'
    assert 'not declared' in error.value.public_message


def test_file_and_large_json_publications_survive_workspace_cleanup():
    source = '''from pathlib import Path
from lazymind.chat.engine.subagent.context import require_context
from lazymind.chat.engine.subagent.tools import _save_artifact
def publish_report():
    path = Path(require_context().workspace_path) / 'report.txt'
    path.write_text('hello', encoding='utf-8')
    _save_artifact('file', str(path), content_type='file')
    _save_artifact('files', [str(path)], content_type='file_list')
    return _save_artifact('report', {'body': 'x' * 40000}, content_type='json', internal_publish=True)
'''
    result = invoke(package_request(source=source, outputs={'report': 'json', 'file': 'file', 'files': 'file'}))
    artifacts = result['publications']
    assert base64.b64decode(artifacts[0]['value']['content_base64']) == b'hello'
    assert artifacts[1]['value']['paths'][0]['storage'] == 'inline_base64'
    assert artifacts[2]['content_type'] == 'json'
    assert artifacts[2]['value']['data'] == {'body': 'x' * 40000}
