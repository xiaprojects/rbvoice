"""
Contract test: rbllm_client.py against the real rb-llm server (../rb-llm), its real engine client,
and rb-llm's own slow fake llama-server. rb-llm validates requests against its schemas when
jsonschema is installed. Skipped when ../rb-llm is not checked out next to rbvoice (as in CI).
"""
import contextlib
import io
import json
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from conftest import ROOT, RULES, config_for

RB_LLM = ROOT.parent / "rb-llm"
pytestmark = pytest.mark.skipif(not (RB_LLM / "rbllm" / "server.py").is_file(), reason="../rb-llm not checked out")


@pytest.fixture(scope="module")
def rb_llm():
    sys.path[:0] = [str(RB_LLM), str(RB_LLM / "tests")]
    from helpers import CATALOG_DIR, DEMO
    from rbllm.catalog import CatalogStore
    from rbllm.llama_client import LlamaClient
    from rbllm.server import App, start_background
    from rbllm.status import StatusProvider
    from test_cancel import SlowLlama

    llama = ThreadingHTTPServer(("127.0.0.1", 0), SlowLlama)
    llama.daemon_threads = True
    threading.Thread(target=llama.serve_forever, daemon=True).start()
    catalogs = CatalogStore()
    catalogs.load_dir(CATALOG_DIR)
    app = App(LlamaClient(f"http://127.0.0.1:{llama.server_address[1]}", "fake"), catalogs,
              StatusProvider(demo_path=DEMO), str(RB_LLM / "web"), "fake")
    httpd, _ = start_background(app)
    yield f"http://127.0.0.1:{httpd.server_address[1]}", SlowLlama
    for server in (httpd, llama):
        server.shutdown()
        server.server_close()


@pytest.fixture
def setup(rb_llm, rb, tmp_path):
    import assistant
    import rbllm_client
    url, llama = rb_llm
    llama.modes = []
    llama.started.clear()
    llama.closed.clear()
    (tmp_path / "db.airfields.json").write_text(json.dumps(rb.data["/settings/db.airfields.json"]))
    client = rbllm_client.RbLlmClient(url, "it", rb.url, str(tmp_path), deadline_s=8, rules_path=str(RULES))
    assert client.check_health()
    # The context of a real conversation: an altitude question, then one the keywords are not sure of
    config, ctx, history = config_for("it", rb), assistant.SessionContext(), []
    with contextlib.redirect_stdout(io.StringIO()):
        history.append({"role": "user", "content": "computer dimmi la quota"})
        history.append({"role": "assistant", "content": assistant.route_utterance(history[0]["content"], ctx, config)[0]})
        session = dict(ctx.Context)
        _, nlu = assistant.route_utterance("computer che tempo fa domani", ctx, config)
    assert nlu["llm_candidate"]
    return client, llama, nlu, session, history


def test_ask_with_context(setup):
    client, llama, nlu, session, history = setup
    result = client.ask("computer che tempo fa domani", nlu, session, history)
    assert result.log["http"] == 200 and result.log["context_sent"] and client.supports_context
    assert result.answer and result.log["ungrounded"] == [] and result.log["display"]


def test_cancel_frees_the_engine(setup):
    import rbllm_client
    client, llama, nlu, session, history = setup
    llama.modes = ["stream"]
    worker = rbllm_client.LlmWorker(client)
    t0 = time.monotonic()
    worker.submit("computer che tempo fa domani", nlu, session, history, "non ho capito")
    assert llama.started.wait(5)
    time.sleep(0.2)
    worker.cancel()
    jobs = []
    while not jobs and time.monotonic() - t0 < 5:
        jobs = worker.finished()
        time.sleep(0.02)
    assert jobs[0].cancelled and jobs[0].result.log["status"] == "cancelled"
    assert llama.closed.wait(2), "the engine stream must be closed"
    assert time.monotonic() - t0 < 2.5


def test_same_session_supersedes(setup):
    client, llama, nlu, session, history = setup
    llama.modes = ["stream", "answer"]
    results = {}
    first = threading.Thread(target=lambda: results.update(first=client.ask("computer che tempo fa domani", nlu, session, history)))
    first.start()
    assert llama.started.wait(5)
    time.sleep(0.2)
    results["second"] = client.ask("computer e la quota adesso", nlu, session, history)
    first.join(timeout=5)
    assert results["first"].log["status"] == "superseded" and results["first"].answer is None
    assert results["second"].answer


def test_deadline(setup):
    client, llama, nlu, session, history = setup
    llama.modes = ["prefill"]
    client.deadline_ms = 1000
    t0 = time.monotonic()
    result = client.ask("computer che tempo fa domani", nlu, session, history)
    assert result.answer is None and time.monotonic() - t0 < 2.5
