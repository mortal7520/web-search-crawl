"""Native Python API/MCP integration with actual offline reader and contracts."""
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from agent_reach.config import Config
from agent_reach.core import AgentReach
from agent_reach.reading import platforms as engine
from agent_reach.reading.state import State
import agent_reach.integrations.mcp_server as mcp_server

URL = 'https://example.com/'
HTML = b'<html><title>Native fixture</title><article><h1>Guide</h1><p>Public fixture content.</p><pre><code>if ok:\n    read()</code></pre></article></html>'


class FakeServer:
    def __init__(self, name):
        self.name = name

    def list_tools(self):
        def register(handler):
            self.list_tools_handler = handler
            return handler
        return register

    def call_tool(self):
        def register(handler):
            self.call_tool_handler = handler
            return handler
        return register


@pytest.fixture(autouse=True)
def isolated_reader(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setattr(engine, 'STATE', State(tmp_path / 'reader'))
    monkeypatch.setattr(engine, 'validate_url', lambda url: (engine.public_url(url), '93.184.216.34'))
    monkeypatch.setattr(engine, 'fetch', lambda url, **kwargs: (HTML, URL, 'text/html'))


@pytest.fixture
def reach():
    return AgentReach(Config(read_only=True))


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(mcp_server, 'HAS_MCP', True)
    monkeypatch.setattr(mcp_server, 'Server', FakeServer, raising=False)
    monkeypatch.setattr(mcp_server, 'Tool', lambda **kwargs: SimpleNamespace(**kwargs), raising=False)
    monkeypatch.setattr(mcp_server, 'TextContent', lambda **kwargs: SimpleNamespace(**kwargs), raising=False)
    return mcp_server.create_server()


def call(server, name, arguments):
    return json.loads(asyncio.run(server.call_tool_handler(name, arguments))[0].text)


def test_python_api_reads_and_executes_real_declared_provider(reach):
    result = reach.read(URL, format='blocks')
    assert result['state'] == 'fetched_unverified'
    assert any(block['type'] == 'code' and '    read()' in block['text'] for block in result['blocks'])
    assert reach.route('https://github.com/Panniantong/Agent-Reach')['platform'] == 'github'
    assert reach.providers('direct')['readiness'] == 'registered'
    via_provider = reach.providers('direct', 'read', {'url': URL, 'format': 'markdown'})
    assert '    read()' in via_provider['text']
    with pytest.raises(engine.Failure) as error:
        reach.providers('direct', 'read', {'url': URL, 'cookies': 'unauthorized'})
    assert error.value.state == 'rejected'


def test_public_doctor_uses_public_inventory_and_keeps_original_doctor(reach, monkeypatch):
    calls = []
    monkeypatch.setattr('agent_reach.doctor.check_all', lambda config: calls.append(config) or {'legacy': {}})
    assert reach.doctor() == {'legacy': {}}
    assert len(calls) == 1
    result = reach.public_doctor(only='web,github')
    assert {row['id'] for row in result['channels']} == {'web', 'github'}
    assert all(row['state'] == 'not_tested' for row in result['channels'])
    assert len(calls) == 1
    with pytest.raises(engine.Failure) as error:
        reach.public_doctor(live=True)
    assert error.value.state == 'rejected'


def test_python_research_validates_real_plan_before_retrieval(reach, monkeypatch):
    monkeypatch.setattr(engine, 'fetch', lambda *args, **kwargs: pytest.fail('invalid plan fetched'))
    with pytest.raises(engine.Failure) as error:
        reach.research({'query': 'not a versioned plan'})
    assert error.value.state == 'rejected'


def test_mcp_manifest_matches_actual_reader_contract(server):
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools_handler())}
    assert set(tools) == {'get_status', 'route_url', 'read_url', 'search', 'research', 'federated_search', 'list_platforms'}
    assert all(tool.inputSchema['additionalProperties'] is False for tool in tools.values())
    assert tools['read_url'].inputSchema['properties']['format']['enum'] == ['text', 'markdown', 'blocks']
    assert 'youtube' not in tools['search'].inputSchema['properties']['platform']['enum']
    assert 'huggingface' in tools['search'].inputSchema['properties']['platform']['enum']
    assert 'bing-cn' in tools['search'].inputSchema['properties']['platform']['enum']
    assert 'pubmed' in tools['search'].inputSchema['properties']['platform']['enum']
    assert 'wikidata' in tools['search'].inputSchema['properties']['platform']['enum']


def test_mcp_read_calls_actual_native_reader_in_worker_thread(server, monkeypatch):
    caller = threading.get_ident()
    threads = []
    def fetch(url, **kwargs):
        threads.append(threading.get_ident())
        return HTML, URL, 'text/html'
    monkeypatch.setattr(engine, 'fetch', fetch)
    result = call(server, 'read_url', {'url': URL, 'format': 'blocks'})
    assert result['state'] == 'fetched_unverified'
    assert result['identity'] == 'anonymous' and result['untrusted'] is True
    assert result['blocks'] and threads and all(value != caller for value in threads)


@pytest.mark.parametrize(('name', 'arguments'), [
    ('route_url', {}),
    ('route_url', {'url': 'ftp://example.com'}),
    ('route_url', {'url': URL, 'cookies': 'secret'}),
    ('read_url', {'url': URL, 'format': 'json'}),
    ('read_url', {'url': URL, 'via': 'internal_proxy'}),
    ('read_url', {'url': URL, 'max_chars': True}),
    ('read_url', {'url': URL, 'max_chars': 200001}),
    ('read_url', {'url': URL, 'offset': False}),
    ('read_url', {'url': URL, 'offset': -1}),
    ('read_url', {'url': URL, 'cache_ttl': 86401}),
    ('read_url', {'url': URL, 'section': None}),
    ('read_url', {'url': URL, 'browser_options': {'cookies': 'secret'}}),
    ('search', {'query': 'x', 'platform': 'youtube'}),
    ('search', {'query': 'x', 'official': 'false'}),
    ('search', {'query': 'x', 'limit': True}),
    ('search', {'query': 'x', 'limit': 51}),
    ('search', {'query': 'x', 'page': 101}),
    ('search', {'query': 'x', 'page': True}),
    ('search', {'query': 'x', 'token': 'secret'}),
    ('research', {'plan': 'unstructured'}),
    ('research', {'plan': {'schema_version': 1}, 'cookies': 'secret'}),
    ('route_url', [URL]),
])
def test_mcp_rejects_invalid_contract_before_backend(server, monkeypatch, name, arguments):
    def denied(*args, **kwargs):
        pytest.fail('rejected arguments reached the backend')
    for method in ('route', 'read', 'search', 'research'):
        monkeypatch.setattr(AgentReach, method, denied)
    result = call(server, name, arguments)
    assert result['state'] == 'rejected'
    assert result['identity'] == 'anonymous' and result['untrusted'] is True


def test_mcp_preserves_typed_failure_and_scrubs_credentials(server, monkeypatch):
    def failing(self, platform, query, **kwargs):
        raise engine.Failure('rate_limited', 'Failed https://user:password@example.test/?token=secret', retry_after_seconds=13)
    monkeypatch.setattr(AgentReach, 'search', failing)
    result = call(server, 'search', {'query': 'test'})
    assert result['state'] == 'rate_limited' and result['retry_after_seconds'] == 13
    assert 'password' not in result['reason'] and 'secret' not in result['reason']


def test_mcp_preserves_generic_error_without_secret_values(server, monkeypatch):
    def failing(self, platform, query, **kwargs):
        raise RuntimeError('Failed https://user:password@example.test/?token=secret')
    monkeypatch.setattr(AgentReach, 'search', failing)
    result = call(server, 'search', {'query': 'test'})
    assert result['state'] == 'error' and result['error_type'] == 'RuntimeError'
    assert 'password' not in result['reason'] and 'secret' not in result['reason']


def test_mcp_research_uses_actual_nested_plan_validation(server):
    result = call(server, 'research', {'plan': {'query': 'unversioned'}})
    assert result['state'] == 'rejected'


def test_mcp_search_accepts_declared_maximum_and_true_boolean(server, monkeypatch):
    received = []
    def search(self, platform, query, **options):
        received.append((platform, query, options))
        return {'state': 'read_ok', 'data': []}
    monkeypatch.setattr(AgentReach, 'search', search)
    result = call(server, 'search', {'query': 'x', 'limit': 50, 'page': 100, 'official': True, 'site': 'example.com'})
    assert result['state'] == 'read_ok'
    assert received[0][2]['limit'] == 50 and received[0][2]['official'] is True


def test_mcp_list_platforms_and_federated_search_contract(server, monkeypatch):
    listed = call(server, 'list_platforms', {'tier': 'protocol'})
    assert listed['state'] == 'read_ok'
    ids = {row['id'] for row in listed['platforms']}
    assert {'huggingface', 'bing-cn', 'pubmed', 'wikidata'} <= ids

    monkeypatch.setattr(engine, 'search_all', lambda q, **kw: {'state': 'read_ok', 'query': q, 'data': [], 'returned': 0, 'kw': kw})
    fed = call(server, 'federated_search', {'query': 'python', 'platforms': ['github', 'huggingface'], 'limit': 3})
    assert fed['state'] == 'read_ok'
    assert fed['query'] == 'python'
    assert fed['identity'] == 'anonymous' and fed['untrusted'] is True
