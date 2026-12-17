"""
Create runs in target Qase workspace.
"""
import logging
import time
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING
from qase.api_client_v1.api.runs_api import RunsApi
from qase.api_client_v1.exceptions import ApiException
from qase.api_client_v1.models import RunCreate
from pydantic import ValidationError
from qase_service import QaseService
from migration import qase_http
from migration.utils import (
    MigrationMappings,
    MigrationStats,
    format_datetime,
    QaseRawApiClient,
    _retry_after_seconds,
)
from migration.extract.runs import extract_runs, extract_run_cases, fetch_run_detail_json
from migration.trace_log import summarize_source_run

if TYPE_CHECKING:
    from migration.progress import ProjectMigrationProgress

logger = logging.getLogger(__name__)


def _source_run_should_complete_after_results(run_dict: Dict[str, Any]) -> bool:
    """
    Queue complete_run after results migration when the source run was already finished.
    List and detail payloads differ; check booleans, timestamps, and string/enum shapes.
    """
    if not run_dict:
        return False
    if run_dict.get("is_completed") or run_dict.get("is_complete"):
        return True
    for k in (
        "end_time",
        "completed_at",
        "time_end",
        "finished_at",
        "closed_at",
        "complete_time",
    ):
        if run_dict.get(k):
            return True
    for key in ("state", "status", "run_status", "runStatus", "execution_state", "executionState"):
        raw = run_dict.get(key)
        if isinstance(raw, str):
            s = raw.strip().lower()
            if s in (
                "completed",
                "complete",
                "finished",
                "done",
                "closed",
                "aborted",
                "ended",
            ):
                return True
        elif isinstance(raw, dict):
            for nk in ("title", "name", "status", "slug", "value"):
                v = raw.get(nk)
                if isinstance(v, str) and v.strip().lower() in (
                    "completed",
                    "complete",
                    "finished",
                    "done",
                    "closed",
                    "aborted",
                    "ended",
                ):
                    return True
    return False


def _plan_target_case_ids(
    source_service: QaseService,
    project_code: str,
    source_plan_id: Any,
    case_mapping: Dict[int, int],
    cache: Dict[Any, set],
) -> set:
    """Target ids of the cases in a source plan (cached per plan)."""
    if source_plan_id not in cache:
        ids: set = set()
        try:
            from qase.api_client_v1.api.plans_api import PlansApi

            plan = PlansApi(source_service.client).get_plan(code=project_code, id=int(source_plan_id))
            for item in (getattr(plan.result, "cases", None) or []):
                target = case_mapping.get(getattr(item, "case_id", None))
                if target:
                    ids.add(target)
        except Exception as e:  # noqa: BLE001 - only used for a warning
            logger.debug("Could not read plan %s in %s: %s", source_plan_id, project_code, e)
        cache[source_plan_id] = ids
    return cache[source_plan_id]


# Qase refuses a run created with a case list when one case expands to more
# than 1,024 parameter combinations. A case can pass that limit after an old
# run was made, so the migration may meet it where the source never did.
_COMBINATION_CAP_MARKER = "too many run case combinations"


def _is_combination_cap_error(status: Optional[int], text: str) -> bool:
    return status == 400 and _COMBINATION_CAP_MARKER in (text or "").lower()


def _run_id_from_response(resp: Any) -> Optional[int]:
    if resp is None:
        return None
    result = getattr(resp, "result", None)
    if result is not None:
        if getattr(resp, "status", True) is False:
            return None
        return getattr(result, "id", None)
    return getattr(resp, "id", None)


def _sdk_create_run(
    runs_api_target: RunsApi,
    project_code_target: str,
    run_data_dict: Dict[str, Any],
    max_attempts: int = 7,
    base_delay: float = 1.5,
) -> Tuple[Optional[int], Optional[int], str]:
    """Create a run through the SDK. Retries 408/429/5xx; never raises."""
    for attempt in range(max_attempts):
        try:
            resp = runs_api_target.create_run(
                code=project_code_target, run_create=RunCreate(**run_data_dict)
            )
            run_id = _run_id_from_response(resp)
            return (run_id, 200, "") if run_id else (None, 200, "no run id in the response")
        except ValidationError as e:
            return None, None, f"invalid run data: {e}"
        except ApiException as e:
            status = getattr(e, "status", None)
            retriable = status in (408, 429) or (status is not None and status >= 500)
            if retriable and attempt < max_attempts - 1:
                time.sleep(_retry_after_seconds(e) or min(base_delay * (2 ** attempt), 60.0))
                continue
            return None, status, str(getattr(e, "body", None) or getattr(e, "reason", None) or e)
        except Exception as e:  # network errors surface as plain exceptions
            if attempt < max_attempts - 1:
                time.sleep(min(base_delay * (2 ** attempt), 60.0))
                continue
            return None, None, f"{type(e).__name__}: {e}"
    return None, None, "no response"


def _create_target_run(
    raw_api_client: Optional[QaseRawApiClient],
    runs_api_target: RunsApi,
    project_code_target: str,
    run_data_dict: Dict[str, Any],
) -> Tuple[Optional[int], Optional[int], str]:
    """Create one run. Returns (target_run_id, http_status, error_text); never raises."""
    # The raw client sends milestone_id reliably; the SDK path covers the rest.
    if raw_api_client and "milestone_id" in run_data_dict:
        return raw_api_client.create_run_detailed(project_code_target, run_data_dict)
    return _sdk_create_run(runs_api_target, project_code_target, run_data_dict)


# Qase refuses a run whose case list holds a case with more rows than this.
COMBINATION_CAP = 1024


def _case_has_results_in_run(
    source_service: QaseService, project_code: str, run_id: Any, case_id: int
) -> Optional[bool]:
    """Whether the source run holds any result for this case. None if it could not be read."""
    try:
        from qase.api_client_v1.api.results_api import ResultsApi
        resp = ResultsApi(source_service.client).get_results(
            code=project_code, run=str(run_id), case_id=str(case_id), limit=1
        )
        entities = getattr(getattr(resp, "result", None), "entities", None) or []
        return len(entities) > 0
    except Exception as e:  # a failed read leaves the case out, the safe side
        logger.debug("Could not check results of case %s in run %s: %s", case_id, run_id, e)
        return None


def _raw_client_for(service: QaseService) -> Optional[QaseRawApiClient]:
    try:
        configuration = service.client.configuration
        keys = configuration.api_key
        token = (keys.get('TokenAuth') or keys.get('Token') or keys.get('token')) if isinstance(keys, dict) else None
        base = configuration.host.rstrip('/')
        if not base.endswith('/v1'):
            base = f"{base}/v1"
        return QaseRawApiClient(base, token) if token else None
    except Exception:
        return None


def _list_runs_raw(raw: QaseRawApiClient, project_code: str) -> Dict[int, Dict[str, Any]]:
    out: Dict[int, Dict[str, Any]] = {}
    offset = 0
    while True:
        resp = qase_http.get(
            f"{raw.base_url}/run/{project_code}", headers=raw.headers,
            params={"limit": 100, "offset": offset}, timeout=60,
        )
        resp.raise_for_status()
        entities = (resp.json().get("result") or {}).get("entities") or []
        for run in entities:
            out[int(run["id"])] = run
        if len(entities) < 100:
            return out
        offset += 100


def report_run_status_changes(
    target_service: QaseService,
    project_code_source: str,
    project_code_target: str,
    source_runs: List[Dict[str, Any]],
    run_mapping: Dict[Any, Any],
    mappings: MigrationMappings,
    wait_seconds: float = 180.0,
    poll_seconds: float = 10.0,
) -> None:
    """
    Name every run whose status in the target differs from the source. With a
    case's parameter combinations sharing one row, a run can show passed in the
    target although a combination failed in the source; this makes each one
    visible. Qase completes runs in the background, so the comparison waits for
    the runs queued for completion, up to ``wait_seconds``.
    """
    if not run_mapping or not source_runs:
        return
    raw = _raw_client_for(target_service)
    if raw is None:
        logger.warning("%s: run statuses were not compared (no target API client)", project_code_source)
        return
    queued = {
        int(k) for k in (getattr(mappings, "_runs_to_complete", {}) or {}).get(project_code_source, {})
    }
    deadline = time.monotonic() + wait_seconds
    pending: List[int] = []
    while True:
        target_runs = _list_runs_raw(raw, project_code_target)
        pending = [
            tid for tid in queued
            if str((target_runs.get(tid) or {}).get("status_text") or "").lower() in ("", "in_progress", "active")
        ]
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(poll_seconds)

    by_source_id = {}
    for run in source_runs:
        try:
            by_source_id[int(run.get("id"))] = run
        except (TypeError, ValueError):
            continue
    changed = 0
    for source_id, target_id in run_mapping.items():
        try:
            source_run = by_source_id.get(int(source_id))
            target_run = target_runs.get(int(target_id))
        except (TypeError, ValueError):
            continue
        if not source_run or not target_run or int(target_id) in pending:
            continue
        before = str(source_run.get("status_text") or "").lower()
        after = str(target_run.get("status_text") or "").lower()
        if not before or not after or before == after:
            continue
        changed += 1
        rows_before = (source_run.get("stats") or {}).get("total")
        rows_after = (target_run.get("stats") or {}).get("total")
        logger.warning(
            "Run %s %r: %s in the source, %s in the target (%s rows in the source, %s in "
            "the target). Most likely because a case's parameter combinations could not be "
            "rebuilt: each result has its own row, retries included, and combinations "
            "without a result are not recreated.",
            source_id, source_run.get("title"), before, after, rows_before, rows_after,
        )
    if changed:
        logger.warning(
            "%s: %s run(s) show a different status than in the source (each is listed above)",
            project_code_source, changed,
        )
    if pending:
        logger.warning(
            "%s: %s run(s) were still being completed by Qase after %.0fs, so their status was "
            "not compared: target run(s) %s",
            project_code_source, len(pending), wait_seconds,
            ", ".join(str(t) for t in sorted(pending)[:20]) + (" ..." if len(pending) > 20 else ""),
        )


def migrate_runs(
    source_service: QaseService,
    target_service: QaseService,
    project_code_source: str,
    project_code_target: str,
    case_mapping: Dict[int, int],
    config_mapping: Dict[int, int],
    milestone_mapping: Dict[int, int],
    plan_mapping: Dict[int, int],
    user_mapping: Dict[int, int],
    mappings: MigrationMappings,
    stats: MigrationStats,
    source_runs_precached: Optional[List[Dict[str, Any]]] = None,
    progress: Optional["ProjectMigrationProgress"] = None,
    link_to_plan: bool = False,
    environment_mapping: Optional[Dict[int, int]] = None,
) -> Dict[int, int]:
    """
    Migrate test runs from source to target workspace.

    ``link_to_plan`` (config ``runs.link_to_plan``) chooses which side of an API
    limit to keep for runs that belong to a test plan. Qase builds a run created
    with a plan from the plan's current cases and ignores any case list, and a
    plan cannot be attached afterwards. So the run keeps either its plan link
    (True) or its exact source case list (False, the default).
    
    Returns:
        Dictionary mapping source run ID to target run ID
    """
    runs_api_target = RunsApi(target_service.client)
    
    # Initialize raw API client for creating runs with milestone_id support
    try:
        base_url = target_service.client.configuration.host
        api_key_dict = target_service.client.configuration.api_key
        if isinstance(api_key_dict, dict):
            api_token = api_key_dict.get('TokenAuth') or api_key_dict.get('Token') or api_key_dict.get('token')
        else:
            api_token = None
        api_base = base_url.rstrip('/')
        if not api_base.endswith('/v1'):
            api_base = f"{api_base}/v1"
        raw_api_client = QaseRawApiClient(api_base, api_token) if api_token else None
    except Exception:
        raw_api_client = None
    
    # Normalize user_mapping: ensure keys are integers (JSON may store them as strings)
    if user_mapping:
        first_key = next(iter(user_mapping.keys()), None)
        if first_key is not None and isinstance(first_key, str):
            user_mapping = {int(k): v for k, v in user_mapping.items()}
    else:
        # Fallback to mappings.users if user_mapping is empty
        user_mapping = getattr(mappings, 'users', {})
        if user_mapping:
            first_key = next(iter(user_mapping.keys()), None)
            if first_key is not None and isinstance(first_key, str):
                user_mapping = {int(k): v for k, v in user_mapping.items()}
    
    # Normalize milestone_mapping: ensure keys are integers (JSON may store them as strings)
    if milestone_mapping:
        first_key = next(iter(milestone_mapping.keys()), None)
        if first_key is not None and isinstance(first_key, str):
            milestone_mapping = {int(k): v for k, v in milestone_mapping.items()}
    else:
        # Fallback to mappings.milestones if milestone_mapping is empty
        if project_code_source in getattr(mappings, 'milestones', {}):
            milestone_mapping = mappings.milestones[project_code_source]
            if milestone_mapping:
                first_key = next(iter(milestone_mapping.keys()), None)
                if first_key is not None and isinstance(first_key, str):
                    milestone_mapping = {int(k): v for k, v in milestone_mapping.items()}
        else:
            milestone_mapping = {}
    
    # Build a mapping from milestone title to source milestone ID
    # This is needed because runs return milestone as {title, description} not milestone_id
    milestone_title_to_id = {}
    try:
        from migration.extract.milestones import extract_milestones
        source_milestones = extract_milestones(source_service, project_code_source)
        for milestone in source_milestones:
            milestone_id = milestone.get('id')
            milestone_title = milestone.get('title')
            if milestone_id and milestone_title:
                milestone_title_to_id[milestone_title] = milestone_id
    except Exception:
        pass
    
    run_mapping = {}
    if source_runs_precached is not None:
        source_runs = source_runs_precached
    else:
        source_runs = extract_runs(source_service, project_code_source)
    trace = getattr(mappings, "trace", None)
    if trace:
        trace.event(
            "runs_phase_start",
            project_source=project_code_source,
            project_target=project_code_target,
            n_source_runs=len(source_runs),
        )

    # Runs migrated by a previous run are reused, not created a second time.
    run_map_saved = {}
    for key, value in (mappings.runs.get(project_code_source) or {}).items():
        try:
            run_map_saved[int(key)] = value
        except (TypeError, ValueError):
            run_map_saved[key] = value
    mappings.runs[project_code_source] = run_map_saved
    existing = dict(run_map_saved)
    reused = 0
    created_without_case_list = 0
    failed_runs = 0
    linked_to_plan = 0
    plan_cases_cache: Dict[Any, set] = {}
    runs_with_param_cases = 0
    param_cases_kept_untested = 0
    # Target id -> source id of the cases that have parameters (from the cases step).
    param_target_to_source: Dict[Any, int] = {}
    for source_case_id in (getattr(mappings, "parameterised_case_ids", None) or {}).get(
        project_code_source
    ) or ():
        target_case_id = case_mapping.get(source_case_id)
        if target_case_id is None:
            target_case_id = case_mapping.get(str(source_case_id))
        if target_case_id is not None:
            param_target_to_source[target_case_id] = int(source_case_id)
    param_target_ids = set(param_target_to_source)
    case_combinations = (getattr(mappings, "case_combinations", None) or {}).get(project_code_source) or {}

    try:
        for run_dict in source_runs:
            source_run_id = run_dict.get('id')
            if source_run_id in existing:
                run_mapping[source_run_id] = existing[source_run_id]
                reused += 1
                if progress:
                    progress.add_runs(1)
                continue
        
            target_cases = extract_run_cases(
                source_service, project_code_source, source_run_id, case_mapping
            )
        
            if not target_cases:
                source_cases = run_dict.get('cases', [])
                if source_cases:
                    for case_item in source_cases:
                        case_id = None
                        if isinstance(case_item, int):
                            case_id = case_item
                        elif isinstance(case_item, dict):
                            case_id = case_item.get('id') or case_item.get('case_id')
                        elif hasattr(case_item, 'id'):
                            case_id = case_item.id
                    
                        if case_id:
                            target_case_id = case_mapping.get(int(case_id))
                            if target_case_id and target_case_id not in target_cases:
                                target_cases.append(target_case_id)
        
            target_configs = []
            source_configs = run_dict.get('configurations', [])
            if source_configs:
                for config_item in source_configs:
                    config_id = None
                    if isinstance(config_item, int):
                        config_id = config_item
                    elif isinstance(config_item, dict):
                        config_id = config_item.get('id') or config_item.get('configuration_id')
                    elif hasattr(config_item, 'id'):
                        config_id = config_item.id
                
                    if config_id:
                        target_config_id = config_mapping.get(int(config_id))
                        if target_config_id:
                            target_configs.append(target_config_id)
        
            # Map author_id: Qase API returns 'user_id' field in run data
            source_user_id = run_dict.get('user_id') or run_dict.get('created_by') or run_dict.get('author_id') or run_dict.get('member_id')
            if source_user_id:
                try:
                    source_user_id_int = int(source_user_id)
                    # Skip if user_id is 0 (system/automated runs)
                    if source_user_id_int == 0:
                        target_author_id = mappings.default_user_id
                    else:
                        target_author_id = mappings.get_user_id(source_user_id_int)
                except (ValueError, TypeError):
                    target_author_id = mappings.default_user_id
            else:
                target_author_id = mappings.default_user_id
        
            run_data_dict = {
                'title': run_dict.get('title', ''),
                'description': run_dict.get('description', ''),
                'author_id': target_author_id,
            }

            # Environment: the run payload carries the environment as an object, so
            # match it to the target by slug first, then by title.
            source_env = run_dict.get('environment')
            if source_env and environment_mapping:
                env_slug = None
                env_title = None
                if isinstance(source_env, dict):
                    env_slug = source_env.get('slug')
                    env_title = source_env.get('title')
                elif isinstance(source_env, str):
                    env_title = source_env
                else:
                    env_slug = getattr(source_env, 'slug', None)
                    env_title = getattr(source_env, 'title', None)
                target_env_id = None
                if env_slug:
                    target_env_id = environment_mapping.get(f"slug:{str(env_slug).lower()}")
                if not target_env_id and env_title:
                    target_env_id = environment_mapping.get(f"title:{str(env_title).lower()}")
                if target_env_id:
                    run_data_dict['environment_id'] = int(target_env_id)
                else:
                    logger.warning(
                        "Run %s references environment %r, which has no match in the "
                        "target: the run is created without an environment",
                        source_run_id,
                        env_title or env_slug,
                    )

            # Tags: RunCreate accepts them and they were being dropped silently.
            source_tags = run_dict.get('tags') or []
            run_tags = []
            for tag in source_tags:
                if isinstance(tag, str) and tag.strip():
                    run_tags.append(tag)
                elif isinstance(tag, dict):
                    title = tag.get('title') or tag.get('name')
                    if title:
                        run_tags.append(str(title))
            if run_tags:
                run_data_dict['tags'] = run_tags
        
            # Format and include start_time only if valid
            start_time_formatted = format_datetime(run_dict.get('start_time'))
            if start_time_formatted:
                run_data_dict['start_time'] = start_time_formatted
        
            # Format and include end_time only if valid
            end_time_formatted = format_datetime(run_dict.get('end_time'))
            if end_time_formatted:
                run_data_dict['end_time'] = end_time_formatted
        
            if target_cases:
                run_data_dict['cases'] = target_cases
            if target_configs:
                run_data_dict['configurations'] = target_configs
        
            # Handle milestone: runs return milestone as {title, description} object, not milestone_id
            source_milestone_id = None
            milestone_obj = run_dict.get('milestone')
            if milestone_obj:
                # Extract milestone title from milestone object
                if isinstance(milestone_obj, dict):
                    milestone_title = milestone_obj.get('title')
                    if milestone_title and milestone_title_to_id:
                        source_milestone_id = milestone_title_to_id.get(milestone_title)
            elif run_dict.get('milestone_id'):
                # Fallback: if milestone_id is directly available (shouldn't happen based on API response)
                source_milestone_id = run_dict.get('milestone_id')
        
            if source_milestone_id is not None:
                try:
                    # Ensure milestone_id is an integer for lookup
                    source_milestone_id_int = int(source_milestone_id)
                    mapped_milestone = milestone_mapping.get(source_milestone_id_int)
                    if mapped_milestone is not None:
                        run_data_dict['milestone_id'] = mapped_milestone
                except (ValueError, TypeError):
                    pass
            # Plan link or exact case list, not both: POST /run with plan_id builds
            # the run from the plan's current cases plus any `cases` sent, and
            # PATCH ignores plan_id, so the link cannot be added after creation.
            # By default the plan is left off and the run keeps exactly its
            # source cases.
            source_plan_id = run_dict.get('plan_id')
            if not source_plan_id and isinstance(run_dict.get('plan'), dict):
                source_plan_id = run_dict['plan'].get('id')
            mapped_plan_id = plan_mapping.get(source_plan_id) if source_plan_id else None
            if link_to_plan and source_plan_id:
                if mapped_plan_id:
                    # The run's own cases are still sent: the server adds the plan's
                    # cases to them, so every source result keeps a case to land on.
                    run_data_dict['plan_id'] = mapped_plan_id
                    linked_to_plan += 1
                    plan_cases = _plan_target_case_ids(
                        source_service, project_code_source, source_plan_id,
                        case_mapping, plan_cases_cache,
                    )
                    extra = plan_cases - set(target_cases)
                    if extra:
                        logger.warning(
                            "Run %s is linked to plan %s (runs.link_to_plan), so it also gets %s "
                            "plan case(s) the source run did not include. They show as untested, "
                            "so the run's total is %s instead of %s.",
                            source_run_id, source_plan_id, len(extra),
                            len(extra) + len(target_cases), len(target_cases),
                        )
                else:
                    logger.warning(
                        "Run %s belongs to plan %s, which was not migrated, so it was created "
                        "with its own case list and no plan link",
                        source_run_id, source_plan_id,
                    )

            # In a run created with a case list, Qase gives a parameterised case one
            # row per parameter combination, but a result cannot say which
            # combination it was for: the API does not return result parameters.
            # The results then landed on an extra row and every combination row
            # stayed untested. Left out of the case list, such a case gets one row
            # from its results, showing the latest, with every result in its
            # history. A run linked to its plan gets the plan's cases regardless.
            # A case with parameters that has no result in this run keeps its place
            # in the case list (within Qase's limit), so its combination rows show
            # as untested, as in the source.
            params_left_out = 0
            original_case_list = list(run_data_dict.get("cases") or [])
            left_out_sources: List[int] = []
            if param_target_ids and "plan_id" not in run_data_dict and run_data_dict.get("cases"):
                kept = []
                for target_case_id in run_data_dict["cases"]:
                    if target_case_id not in param_target_ids:
                        kept.append(target_case_id)
                        continue
                    source_case_id = param_target_to_source[target_case_id]
                    combinations = case_combinations.get(source_case_id)
                    if (
                        combinations is not None
                        and combinations <= COMBINATION_CAP
                        and _case_has_results_in_run(
                            source_service, project_code_source, source_run_id, source_case_id
                        ) is False
                    ):
                        kept.append(target_case_id)
                        param_cases_kept_untested += 1
                params_left_out = len(run_data_dict["cases"]) - len(kept)
                left_out_sources = [
                    param_target_to_source[c] for c in run_data_dict["cases"]
                    if c in param_target_ids and c not in kept
                ]
                if params_left_out:
                    runs_with_param_cases += 1
                    if kept:
                        run_data_dict["cases"] = kept
                    else:
                        run_data_dict.pop("cases")
                    # Rows added by results after creation must count towards the
                    # status set on completion; completion sets the end time anyway.
                    run_data_dict.pop("end_time", None)

            if trace:
                trace.event(
                    "run_extracted",
                    project_source=project_code_source,
                    project_target=project_code_target,
                    source_run_id=source_run_id,
                    extracted=summarize_source_run(run_dict),
                    target_cases_count=len(target_cases),
                parameterised_cases_left_out=params_left_out,
                    target_configs_count=len(target_configs),
                    source_plan_id=source_plan_id,
                    mapped_plan_id=mapped_plan_id,
                    linked_to_plan=bool(link_to_plan and mapped_plan_id),
                )

            run_title = run_data_dict.get("title")
            target_run_id, err_status, err_text = _create_target_run(
                raw_api_client, runs_api_target, project_code_target, run_data_dict
            )
            if (
                target_run_id is None
                and _is_combination_cap_error(err_status, err_text)
                and (run_data_dict.get("cases") or run_data_dict.get("plan_id"))
            ):
                # Without a case list the run starts empty and each result adds its
                # own row, with no expansion and no limit. end_time is left out too:
                # an empty run created with one counts as finished at once and keeps
                # "passed" whatever its results say. Completing it after the results
                # sets the right status (and the migration date, as for every run).
                dropped_plan = bool(run_data_dict.get("plan_id"))
                no_case_list = {
                    k: v for k, v in run_data_dict.items()
                    if k not in ("cases", "plan_id", "include_all_cases", "end_time")
                }
                target_run_id, err_status, err_text = _create_target_run(
                    raw_api_client, runs_api_target, project_code_target, no_case_list
                )
                if target_run_id:
                    created_without_case_list += 1
                    run_data_dict = no_case_list
                    left_out_sources = [
                        param_target_to_source[c] for c in original_case_list if c in param_target_ids
                    ]
                    logger.warning(
                        "Run %s %r: Qase refused its case list because a case in it has more "
                        "than 1,024 parameter combinations, so it was created without one. "
                        "The results step adds every case that has a result; cases with no "
                        "result in the source run will not appear in it.%s",
                        source_run_id, run_title,
                        " Its test plan link was dropped as well." if dropped_plan else "",
                    )
            if not target_run_id:
                failed_runs += 1
                detail = " ".join(str(err_text or "").split())[:300]
                logger.error(
                    "Run %s %r was not created (HTTP %s): %s. Its results are not migrated "
                    "either; --resume retries it.",
                    source_run_id, run_title, err_status, detail,
                )
                stats.add_error(
                    "runs",
                    f"Run {source_run_id} {run_title!r} was not created (HTTP {err_status}): {detail}",
                )
            create_response = target_run_id is not None

            if create_response and target_run_id:
                run_mapping[source_run_id] = target_run_id
                # Saved per run, so a later failure cannot make a resume create it again.
                mappings.runs[project_code_source][source_run_id] = target_run_id
                if left_out_sources:
                    # The results step labels these cases' results, one row each.
                    if not hasattr(mappings, "param_cases_left_out"):
                        mappings.param_cases_left_out = {}
                    mappings.param_cases_left_out.setdefault(project_code_source, {})[
                        str(source_run_id)
                    ] = sorted(set(left_out_sources))
                flag_src: Dict[str, Any] = run_dict
                should_complete = _source_run_should_complete_after_results(flag_src)
                if not should_complete and source_run_id is not None:
                    try:
                        detail = fetch_run_detail_json(
                            source_service, project_code_source, int(source_run_id)
                        )
                        if detail and _source_run_should_complete_after_results(detail):
                            should_complete = True
                            flag_src = detail
                    except Exception:
                        pass
                if should_complete:
                    if not hasattr(migrate_runs, '_runs_to_complete'):
                        migrate_runs._runs_to_complete = {}
                    migrate_runs._runs_to_complete[target_run_id] = {
                        'project_code': project_code_target,
                        'is_completed': True,
                        'source_is_completed': bool(
                            flag_src.get("is_completed") or flag_src.get("is_complete")
                        ),
                        'has_end_time': bool(
                            flag_src.get("end_time")
                            or flag_src.get("time_end")
                            or flag_src.get("completed_at")
                        ),
                    }
                if trace:
                    trace.event(
                        "run_created_target",
                        project_source=project_code_source,
                        project_target=project_code_target,
                        source_run_id=source_run_id,
                        target_run_id=target_run_id,
                        payload_sent=run_data_dict,
                        queued_complete_after_results=should_complete,
                        complete_reason={
                            "is_completed": bool(
                                run_dict.get("is_completed") or run_dict.get("is_complete")
                            ),
                            "has_end_time": bool(run_dict.get("end_time")),
                            "state": run_dict.get("state"),
                            "status": run_dict.get("status"),
                        },
                    )
            elif trace:
                trace.event(
                    "run_create_failed",
                    project_source=project_code_source,
                    project_target=project_code_target,
                    source_run_id=source_run_id,
                    payload_attempted=run_data_dict,
                    create_response_bool=bool(create_response),
                    target_run_id_resolved=target_run_id,
                )
            if progress:
                progress.add_runs(1)
    finally:
        # Runs as they stand, even when an unexpected error ends the loop early:
        # the report then shows the shortfall instead of no runs line at all.
        mappings.runs.setdefault(project_code_source, {}).update(run_mapping)
        if hasattr(migrate_runs, '_runs_to_complete'):
            if not hasattr(mappings, '_runs_to_complete'):
                mappings._runs_to_complete = {}
            mappings._runs_to_complete[project_code_source] = migrate_runs._runs_to_complete
            delattr(migrate_runs, '_runs_to_complete')
        stats.add_entity('runs', len(source_runs), len(run_mapping))
        stats.add_reused('runs', reused)
    if runs_with_param_cases:
        logger.warning(
            "%s: %s run(s) contain cases with parameters that have results. The API does "
            "not return which parameter combination a result was for, so those cases were "
            "left out of the run's case list and each of their results gets its own row, "
            "labelled \"Source result: N\" in the order they ran. Retries are rows of their "
            "own, and combinations without a result are not recreated for those cases.",
            project_code_source, runs_with_param_cases,
        )
    if param_cases_kept_untested:
        logger.info(
            "%s: %s case(s) with parameters had no result in their run, so they kept their "
            "untested combination rows",
            project_code_source, param_cases_kept_untested,
        )
    if created_without_case_list:
        logger.warning(
            "%s: %s run(s) were created without a case list because a case in them has "
            "more than 1,024 parameter combinations (each is listed above)",
            project_code_source, created_without_case_list,
        )
    if failed_runs:
        logger.error(
            "%s: %s of %s run(s) were not created (each is listed above), so their "
            "results were not migrated either. Fix the cause and run again with --resume.",
            project_code_source, failed_runs, len(source_runs),
        )
    if linked_to_plan:
        logger.info(
            "%s: %s run(s) linked to their test plan (runs.link_to_plan)",
            project_code_source, linked_to_plan,
        )
    if reused:
        logger.info(
            "%s: %s run(s) already migrated by a previous run, reusing them",
            project_code_source, reused,
        )
    if trace:
        n_qc = 0
        if hasattr(mappings, "_runs_to_complete") and project_code_source in mappings._runs_to_complete:
            n_qc = len(mappings._runs_to_complete[project_code_source])
        trace.event(
            "runs_phase_end",
            project_source=project_code_source,
            n_source_runs=len(source_runs),
            n_target_runs_mapped=len(run_mapping),
            n_queued_complete=n_qc,
        )
    return run_mapping
