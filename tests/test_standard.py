"""Unit tests for the parts of this migration that can be verified offline.

Config handling, host derivation, project selection, resume de-duplication,
retry semantics, logging levels and the end-of-run report. The migration as a
whole is exercised end to end against real workspaces, not here.

Run:  python -m pytest tests/ -q
"""

import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migration import qase_http
from migration.config import (
    ConfigError,
    api_base_url,
    is_dedicated_cluster,
    load_config,
    missing_projects,
    resolve_default_user,
    select_projects,
)
from migration.run_report import (
    LEVELS,
    REPORT,
    VERBOSE,
    normalise_level,
    setup_run_logging,
    write_stats_files,
)
from migration.step_logging import set_current_project
from migration.utils import (
    MigrationMappings,
    MigrationStats,
    fork_mappings_for_parallel_project,
    merge_migration_stats,
)
from qase_service import QaseService


def _write(tmp_path, data, name="config.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)
    return str(path)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def test_missing_config_fails_loudly(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(str(tmp_path / "nope.json"))


def test_invalid_json_fails_loudly(tmp_path):
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(_write(tmp_path, "{ not json"))


def test_non_object_config_fails(tmp_path):
    with pytest.raises(ConfigError, match="JSON object"):
        load_config(_write(tmp_path, "[1, 2]"))


def test_environment_overrides_file(tmp_path, monkeypatch):
    path = _write(tmp_path, {"source": {"api_token": "file"}, "target": {"api_token": "file"}})
    monkeypatch.setenv("QASE_SOURCE_API_TOKEN", "from-env")
    monkeypatch.setenv("QASE_TARGET_SCIM_TOKEN", "scim-env")
    config, _ = load_config(path)
    assert config["source"]["api_token"] == "from-env"
    assert config["target"]["api_token"] == "file"
    assert config["target"]["scim_token"] == "scim-env"


def test_legacy_keys_are_still_read_with_a_warning(tmp_path):
    path = _write(tmp_path, {
        "options": {"only_projects": ["ABC"], "skip_projects": ["XYZ"], "preserve_ids": True},
        "users": {"inactive": False},
    })
    config, warnings = load_config(path)
    assert config["projects"]["import"] == ["ABC"]
    assert config["projects"]["exclude"] == ["XYZ"]
    assert config["cases"]["preserve_ids"] is True
    assert config["users"]["only_active"] is True
    assert len(warnings) == 4


def test_empty_legacy_only_projects_means_all(tmp_path):
    config, _ = load_config(_write(tmp_path, {"options": {"only_projects": []}}))
    assert config["projects"]["import_all"] is True


def test_new_keys_win_over_legacy(tmp_path):
    config, warnings = load_config(_write(tmp_path, {
        "projects": {"import": ["NEW"]},
        "options": {"only_projects": ["OLD"]},
    }))
    assert config["projects"]["import"] == ["NEW"]
    assert warnings == []


def test_example_config_parses_and_has_only_placeholders():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config, warnings = load_config(os.path.join(root, "config.example.json"))
    assert warnings == []
    assert config["source"]["api_token"].startswith("<")
    assert config["target"]["api_token"].startswith("<")
    assert config["migration"]["allow_existing_target"] is False


# --------------------------------------------------------------------------
# Hosts
# --------------------------------------------------------------------------

@pytest.mark.parametrize("host,expected", [
    ("qase.io", "https://api.qase.io"),
    ("acme.qase.io", "https://api-acme.qase.io"),
])
def test_api_base_url(host, expected):
    assert api_base_url({"host": host}) == expected


def test_dedicated_cluster_detection():
    assert is_dedicated_cluster("qase.io") is False
    assert is_dedicated_cluster("acme.qase.io") is True


@pytest.mark.parametrize("host,scim", [
    ("qase.io", "app.qase.io"),
    ("acme.qase.io", "app-acme.qase.io"),
])
def test_scim_host_follows_api_host(host, scim):
    assert QaseService("t", host=host).scim_host == scim


def test_sdk_clients_carry_the_retry_policy():
    svc = QaseService("t")
    for client in (svc.client, svc.client_v2):
        retries = client.rest_client.pool_manager.connection_pool_kw["retries"]
        assert 429 in retries.status_forcelist and 408 in retries.status_forcelist
        assert 404 not in retries.status_forcelist


# --------------------------------------------------------------------------
# Project selection
# --------------------------------------------------------------------------

AVAILABLE = ["ABC", "Def", "GHI"]


def test_select_import_list_is_case_insensitive():
    assert select_projects({"projects": {"import": ["abc", "DEF"]}}, AVAILABLE) == ["ABC", "Def"]


def test_select_import_all_minus_exclude():
    assert select_projects({"projects": {"import_all": True, "exclude": ["ghi"]}}, AVAILABLE) == ["ABC", "Def"]


def test_select_nothing_when_unset():
    assert select_projects({}, AVAILABLE) == []


def test_missing_projects_are_reported():
    assert missing_projects({"projects": {"import": ["ABC", "NOPE"]}}, AVAILABLE) == ["NOPE"]
    assert missing_projects({"projects": {"import_all": True}}, AVAILABLE) == []


# --------------------------------------------------------------------------
# users.default
# --------------------------------------------------------------------------

def test_default_user_accepts_an_id():
    assert resolve_default_user(None, 7)[0] == 7
    assert resolve_default_user(None, "7")[0] == 7


def test_default_user_unset_is_the_owner():
    assert resolve_default_user(None, None)[0] == 1


def test_default_user_rejects_nonsense():
    assert resolve_default_user(None, "someone")[0] is None
    assert resolve_default_user(None, True)[0] is None


def test_default_user_resolves_an_email(monkeypatch):
    from qase.api_client_v1.api import authors_api

    page = SimpleNamespace(result=SimpleNamespace(entities=[
        SimpleNamespace(id=4, email="Owner@Example.com"),
    ]))
    monkeypatch.setattr(authors_api.AuthorsApi, "get_authors", lambda self, **kw: page)
    user_id, _ = resolve_default_user(SimpleNamespace(client=None), "owner@example.com")
    assert user_id == 4
    user_id, detail = resolve_default_user(SimpleNamespace(client=None), "nobody@example.com")
    assert user_id is None and "no user" in detail


def test_unmapped_author_uses_the_configured_default():
    mappings = MigrationMappings()
    mappings.default_user_id = 9
    mappings.users = {1: 2}
    assert mappings.get_user_id(1) == 2
    assert mappings.get_user_id(5) == 9


# --------------------------------------------------------------------------
# Resume
# --------------------------------------------------------------------------

def test_loaded_mapping_keys_are_integers(tmp_path):
    """JSON keys are strings; every 'already migrated' check compares integers."""
    path = tmp_path / "mappings.json"
    path.write_text(json.dumps({
        "suites": {"P": {"1": 10}},
        "cases": {"P": {"5": 50}},
        "runs": {"P": {"7": 70}},
        "shared_steps": {"P": {"abc123": "def456"}},
        "results_done": {"P": [7]},
    }))
    m = MigrationMappings()
    m.load_from_file(str(path))
    assert m.suites == {"P": {1: 10}}
    assert m.cases == {"P": {5: 50}}
    assert m.runs == {"P": {7: 70}}
    assert m.shared_steps == {"P": {"abc123": "def456"}}
    assert m.results_done == {"P": [7]}


def test_mappings_round_trip(tmp_path):
    m = MigrationMappings()
    m.cases = {"P": {1: 2}}
    m.results_done = {"P": [3]}
    path = str(tmp_path / "m.json")
    m.save_to_file(path)
    loaded = MigrationMappings()
    loaded.load_from_file(path)
    assert loaded.cases == {"P": {1: 2}} and loaded.results_done == {"P": [3]}


def test_parallel_fork_sees_previous_run_but_does_not_share_dicts():
    base = MigrationMappings()
    base.cases = {"P": {1: 2}}
    base.default_user_id = 5
    fork = fork_mappings_for_parallel_project(base)
    assert fork.cases == {"P": {1: 2}}
    assert fork.default_user_id == 5
    fork.cases["P"][3] = 4
    assert base.cases == {"P": {1: 2}}


def test_suites_already_migrated_are_not_created_again(monkeypatch):
    from migration.create import suites as suites_mod
    from migration.extract import suites as extract_mod

    all_suites = {1: {"id": 1, "title": "Root"}, 2: {"id": 2, "title": "Child"}}
    tree = {None: [1], 1: [2]}
    monkeypatch.setattr(extract_mod, "extract_suites", lambda svc, code: (all_suites, tree))
    created = []

    class FakeSuitesApi:
        def __init__(self, client):
            pass

        def create_suite(self, code, suite_create):
            created.append(suite_create.title)
            return SimpleNamespace(status=True, result=SimpleNamespace(id=100 + len(created)))

    monkeypatch.setattr(suites_mod, "SuitesApi", FakeSuitesApi)
    mappings = MigrationMappings()
    mappings.suites = {"P": {1: 11}}
    stats = MigrationStats()
    result = suites_mod.migrate_suites(None, SimpleNamespace(client=None), "P", "P", mappings, stats)
    assert created == ["Child"]
    assert result == {1: 11, 2: 101}
    assert stats.entities_reused["suites"] == 1


# --------------------------------------------------------------------------
# Retry policy against a local server
# --------------------------------------------------------------------------

class _Script(BaseHTTPRequestHandler):
    responses = []
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        status, headers = type(self).responses.pop(0) if type(self).responses else (200, {})
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(qase_http._BackoffRetry, "get_backoff_time", lambda self: 0)
    httpd = HTTPServer(("127.0.0.1", 0), _Script)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    _Script.hits = 0
    yield f"http://127.0.0.1:{httpd.server_address[1]}/"
    httpd.shutdown()


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_transient_status_is_retried(server, status):
    _Script.responses = [(status, {}), (200, {})]
    assert qase_http.get(server, timeout=5).status_code == 200
    assert _Script.hits == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_deterministic_4xx_fails_fast(server, status):
    _Script.responses = [(status, {})]
    assert qase_http.get(server, timeout=5).status_code == status
    assert _Script.hits == 1


def test_retry_after_is_honoured(server, monkeypatch):
    slept = []
    monkeypatch.setattr(qase_http.time, "sleep", slept.append)
    _Script.responses = [(429, {"Retry-After": "2"}), (200, {})]
    assert qase_http.get(server, timeout=5).status_code == 200
    assert slept == [2.0]


def test_short_retry_after_never_undercuts_backoff(monkeypatch):
    slept = []
    monkeypatch.setattr(qase_http.time, "sleep", slept.append)
    retry = qase_http.build_retry()
    monkeypatch.setattr(type(retry), "get_backoff_time", lambda self: 12.0)
    monkeypatch.setattr(type(retry), "get_retry_after", lambda self, response: 1.0)
    retry.sleep(response=object())
    assert slept == [12.0]


# --------------------------------------------------------------------------
# Logging and the report
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (None, "info"), ("WARN", "warn"), ("warning", "warn"), ("verbose", "verbose"),
    ("debug", "debug"), ("nonsense", "info"),
])
def test_normalise_level(raw, expected):
    assert normalise_level(raw) == expected


def test_verbose_sits_between_info_and_debug():
    assert LEVELS["debug"] < VERBOSE < LEVELS["info"]


def test_warnings_become_report_lines_grouped_by_project(tmp_path):
    setup_run_logging("t", level="info", write_to_file=True, log_dir=str(tmp_path))
    log = logging.getLogger("migration.create.cases")
    set_current_project("ABC")
    log.warning("case 5 dropped a field")
    set_current_project(None)
    log.error("workspace-level failure")
    log.info("progress is not an issue")
    logging.getLogger("urllib3.connectionpool").warning("Retrying (Retry(total=5))")
    assert [(i["project"], i["level"], i["step"]) for i in REPORT.issues] == [
        ("ABC", "warn", "cases"),
        ("workspace", "error", "cases"),
    ]


def test_log_file_starts_with_the_version(tmp_path):
    paths = setup_run_logging("t2", write_to_file=True, log_dir=str(tmp_path), prefix="acme")
    assert os.path.basename(paths["full"]) == "acme_workspace_t2.log"
    with open(paths["full"], encoding="utf-8") as handle:
        assert handle.readline().startswith("# qase-workspace-migration v")


def test_no_log_files_when_disabled(tmp_path):
    paths = setup_run_logging("t3", write_to_file=False, log_dir=str(tmp_path / "logs"))
    assert paths["full"] is None
    assert not (tmp_path / "logs").exists()


def test_stats_files_include_the_issue_list(tmp_path):
    setup_run_logging("t4", write_to_file=False)
    logging.getLogger("x").warning("something skipped")
    stats = MigrationStats()
    stats.add_entity("cases", 3, 3)
    stats.add_reused("cases", 2)
    written = write_stats_files(stats, prefix="acme", stats_dir=str(tmp_path))
    data = json.loads(open(written[0], encoding="utf-8").read())
    assert data["entities"] == [{"entity": "cases", "source": 3, "migrated": 3, "reused_from_previous_run": 2}]
    assert data["issues"][0]["message"] == "something skipped"
    assert any(p.endswith("acme_stats.xlsx") for p in written)


def test_worker_stats_merge_reused_counts():
    main, worker = MigrationStats(), MigrationStats()
    worker.add_entity("runs", 4, 4)
    worker.add_reused("runs", 4)
    merge_migration_stats(main, worker)
    assert main.entities_reused == {"runs": 4}


# --------------------------------------------------------------------------
# Milestones and plans
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("2026-07-02T21:00:00-03:00", 1783036800),   # same instant as 2026-07-03 00:00 UTC
    ("2026-07-03T00:00:00Z", 1783036800),
    ("2026-07-03", 1783036800),
    (1783036800, 1783036800),
    (None, None),
    ("", None),
])
def test_milestone_due_date_is_a_unix_timestamp(raw, expected):
    from migration.create.milestones import due_date_timestamp

    assert due_date_timestamp(raw) == expected


def test_unreadable_due_date_is_dropped_not_fatal():
    from migration.create.milestones import due_date_timestamp

    assert due_date_timestamp("next tuesday") is None


def test_plan_cases_are_mapped_and_cached(monkeypatch):
    from qase.api_client_v1.api import plans_api
    from migration.create.runs import _plan_target_case_ids

    calls = []

    def fake_get_plan(self, code, id):
        calls.append(id)
        return SimpleNamespace(result=SimpleNamespace(cases=[
            SimpleNamespace(case_id=1), SimpleNamespace(case_id=2), SimpleNamespace(case_id=9),
        ]))

    monkeypatch.setattr(plans_api.PlansApi, "get_plan", fake_get_plan)
    cache = {}
    source = SimpleNamespace(client=None)
    assert _plan_target_case_ids(source, "P", 5, {1: 11, 2: 12}, cache) == {11, 12}
    assert _plan_target_case_ids(source, "P", 5, {1: 11, 2: 12}, cache) == {11, 12}
    assert calls == [5]


def test_example_config_defaults_to_keeping_run_scope():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config, _ = load_config(os.path.join(root, "config.example.json"))
    assert config["runs"]["link_to_plan"] is False


# --------------------------------------------------------------------------
# Users without SCIM: matching existing target users by email
#
# SCIM is an Enterprise feature. Creating users needs it; matching users that
# already exist in the target does not, because both sides are read through the
# public authors endpoint. These tests pin that down, since the difference
# decides whether migrated history carries real author names or one default user.
# --------------------------------------------------------------------------

def _user_service(scim_token=None):
    """A QaseService-shaped stub: only the SCIM attributes are consulted."""
    return SimpleNamespace(
        scim_token=scim_token,
        scim_client=None,
        client=SimpleNamespace(configuration=SimpleNamespace(host="https://api.qase.io/v1")),
    )


def _run_migrate_users(monkeypatch, config, source_users, target_users):
    from migration.create import users as users_module
    from migration.extract import users as extract_users_module

    # migrate_users imports extract_users inside the function, so patch it at
    # its source module rather than on the importer.
    monkeypatch.setattr(extract_users_module, "extract_users", lambda _svc: source_users)

    class _FakeAuthorsApi:
        def __init__(self, _client):
            pass

        def get_authors(self, limit=100, offset=0, type=None):
            entities = target_users if offset == 0 else []
            # extract_entities_from_response needs both status and result.
            return SimpleNamespace(status=True, result=SimpleNamespace(entities=entities))

    monkeypatch.setattr(users_module, "AuthorsApi", _FakeAuthorsApi)

    mappings = SimpleNamespace(users={}, user_uuid_mapping={}, user_email_mapping={})
    stats = SimpleNamespace(add_entity=lambda *a, **k: None)
    return users_module.migrate_users(
        _user_service(config.get("_source_scim")),
        _user_service(config.get("_target_scim")),
        mappings,
        stats,
        config,
    )


SOURCE_USERS = [
    {"id": 11, "email": "Ada@company.com", "name": "Ada", "is_active": True},
    {"id": 12, "email": "grace@company.com", "name": "Grace", "is_active": True},
    {"id": 13, "email": "gone@company.com", "name": "Gone", "is_active": False},
]
TARGET_USERS = [
    {"id": 91, "email": "ada@company.com", "name": "Ada", "is_active": True},
    {"id": 92, "email": "grace@company.com", "name": "Grace", "is_active": True},
]


def test_users_match_by_email_without_scim(monkeypatch):
    """No SCIM tokens: existing target users are still matched, case-insensitively."""
    mapping = _run_migrate_users(
        monkeypatch,
        {"users": {"migrate": True, "create": False, "default": 1}},
        SOURCE_USERS,
        TARGET_USERS,
    )
    assert mapping[11] == 91, "mixed-case source email should match the target user"
    assert mapping[12] == 92
    # A source user with no target match is pointed at users.default, so their
    # cases and runs still get a valid author rather than failing to create.
    assert mapping[13] == 1, "an unmatched source user falls back to users.default"


def test_user_creation_still_requires_scim(monkeypatch):
    """users.create is the part that genuinely needs SCIM, so it must still refuse."""
    with pytest.raises(ValueError, match="SCIM token is required"):
        _run_migrate_users(
            monkeypatch,
            {"users": {"migrate": True, "create": True, "default": 1}},
            SOURCE_USERS,
            TARGET_USERS,
        )


def test_migrate_users_disabled_returns_empty(monkeypatch):
    """users.migrate false stays a no-op, whatever else is set."""
    assert _run_migrate_users(
        monkeypatch,
        {"users": {"migrate": False, "create": True}},
        SOURCE_USERS,
        TARGET_USERS,
    ) == {}


# --------------------------------------------------------------------------
# Attachment references inside steps
#
# Qase returns a step's attachments as hash strings in some payloads and as
# objects in others. Using an object as a dict key raises "unhashable type:
# dict", which aborted the whole test case migration for a project mid-run.
# --------------------------------------------------------------------------

def test_source_attachment_hash_accepts_every_shape():
    from migration.create.cases import source_attachment_hash

    h = "a" * 32
    assert source_attachment_hash(h) == h, "plain hash string"
    assert source_attachment_hash({"hash": h}) == h, "object carrying a hash"
    assert source_attachment_hash(
        {"url": f"https://company.qase.io/attachment/{h}/screenshot.png"}
    ) == h, "object carrying only a url"
    assert source_attachment_hash(SimpleNamespace(hash=h)) == h, "SDK model object"
    assert source_attachment_hash({"file_name": "no-hash-here.png"}) is None
    assert source_attachment_hash(None) is None


def test_step_attachments_as_objects_do_not_crash():
    """The exact shape that raised TypeError: unhashable type: 'dict'."""
    from migration.create.cases import transform_case_data

    source_hash, target_hash = "b" * 32, "c" * 32
    case = {
        "id": 1,
        "title": "case with an attachment on a step",
        "steps": [{"action": "do the thing", "attachments": [{"hash": source_hash}]}],
    }
    mappings = SimpleNamespace(
        default_user_id=1,
        get_user_id=lambda _uid: 1,
        target_workspace_hash=None,
        custom_fields={},
    )

    case_data = transform_case_data(
        case, {}, {}, {}, {}, {}, {}, {source_hash: target_hash}, mappings
    )

    assert case_data is not None
    assert case_data["steps"][0]["attachments"] == [target_hash], (
        "a step attachment given as an object should map to the target hash"
    )


# --------------------------------------------------------------------------
# Environments: Qase turns "" into null and then rejects null
# --------------------------------------------------------------------------

def test_environment_payload_omits_empty_host(monkeypatch):
    """host="" is a 400 from the API; the field has to be left out entirely."""
    from migration.create import environments as env_module

    sent = []

    class _FakeEnvironmentsApi:
        def __init__(self, _client):
            pass

        def create_environment(self, code=None, environment_create=None):
            sent.append(environment_create.to_dict())
            return SimpleNamespace(status=True, result=SimpleNamespace(id=7))

    monkeypatch.setattr(env_module, "EnvironmentsApi", _FakeEnvironmentsApi)
    # imported inside the function, so patch it at its source module
    from migration.extract import environments as extract_env_module
    monkeypatch.setattr(
        extract_env_module, "extract_environments",
        lambda *a, **k: [
            {"id": 1, "title": "Staging", "slug": "staging", "host": ""},
            {"id": 2, "title": "Prod Cluster", "slug": None, "host": "https://prod"},
        ],
    )

    mappings = SimpleNamespace(environments={})
    stats = SimpleNamespace(add_entity=lambda *a, **k: None, add_reused=lambda *a, **k: None)
    env_module.migrate_environments(
        SimpleNamespace(client=None), SimpleNamespace(client=None),
        "SRC", "TGT", mappings, stats,
    )

    assert "host" not in sent[0], "an empty host must not be sent at all"
    assert sent[1]["host"] == "https://prod", "a real host must still be sent"
    assert sent[1]["slug"] == "prod-cluster", "a missing slug is derived from the title"


# --------------------------------------------------------------------------
# Timestamps: an offset must be converted, not discarded
# --------------------------------------------------------------------------

def test_format_datetime_converts_offsets_to_utc():
    """
    Qase reads a naive timestamp as UTC, so dropping "+01:00" moved every
    timestamp by an hour: a run started 07:43 in Oslo arrived as 08:43.
    """
    from migration.utils import format_datetime

    expected = "2026-02-09 07:43:25"
    assert format_datetime("2026-02-09T08:43:25+01:00") == expected
    assert format_datetime("2026-02-09T07:43:25+00:00") == expected
    assert format_datetime("2026-02-09T07:43:25Z") == expected
    assert format_datetime("2026-02-09T03:43:25-04:00") == expected
    # already naive: taken as written
    assert format_datetime("2026-02-09 07:43:25") == expected
    assert format_datetime(None) is None


# --------------------------------------------------------------------------
# Result statuses
# --------------------------------------------------------------------------

def test_statuses_the_api_accepts_are_not_downgraded():
    """retest and in_progress are valid; both used to be turned into blocked."""
    from migration.create.results import _map_v2_run_execution_status

    for status in ("passed", "failed", "blocked", "skipped", "invalid", "untested",
                   "retest", "in_progress"):
        assert _map_v2_run_execution_status(status) == status
    # the API rejects a space, so normalise it
    assert _map_v2_run_execution_status("in progress") == "in_progress"
    # A custom status is passed through with the spelling the source used: a
    # workspace whose status is "passed-with-comment" does not recognise
    # "passed_with_comment", which is what normalising before sending produced.
    assert _map_v2_run_execution_status("passed-with-comment") == "passed-with-comment"
    assert _map_v2_run_execution_status("Passed with comment") == "Passed with comment"
    from migration.create.results import status_fallback_for, set_status_overrides

    assert status_fallback_for("Passed with comment") == "skipped"
    set_status_overrides({"Passed with comment": "passed"})
    try:
        # with a mapping configured, that is where it goes, both on the way out
        # and in the fallback
        assert _map_v2_run_execution_status("Passed with comment") == "passed"
        assert status_fallback_for("passed-with-comment") == "passed"
    finally:
        set_status_overrides({})


def test_custom_status_map_from_config():
    """results.status_map decides where a custom source status lands."""
    from migration.create.results import set_status_overrides, _resolve_result_status_string

    set_status_overrides({"Passed with comment": "passed", "Needs retest": "retest"})
    try:
        assert _resolve_result_status_string({"status": "Passed with comment"}) == "passed"
        assert _resolve_result_status_string({"status": "needs retest"}) == "retest"
        # unmapped falls back, and the fallback is reported elsewhere
        assert _resolve_result_status_string({"status": "Something else"}) == "skipped"
        # a mapped name wins over the numeric status id
        assert _resolve_result_status_string(
            {"status": "Passed with comment", "status_id": 3}
        ) == "passed"
    finally:
        set_status_overrides({})


# --------------------------------------------------------------------------
# Runs: environment and tags were silently dropped
# --------------------------------------------------------------------------

def test_run_payload_carries_environment_and_tags(monkeypatch):
    from migration.create import runs as runs_module

    sent = []

    class _FakeRunsApi:
        def __init__(self, _client):
            pass

        def create_run(self, code=None, run_create=None):
            sent.append(run_create.to_dict())
            return SimpleNamespace(status=True, result=SimpleNamespace(id=55))

    monkeypatch.setattr(runs_module, "RunsApi", _FakeRunsApi)
    monkeypatch.setattr(runs_module, "extract_run_cases", lambda *a, **k: [])
    monkeypatch.setattr(runs_module, "fetch_run_detail_json", lambda *a, **k: {})
    # imported inside migrate_runs, so patch it at its source module
    from migration.extract import milestones as milestones_module
    monkeypatch.setattr(milestones_module, "extract_milestones", lambda *a, **k: [])

    source_runs = [{
        "id": 7,
        "title": "Systemtest Knowit",
        "environment": {"slug": "systemtest", "title": "Systemtest"},
        "tags": ["systemtest", {"title": "nightly"}],
    }]
    mappings = SimpleNamespace(
        runs={}, users={}, milestones={}, get_user_id=lambda _u: 1, trace=None,
        default_user_id=1,
    )
    stats = SimpleNamespace(
        add_entity=lambda *a, **k: None,
        add_error=lambda *a, **k: None,
        add_reused=lambda *a, **k: None,
    )

    runs_module.migrate_runs(
        SimpleNamespace(client=None), SimpleNamespace(client=None),
        "SRC", "TGT", {}, {}, {}, {}, {}, mappings, stats,
        source_runs_precached=source_runs,
        environment_mapping={"slug:systemtest": 9, "title:systemtest": 9},
    )

    assert sent, "a run should have been created"
    assert sent[0].get("environment_id") == 9, "the run's environment must be sent"
    assert sorted(sent[0].get("tags") or []) == ["nightly", "systemtest"], (
        "tags, including object-shaped ones, must be sent"
    )


def test_result_title_uses_the_case_title_not_a_placeholder():
    """
    The v1 results API returns no title for a result, so every migrated result
    was titled "Automated Test <id>" even when it was linked to the right case.
    The case title fetched during enrichment is now used instead.
    """
    from migration.create.results import _resolve_result_display_title

    # with the case title present, that is what the result is called
    assert _resolve_result_display_title(
        {"case_id": 608, "case_title": "Forvaltning FK_72_6"}, 608
    ) == "Forvaltning FK_72_6"

    # with no case at all, the placeholder is still the honest answer
    assert _resolve_result_display_title({"id": 9}, None) == "Automated Test 9"

    # a title on the result itself still wins
    assert _resolve_result_display_title(
        {"title": "from the result", "case_title": "from the case"}, 1
    ) == "from the result"


def test_step_attachments_do_not_become_stringified_objects():
    """
    Case step attachments arrive as objects as well as hashes. Stringifying an
    object produced hashes like "{'size': 455, 'mime': ...}", which then failed
    to download and were reported as missing attachments, while the real file
    was never collected.
    """
    from migration.extract.attachments import _ingest_attachment_like_items

    real = "a" * 32
    hashes, urls = set(), {}
    _ingest_attachment_like_items(
        [
            {"hash": real, "size": 455, "mime": "image/png"},
            real.replace("a", "b"),
            {"size": 123},  # nothing usable, must be ignored rather than stringified
        ],
        hashes,
        urls,
    )

    assert real in hashes
    assert "b" * 32 in hashes
    assert not any("size" in h or "{" in h for h in hashes), (
        f"an attachment object must never be used as a hash: {hashes}"
    )
    assert len(hashes) == 2


def test_unmatched_results_split_mapping_problems_from_deleted_cases(caplog):
    """
    A result naming a case the source still has is our bug. One naming a case
    the source no longer has is the documented unlinked-results case. Reporting
    both the same way cries wolf, which it did on a verification run.
    """
    from migration.create import results as R

    R.reset_unmatched_result_counters()
    R._UNMATCHED_WITH_CASE_ID.extend([5, 801])  # 5 still exists, 801 was deleted
    errors, warnings = [], []
    stats = SimpleNamespace(add_error=lambda entity, msg: errors.append(msg))

    with caplog.at_level(logging.WARNING, logger="migration.create.results"):
        R.report_unmatched_results("ECSE", stats, source_case_ids={5, 7, 9})

    joined = " ".join(r.getMessage() for r in caplog.records)
    assert errors, "a case that still exists must be reported as an error"
    assert "mapping problem" in errors[0]
    assert "5" in errors[0] and "801" not in errors[0]
    assert "no longer exist in the source" in joined
    assert "unlinked-results" in joined


def test_result_times_are_sent_and_clamped_to_the_run():
    """
    Qase shows a run's case status from the most recent result, so a retried
    case displayed the wrong attempt while results carried no times. The API
    also rejects a result dated before its run, so times outside the window are
    left off rather than sent and refused.
    """
    from migration.create.results import _result_epoch_seconds, _source_to_result_create_v2

    assert _result_epoch_seconds({"end_time": "2026-02-09T07:30:00+00:00"}) == 1770622200.0
    assert _result_epoch_seconds({}) is None

    mappings = SimpleNamespace(
        target_workspace_hash=None, default_user_id=1, get_user_id=lambda _u: 1,
        user_uuid_mapping={},
    )
    inside = {"case_id": 5, "status": "passed", "end_time": "2026-02-09T07:30:00+00:00",
              "time_spent_ms": 2000, "title": "t"}
    run_start = 1770620400.0  # 07:00, before the result

    rc = _source_to_result_create_v2(inside, 5, mappings, {}, {}, run_start_epoch=run_start)
    assert rc.execution.end_time == 1770622200.0
    assert rc.execution.start_time == 1770622200.0 - 2.0, "start is end minus the duration"

    # a result older than its run would be refused, so no times are sent
    before = dict(inside, end_time="2026-02-09T06:00:00+00:00")
    rc2 = _source_to_result_create_v2(before, 5, mappings, {}, {}, run_start_epoch=run_start)
    assert rc2.execution.start_time is None and rc2.execution.end_time is None


# --------------------------------------------------------------------------
# Private attachments (Nov 2026)
#
# In a workspace with private attachments every file link the API returns is
# signed: /v1/attachments/api/{workspace}/{hash}/{file}?exp=&sig=, valid for an
# hour, redirecting to storage. Attachment objects no longer carry a hash.
# --------------------------------------------------------------------------

_WS = "b" * 40
_SRC = "1" * 40
_SIGNED = (
    f"https://app-eu.qase.io/v1/attachments/api/{_WS}/{_SRC}/my%20shot.png"
    "?exp=1795464959&sig=abc123"
)


def test_signed_link_yields_the_file_hash_not_the_workspace():
    from migration.transform.attachments import attachment_hash_from_url

    assert attachment_hash_from_url(_SIGNED) == _SRC
    assert attachment_hash_from_url(
        f"https://files-eu.qase.io/public/team/{_WS}/attachment/{_SRC}/a.png"
    ) == _SRC
    uuid = "12345678-1234-1234-1234-1234567890ab"
    assert attachment_hash_from_url(f"https://x.qase.io/attachments/{uuid}/v.mp4") == uuid.replace("-", "")
    assert attachment_hash_from_url("https://placehold.co/600x400.png") is None
    assert attachment_hash_from_url(None) is None


def test_attachments_given_as_a_positional_object_become_a_list():
    """Qase returns a step list with a gap as {"1": {...}}; the SDK rejects it."""
    from migration.transform.attachments import as_attachment_list

    item = {"url": _SIGNED, "filename": "my shot.png"}
    assert as_attachment_list({"1": item}) == [item]
    assert as_attachment_list({"2": "b", "1": "a"}) == ["a", "b"]
    assert as_attachment_list([item]) == [item]
    assert as_attachment_list(item) == [item]
    assert as_attachment_list(None) == []


def test_case_attachments_without_a_hash_are_collected_from_their_url():
    from migration.extract.attachments import _ingest_attachment_like_items

    hashes, urls = set(), {}
    _ingest_attachment_like_items(
        {"1": {"size": 10, "mime": "image/png", "filename": "my shot.png", "url": _SIGNED}},
        hashes,
        urls,
    )
    assert hashes == {_SRC}
    assert urls == {_SRC: _SIGNED}


def test_signed_links_in_text_are_found():
    from migration.transform.attachments import (
        extract_attachment_hashes_from_text,
        extract_attachment_urls_from_text,
    )

    text = f"before ![shot]({_SIGNED}) and [log](https://placehold.co/x.txt)"
    assert extract_attachment_hashes_from_text(text) == {_SRC}
    assert extract_attachment_urls_from_text(text) == {_SRC: _SIGNED}


def test_text_links_point_at_the_target_copy():
    from migration.transform.attachments import replace_attachment_hashes_in_text

    tgt = "2" * 40
    target_url = f"https://files-eu.qase.io/public/team/{'c' * 40}/attachment/{tgt}/my%20shot.png"
    text = f"see ![shot]({_SIGNED}) and ![other](https://placehold.co/600.png)"

    out = replace_attachment_hashes_in_text(text, {_SRC: tgt}, None, {tgt: target_url})
    assert out == f"see ![shot]({target_url}) and ![other](https://placehold.co/600.png)"

    # Without a recorded target link the hash and workspace are swapped and the
    # source's signature is dropped.
    out = replace_attachment_hashes_in_text(text, {_SRC: tgt}, "d" * 40)
    assert f"/attachments/api/{'d' * 40}/{tgt}/my%20shot.png)" in out
    assert "sig=" not in out

    # Old public links keep working as before.
    old = f"![a](https://files.qase.io/public/team/{_WS}/attachment/{_SRC}/a.png)"
    assert replace_attachment_hashes_in_text(old, {_SRC: tgt}, "e" * 40) == (
        f"![a](https://files.qase.io/public/team/{'e' * 40}/attachment/{tgt}/a.png)"
    )


def test_result_steps_with_positional_attachments_map():
    from migration.create.results import _map_attachment_hashes

    tgt = "3" * 40
    assert _map_attachment_hashes({"1": {"url": _SIGNED}}, {_SRC: tgt}) == [tgt]


def test_upload_records_the_target_link():
    from migration.create.attachments import _parse_hashes_from_upload_json, _record_target_urls

    tgt = "4" * 40
    url = f"https://app-eu.qase.io/v1/attachments/api/{_WS}/{tgt}/a.png?exp=1&sig=x"
    payload = {"status": True, "result": [{"hash": tgt, "url": url, "filename": "a.png"}]}
    mappings = MigrationMappings()
    _record_target_urls(mappings, payload)
    assert _parse_hashes_from_upload_json(payload, 1) == [tgt]
    assert mappings.attachment_urls == {tgt: url}
    assert workspace_mappings_round_trip(mappings).attachment_urls == {tgt: url}


def workspace_mappings_round_trip(mappings):
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "m.json")
        mappings.save_to_file(path)
        loaded = MigrationMappings()
        loaded.load_from_file(path)
        return loaded


def test_signed_link_expiry():
    from migration.create.attachments import signed_url_expired

    now = 1_800_000_000
    assert signed_url_expired(f"https://x/a.png?exp={now - 1}&sig=s", now=now)
    assert signed_url_expired(f"https://x/a.png?exp={now + 60}&sig=s", now=now), "inside the margin"
    assert not signed_url_expired(f"https://x/a.png?exp={now + 3600}&sig=s", now=now)
    assert not signed_url_expired("https://x/a.png", now=now)


class _FileServer(BaseHTTPRequestHandler):
    """/signed needs a Token and redirects to /storage; /login is a sign-in page."""

    seen = []

    def do_GET(self):
        token = self.headers.get("Token")
        type(self).seen.append((self.path, token))
        if self.path.startswith("/signed"):
            if not token:
                return self._send(403, b"no")
            return self._send(302, b"", {"Location": "/storage/a.png"})
        if self.path.startswith("/storage"):
            return self._send(200, b"PNGDATA", {"Content-Type": "image/png"})
        if self.path.startswith("/public"):
            return self._send(302, b"", {"Location": "/login"})
        if self.path.startswith("/login"):
            return self._send(200, b"<html>sign in</html>", {"Content-Type": "text/html"})
        return self._send(404, b"")

    def _send(self, status, body, headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def file_server():
    httpd = HTTPServer(("127.0.0.1", 0), _FileServer)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    _FileServer.seen = []
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_token_is_never_sent_along_a_redirect(file_server):
    from migration.create.attachments import fetch_file_url

    source = SimpleNamespace(host="127.0.0.1", api_token="secret-token")
    content, reason = fetch_file_url(f"{file_server}/signed/a.png", source)
    assert content == b"PNGDATA", reason
    storage_hits = [tok for path, tok in _FileServer.seen if path.startswith("/storage")]
    assert storage_hits == [None], "the storage request must not carry the API token"


def test_token_is_never_sent_to_a_host_outside_the_source(file_server):
    from migration.create.attachments import fetch_file_url

    source = SimpleNamespace(host="qase.io", api_token="secret-token")
    content, reason = fetch_file_url(f"{file_server}/signed/a.png", source)
    assert content is None and "403" in reason
    assert all(tok is None for _path, tok in _FileServer.seen)


def test_a_sign_in_page_is_not_taken_for_the_file(file_server):
    from migration.create.attachments import fetch_file_url

    source = SimpleNamespace(host="127.0.0.1", api_token="secret-token")
    content, reason = fetch_file_url(f"{file_server}/public/a.png", source)
    assert content is None and "sign-in" in reason


def test_expired_link_falls_back_to_a_fresh_one(monkeypatch):
    from migration.create import attachments as att

    fetched = []
    monkeypatch.setattr(att, "fetch_file_url", lambda url, svc, timeout=60: (fetched.append(url) or b"DATA", None))
    monkeypatch.setattr(
        att, "_get_attachment_record",
        lambda svc, h, lim=None: ({"filename": "a.png", "url": "https://app-eu.qase.io/fresh?exp=9999999999"}, None),
    )
    expired = "https://app-eu.qase.io/v1/attachments/api/w/h/a.png?exp=1&sig=s"
    content, name = att.download_attachment(None, _SRC, expired, SimpleNamespace(host="eu.qase.io"))
    assert content == b"DATA" and name == "a.png"
    assert fetched == ["https://app-eu.qase.io/fresh?exp=9999999999"], "the expired link is not even tried"


def test_shared_steps_carry_their_files_data_and_target_links(monkeypatch):
    """Shared steps kept source links (dead within the hour) and lost files and data."""
    from migration.create import shared_steps as ss
    from migration.extract import shared_steps as extract_ss

    tgt_doc, tgt_img = "5" * 40, "6" * 40
    target_url = f"https://attachments.qase.io/public/team/{'c' * 40}/attachment/{tgt_img}/purple.png"
    monkeypatch.setattr(extract_ss, "extract_shared_steps", lambda svc, code: [{
        "hash": "s1", "title": "Shared",
        "steps": [{
            "action": f"Act ![purple]({_SIGNED})",
            "expected_result": "ok",
            "data": f"Data ![purple]({_SIGNED})",
            "attachments": [{"url": _SIGNED.replace(_SRC, '7' * 40)}],
        }],
    }])
    sent = []

    class FakeApi:
        def __init__(self, client):
            pass

        def create_shared_step(self, code, shared_step_create):
            sent.append(shared_step_create)
            return SimpleNamespace(status=True, result=SimpleNamespace(hash="t1"))

    monkeypatch.setattr(ss, "SharedStepsApi", FakeApi)
    mappings = MigrationMappings()
    mappings.attachments = {"P": {_SRC: tgt_img, "7" * 40: tgt_doc}}
    mappings.attachment_urls = {tgt_img: target_url}

    assert ss.migrate_shared_steps(None, SimpleNamespace(client=None), "P", "P", mappings, MigrationStats()) == {"s1": "t1"}
    step = sent[0].steps[0]
    assert step.action == f"Act ![purple]({target_url})"
    assert step.data == f"Data ![purple]({target_url})"
    assert step.attachments == [tgt_doc]


def test_steps_built_from_the_case_do_not_copy_its_files():
    from migration.create.results import _merge_result_steps_with_case_steps

    case_steps = [{"action": "a", "attachments": [{"hash": "h1"}]}]
    # a result without steps gets none, not the case's steps with a made-up status
    assert _merge_result_steps_with_case_steps([], case_steps, parent_status_id=2) == []
    merged = _merge_result_steps_with_case_steps([{"status": 1}], case_steps)
    assert "attachments" not in merged[0]
    kept = _merge_result_steps_with_case_steps([{"status": 1, "attachments": ["r1"]}], case_steps)
    assert kept[0]["attachments"] == ["r1"], "the result's own step files stay"


# --------------------------------------------------------------------------
# Runs: the 1,024 combination cap, refused runs and resume
# --------------------------------------------------------------------------

_CAP_BODY = (
    '{"status":false,"errorMessage":"Too many run case combinations, the maximum '
    'allowed is 1024. Try to reduce number of case parameters."}'
)


def _runs_harness(monkeypatch, create, run_cases=None, mappings=None, case_mapping=None):
    """Patch migrate_runs' collaborators; ``create(payload)`` returns an id or raises."""
    from migration.create import runs as runs_module

    sent = []

    class _FakeRunsApi:
        def __init__(self, _client):
            pass

        def create_run(self, code=None, run_create=None):
            payload = run_create.to_dict()
            sent.append(payload)
            return SimpleNamespace(status=True, result=SimpleNamespace(id=create(payload)))

    monkeypatch.setattr(runs_module, "RunsApi", _FakeRunsApi)
    monkeypatch.setattr(runs_module.time, "sleep", lambda *_a: None)
    monkeypatch.setattr(
        runs_module, "extract_run_cases",
        run_cases or (lambda _svc, _code, _run_id, _cm: [10, 11]),
    )
    monkeypatch.setattr(runs_module, "fetch_run_detail_json", lambda *a, **k: {})
    from migration.extract import milestones as milestones_module
    monkeypatch.setattr(milestones_module, "extract_milestones", lambda *a, **k: [])

    calls = {"entity": [], "error": []}
    stats = SimpleNamespace(
        add_entity=lambda *a, **k: calls["entity"].append(a),
        add_error=lambda *a, **k: calls["error"].append(a),
        add_reused=lambda *a, **k: None,
    )
    mappings = mappings or SimpleNamespace(
        runs={}, users={}, milestones={}, get_user_id=lambda _u: 1, trace=None,
        default_user_id=1,
    )

    def run(source_runs):
        return runs_module.migrate_runs(
            SimpleNamespace(client=None), SimpleNamespace(client=None),
            "SRC", "TGT", case_mapping or {}, {}, {}, {}, {}, mappings, stats,
            source_runs_precached=source_runs,
        )

    return run, sent, calls, mappings


def test_run_over_the_combination_cap_is_created_without_its_case_list(monkeypatch, caplog):
    """
    Qase refuses a run whose case list holds a case with more than 1,024
    parameter combinations. The run is then created without a case list, so
    the results add their own rows, instead of the whole runs step stopping.
    """
    from qase.api_client_v1.exceptions import ApiException

    def create(payload):
        if payload.get("cases"):
            raise ApiException(status=400, reason="Bad Request", body=_CAP_BODY)
        return 501

    run, sent, calls, mappings = _runs_harness(monkeypatch, create)
    with caplog.at_level(logging.WARNING):
        mapping = run([{
            "id": 1, "title": "Nightly",
            "start_time": "2026-12-01T10:00:00+00:00", "end_time": "2026-12-01T11:00:00+00:00",
        }])

    assert mapping == {1: 501}
    assert [bool(p.get("cases")) for p in sent] == [True, False], (
        "first with the case list, then without it"
    )
    assert sent[0].get("end_time") and not sent[1].get("end_time"), (
        "an empty run created with an end time is finished at once and keeps 'passed'"
    )
    assert sent[1].get("start_time"), "the start time still goes"
    assert mappings.runs["SRC"] == {1: 501}
    assert calls["entity"] == [("runs", 1, 1)]
    assert not calls["error"], "a run created by the fallback is not an error"
    assert any("1,024" in r.getMessage() and "Nightly" in r.getMessage() for r in caplog.records)
    assert not any(r.levelno >= logging.ERROR for r in caplog.records), (
        "no error lines for a run that was created in the end"
    )


def test_a_refused_run_no_longer_stops_the_runs_step(monkeypatch, caplog):
    """
    Runs without a milestone went through a retry helper that re-raised any 4xx,
    which ended the runs step, lost the runs made so far and skipped results.
    Now the refused run is reported by its source ID and the others go on.
    """
    from qase.api_client_v1.exceptions import ApiException

    def create(payload):
        if payload["title"] == "Broken":
            raise ApiException(status=400, reason="Bad Request", body='{"errorMessage":"Nope"}')
        return {"First": 601, "Third": 603}[payload["title"]]

    run, sent, calls, mappings = _runs_harness(monkeypatch, create)
    with caplog.at_level(logging.ERROR):
        mapping = run([
            {"id": 1, "title": "First"}, {"id": 2, "title": "Broken"}, {"id": 3, "title": "Third"},
        ])

    assert mapping == {1: 601, 3: 603}
    assert mappings.runs["SRC"] == {1: 601, 3: 603}
    assert len(sent) == 3, "a deterministic 400 is not retried"
    assert calls["entity"] == [("runs", 3, 2)], "the report shows the shortfall"
    assert calls["error"] and "Run 2 'Broken'" in calls["error"][0][1]
    assert any("Run 2 'Broken' was not created (HTTP 400)" in r.getMessage() for r in caplog.records)


def test_runs_made_before_an_unexpected_error_are_kept(monkeypatch):
    """Each run is saved as it is made, and the runs count is recorded on the way out."""
    def run_cases(_svc, _code, run_id, _cm):
        if run_id == 2:
            raise RuntimeError("source went away")
        return [10]

    run, sent, calls, mappings = _runs_harness(
        monkeypatch, lambda payload: 700 + len(payload["title"]), run_cases=run_cases,
    )
    with pytest.raises(RuntimeError):
        run([{"id": 1, "title": "A"}, {"id": 2, "title": "BB"}, {"id": 3, "title": "CCC"}])

    assert mappings.runs["SRC"] == {1: 701}
    assert calls["entity"] == [("runs", 3, 1)]


def test_resume_recognises_runs_saved_in_mappings_json(monkeypatch, tmp_path):
    """
    JSON turns the source run IDs into strings, and the runs step compared them
    with ints, so a resumed run created every run again. Keys are ints on load.
    """
    from migration.utils import MigrationMappings

    saved = MigrationMappings()
    saved.runs = {"SRC": {5: 50, 6: 60}}
    path = tmp_path / "mappings.json"
    saved.save_to_file(str(path))
    loaded = MigrationMappings()
    loaded.load_from_file(str(path))
    assert loaded.runs == {"SRC": {5: 50, 6: 60}}

    loaded.trace = None
    loaded.get_user_id = lambda _u: 1
    run, sent, calls, mappings = _runs_harness(
        monkeypatch, lambda payload: 70, mappings=loaded,
    )
    mapping = run([{"id": 5, "title": "Old"}, {"id": 6, "title": "Old too"}, {"id": 7, "title": "New"}])

    assert [p["title"] for p in sent] == ["New"], "only the run not made before is created"
    assert mapping == {5: 50, 6: 60, 7: 70}


def test_project_code_with_a_digit_is_accepted():
    """The SDK rejects codes like B2B, but Qase accepts them; the script must too."""
    from migration.create.projects import _project_create_payload

    body = _project_create_payload({"title": "Business to business", "code": "B2B"})
    assert body.to_dict()["code"] == "B2B"
    assert body.to_dict()["title"] == "Business to business"
    # anything else wrong is still caught
    with pytest.raises(Exception):
        _project_create_payload({"title": None, "code": "B2B"})
    with pytest.raises(Exception):
        _project_create_payload({"title": "Bad", "code": "B-2"})


def test_cases_with_parameters_are_left_out_of_the_run_case_list(monkeypatch, caplog):
    """
    A result cannot say which parameter combination it was for, so in a run
    created with a case list it landed on an extra row and every combination
    row stayed untested. Cases with parameters are left out of the list and get
    one row from their results; the end time is left for completion to set.
    """
    mappings = SimpleNamespace(
        runs={}, users={}, milestones={}, get_user_id=lambda _u: 1, trace=None,
        default_user_id=1, parameterised_case_ids={"SRC": {2, 3}},
    )
    run_cases = {10: [101, 102, 103], 11: [102, 103], 12: [101]}
    run, sent, calls, _ = _runs_harness(
        monkeypatch, lambda payload: 900 + len(sent),
        run_cases=lambda _svc, _code, run_id, _cm: list(run_cases[run_id]),
        mappings=mappings, case_mapping={1: 101, 2: 102, 3: 103},
    )
    times = {"start_time": "2026-12-01T10:00:00+00:00", "end_time": "2026-12-01T11:00:00+00:00"}
    with caplog.at_level(logging.WARNING):
        run([
            {"id": 10, "title": "Mixed", **times},
            {"id": 11, "title": "Only parameterised", **times},
            {"id": 12, "title": "Plain only", **times},
        ])

    mixed, only_params, plain = sent
    assert mixed["cases"] == [101], "plain cases keep their rows, untested ones included"
    assert "end_time" not in mixed and mixed.get("start_time")
    assert "cases" not in only_params and "end_time" not in only_params
    assert plain["cases"] == [101] and plain.get("end_time"), "runs without parameters are unchanged"
    assert any("2 run(s) contain cases with parameters" in r.getMessage() for r in caplog.records)


def test_case_has_parameters_reads_both_api_shapes():
    from migration.create.cases import case_has_parameters

    assert case_has_parameters({"parameters": [{"type": "single"}], "params": {}})
    assert case_has_parameters({"params": {"Browser": ["Chrome"]}})
    assert not case_has_parameters({"parameters": [], "params": []})
    assert not case_has_parameters({})



def test_step_statuses_are_never_made_up():
    """
    Untested steps were sent as "passed", and a result without steps got the
    case's steps marked "passed". Now an untested step is left out, and a
    parent step without a status takes its children's worst status.
    """
    from migration.create.results import _build_v2_step, _map_step_status_v2

    assert _map_step_status_v2(None) is None
    assert _map_step_status_v2("untested") is None
    assert _map_step_status_v2(0) is None
    assert _map_step_status_v2(2).value == "failed"
    assert _map_step_status_v2("Blocked").value == "blocked"

    assert _build_v2_step({"action": "Open", "status": None}, {}, None) is None
    passed = _build_v2_step({"action": "Open", "status": 1}, {}, None)
    assert passed.execution.status.value == "passed"
    parent = _build_v2_step(
        {"action": "Shared", "status": None,
         "steps": [{"action": "a", "status": 1}, {"action": "b", "status": 2}, {"action": "c"}]},
        {}, None,
    )
    assert parent.execution.status.value == "failed"
    assert [c["data"]["action"] for c in parent.steps] == ["a", "b"], "the untested child is left out"


def test_case_combination_count_matches_how_qase_counts():
    """A group counts once (its rows); the rest multiply."""
    from migration.create.cases import case_combination_count

    single = {"type": "single", "item": {"title": "A", "values": ["1", "2", "3"]}}
    group = {"type": "group", "items": [{"title": "D", "values": ["d1", "d2", "d3", "d4"]},
                                        {"title": "O", "values": ["o1", "o2", "o3", "o4"]}]}
    shared = {"shared_id": "x", "type": "single", "item": {"title": "R", "values": [str(i) for i in range(8)]}}
    assert case_combination_count({"parameters": [single]}) == 3
    assert case_combination_count({"parameters": [group, shared, single]}) == 4 * 8 * 3
    assert case_combination_count({"params": {"A": ["1", "2"], "B": ["x", "y", "z"]}}) == 6
    assert case_combination_count({"parameters": [{"weird": True}]}) is None


def test_untested_case_with_parameters_keeps_its_rows(monkeypatch):
    """
    A case with parameters but no result in the run stays in the case list,
    so its untested combination rows appear as in the source. One with results,
    or over Qase's limit, is left out.
    """
    from migration.create import runs as runs_module

    has_results = {2: False, 3: True, 4: False}
    monkeypatch.setattr(
        runs_module, "_case_has_results_in_run",
        lambda _svc, _code, _run, case_id: has_results[case_id],
    )
    mappings = SimpleNamespace(
        runs={}, users={}, milestones={}, get_user_id=lambda _u: 1, trace=None,
        default_user_id=1, parameterised_case_ids={"SRC": {2, 3, 4}},
        case_combinations={"SRC": {2: 6, 3: 6, 4: 2000}},
    )
    run, sent, calls, _ = _runs_harness(
        monkeypatch, lambda payload: 77,
        run_cases=lambda *_a: [101, 102, 103, 104],
        mappings=mappings, case_mapping={1: 101, 2: 102, 3: 103, 4: 104},
    )
    run([{"id": 10, "title": "Mixed", "end_time": "2026-12-01T11:00:00+00:00"}])
    assert sent[0]["cases"] == [101, 102], (
        "plain case and untested case 2 stay; case 3 has results, case 4 is over the limit"
    )
    assert "end_time" not in sent[0]
    assert mappings.param_cases_left_out == {"SRC": {"10": [3, 4]}}, (
        "the results step needs to know which cases to give one row per result"
    )


def test_runs_whose_status_changed_are_named(monkeypatch, caplog):
    from migration.create import runs as runs_module

    monkeypatch.setattr(runs_module, "_raw_client_for", lambda _svc: object())
    monkeypatch.setattr(runs_module, "_list_runs_raw", lambda _raw, _code: {
        501: {"status_text": "passed", "stats": {"total": 2}},
        502: {"status_text": "failed", "stats": {"total": 3}},
        503: {"status_text": "in_progress", "stats": {"total": 1}},
    })
    source_runs = [
        {"id": 1, "title": "Big", "status_text": "failed", "stats": {"total": 1001}},
        {"id": 2, "title": "Same", "status_text": "failed", "stats": {"total": 3}},
        {"id": 3, "title": "Slow", "status_text": "failed", "stats": {"total": 9}},
    ]
    mappings = SimpleNamespace(_runs_to_complete={"SRC": {501: {}, 502: {}, 503: {}}})
    with caplog.at_level(logging.WARNING):
        runs_module.report_run_status_changes(
            SimpleNamespace(client=None), "SRC", "TGT", source_runs,
            {1: 501, 2: 502, 3: 503}, mappings, wait_seconds=0,
        )
    messages = [r.getMessage() for r in caplog.records]
    assert any("Run 1 'Big': failed in the source, passed in the target (1001 rows in the source, 2" in m
               for m in messages)
    assert not any("'Same'" in m for m in messages)
    assert any("1 run(s) show a different status" in m for m in messages)
    assert any("still being completed" in m and "503" in m for m in messages), (
        "a run Qase has not finished completing is named as not compared"
    )



def test_each_result_of_a_left_out_case_gets_its_own_row():
    """
    Qase tells rows apart by parameter values, and the API does not return a
    result's real combination. Each result of a case left out of the case list
    gets a "Source result: N" label, numbered in the order they ran.
    """
    from migration.create.results import label_results_of_left_out_cases, _extract_v2_params_from_result

    results = [
        {"hash": "c", "case_id": 1, "end_time": "2026-12-17T15:47:21+00:00"},
        {"hash": "a", "case_id": 1, "end_time": "2026-12-17T15:47:19+00:00"},
        {"hash": "b", "case_id": 1, "end_time": "2026-12-17T15:47:19+00:00"},
        {"hash": "x", "case_id": 2, "end_time": "2026-12-17T15:47:20+00:00"},
        {"hash": "y", "case_id": 9, "end_time": "2026-12-17T15:47:20+00:00"},
    ]
    assert label_results_of_left_out_cases(results, ["1", 2]) == 4
    labels = {r["hash"]: (r.get("params") or {}).get("Source result") for r in results}
    assert labels == {"a": "1", "b": "2", "c": "3", "x": "1", "y": None}, (
        "numbered per case by time then hash; a case that was not left out is untouched"
    )
    params, groups = _extract_v2_params_from_result(results[1])
    assert params == {"Source result": "1"} and not groups
    assert label_results_of_left_out_cases(results, None) == 0


def test_left_out_cases_survive_a_resume(tmp_path):
    from migration.utils import MigrationMappings

    saved = MigrationMappings()
    saved.param_cases_left_out = {"SRC": {"10": [3, 4]}}
    saved.save_to_file(str(tmp_path / "m.json"))
    loaded = MigrationMappings()
    loaded.load_from_file(str(tmp_path / "m.json"))
    assert loaded.param_cases_left_out == {"SRC": {"10": [3, 4]}}



def test_labelled_result_sends_empty_param_groups():
    """
    For a case with a parameter group, Qase refuses a result whose params lack
    the group's parameters unless param_groups is given; an empty list passes.
    """
    from migration.create.results import _source_to_result_create_v2, SOURCE_RESULT_PARAM
    import inspect

    src = inspect.getsource(_source_to_result_create_v2)
    assert 'kwargs["param_groups"] = []' in src and "SOURCE_RESULT_PARAM" in src
    from qase.api_client_v2.models.result_create import ResultCreate
    body = ResultCreate(title="t", execution={"status": "passed"},
                        params={SOURCE_RESULT_PARAM: "1"}, param_groups=[]).to_dict()
    assert body["param_groups"] == [], "the empty list must reach the API, not be dropped"
