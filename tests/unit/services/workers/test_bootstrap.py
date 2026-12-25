"""Bootstrap must register restart factories for the lazy parser pools.

``actor_creation_map`` is process-local and read by the admin restart
endpoint (``POST /cluster/{actor}/restart``) from the API process. Parser
pools are created on first use — possibly inside another Ray worker
process — so bootstrap has to register their restart factories eagerly,
without creating the actors, or the endpoint 404s for every parser pool.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import ray
import services.workers.bootstrap as bootstrap
from services.workers.parsers.pooled_input import pool_actor_name

# Versioned: they take an upload's key, which a pool of an older release can't read.
PARSER_POOL_ACTORS = tuple(
    pool_actor_name(name) for name in ("MarkerPool", "DoclingPool", "WhisperPool", "WhisperActor")
)


def _capture_actor_creations(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []

    def fake_get_or_create_actor(name, cls, **options):
        calls.append((name, cls, options))
        return "actor-handle"

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", fake_get_or_create_actor)
    return calls


def test_registers_all_parser_pools_without_creating_actors(monkeypatch):
    calls = _capture_actor_creations(monkeypatch)

    bootstrap.register_parser_pool_restart_factories()

    assert set(bootstrap.actor_creation_map) == set(PARSER_POOL_ACTORS)
    assert calls == []


def test_initialize_worker_bootstrap_registers_parser_pool_factories(monkeypatch):
    from core.config.root import Settings

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "_settings", None)
    for creator in (
        "init_llm_semaphore",
        "init_vlm_semaphore",
        "init_audio_semaphore",
        "get_task_state_manager",
        "get_stage_progress_manager",
        "get_task_completion_tracker",
    ):
        monkeypatch.setattr(bootstrap, creator, lambda: None)

    bootstrap.initialize_worker_bootstrap(Settings())

    assert set(PARSER_POOL_ACTORS) <= set(bootstrap.actor_creation_map)


def test_task_state_manager_restarts_without_retrying_mutations(monkeypatch):
    calls = []
    actor = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        renew_worker_lease_with_stage_snapshot=SimpleNamespace(),
        get_stage_progress_snapshots=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )

    def fake_get_or_create_actor(name, cls, **options):
        calls.append((name, cls, options))
        return actor

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", fake_get_or_create_actor)

    assert bootstrap.get_task_state_manager() is actor

    ((name, _cls, options),) = calls
    assert name == "TaskStateManager"
    assert options == {
        "lifetime": "detached",
        "max_restarts": -1,
        "max_task_retries": 0,
    }


def test_legacy_task_state_manager_is_replaced_before_handle_is_returned(monkeypatch):
    legacy = SimpleNamespace()
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        renew_worker_lease_with_stage_snapshot=SimpleNamespace(),
        get_stage_progress_snapshots=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_legacy_task_state_manager_is_reused_without_disrupting_active_workers(monkeypatch):
    compatible_actor = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    get_or_create = Mock(return_value=compatible_actor)
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)

    assert bootstrap.get_task_state_manager() is compatible_actor
    kill.assert_not_called()
    assert get_or_create.call_count == 1


def test_stage_progress_manager_is_detached_and_registered_for_restart(monkeypatch):
    from services.workers.stage_progress_manager import TASK_STAGE_PROGRESS_MANAGER_NAME, TaskStageProgressManager

    actor = object()
    calls = []

    def fake_get_or_create_actor(name, cls, **options):
        calls.append((name, cls, options))
        return actor

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", fake_get_or_create_actor)

    assert bootstrap.get_stage_progress_manager() is actor

    assert calls == [
        (
            TASK_STAGE_PROGRESS_MANAGER_NAME,
            TaskStageProgressManager,
            {"lifetime": "detached", "max_restarts": -1, "max_task_retries": 0},
        )
    ]


def test_task_state_manager_without_renewable_fences_is_replaced(monkeypatch):
    legacy = SimpleNamespace(supports_in_place_restart=SimpleNamespace())
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        renew_worker_lease_with_stage_snapshot=SimpleNamespace(),
        get_stage_progress_snapshots=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_state_manager_without_bounded_retention_is_replaced(monkeypatch):
    # An actor left detached by an earlier deployment keeps leaking terminal
    # records, and creation options cannot retrofit retention onto it.
    legacy = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
    )
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
        renew_worker_lease_with_stage_snapshot=SimpleNamespace(),
        get_stage_progress_snapshots=SimpleNamespace(),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_state_manager_without_pending_outcome_retention_is_replaced(monkeypatch):
    legacy = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
    )
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        renew_worker_lease_with_stage_snapshot=SimpleNamespace(),
        get_stage_progress_snapshots=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_state_manager_without_atomic_degraded_completion_is_replaced(monkeypatch):
    legacy = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
    )
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        renew_worker_lease_with_stage_snapshot=SimpleNamespace(),
        get_stage_progress_snapshots=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_state_manager_without_explicit_completion_outcomes_is_replaced(monkeypatch):
    legacy = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
    )
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        renew_worker_lease_with_stage_snapshot=SimpleNamespace(),
        get_stage_progress_snapshots=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_state_manager_without_admission_fence_is_replaced(monkeypatch):
    # The dispatcher degrades to the unfenced queue method against such an
    # actor, which would silently readmit duplicate uploads until it is gone.
    legacy = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
    )
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        renew_worker_lease_with_stage_snapshot=SimpleNamespace(),
        get_stage_progress_snapshots=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_state_manager_without_has_object_ref_is_replaced(monkeypatch):
    # Such an actor drops the worker refs it holds unread, which Ray reports
    # as unhandled errors (#1296).
    legacy = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
    )
    replacement = SimpleNamespace(**vars(legacy), has_object_ref=SimpleNamespace())
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_state_manager_recreated_by_an_older_process_is_replaced_too(monkeypatch):
    first_legacy = SimpleNamespace()
    second_legacy = SimpleNamespace()
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    get_or_create = Mock(side_effect=[first_legacy, second_legacy, replacement])
    kill = Mock()
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_state_manager() is replacement

    assert [call.args[0] for call in kill.call_args_list] == [first_legacy, second_legacy]


def test_task_state_manager_recreated_before_the_lookup_is_replaced_too(monkeypatch):
    """The lookup, not only the recreation, can return a legacy actor an older process made."""
    import time

    now = iter(range(0, 1000, 5))
    monkeypatch.setattr(time, "monotonic", lambda: next(now))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    first_legacy = SimpleNamespace()
    second_legacy = SimpleNamespace()
    replacement = SimpleNamespace(
        supports_in_place_restart=SimpleNamespace(),
        renew_file_delete=SimpleNamespace(),
        supports_bounded_task_retention=SimpleNamespace(),
        supports_job_outcome_retention=SimpleNamespace(),
        complete_with_degraded_stages=SimpleNamespace(),
        supports_explicit_completion_outcomes=SimpleNamespace(),
        set_queued_details_v2=SimpleNamespace(),
        has_object_ref=SimpleNamespace(),
    )
    kill = Mock()

    def get_actor(*_args, **_kwargs):
        # The older process's actor stays registered until someone kills it.
        if any(call.args[0] is second_legacy for call in kill.call_args_list):
            raise ValueError("actor removed")
        return second_legacy

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", Mock(side_effect=[first_legacy, replacement]))
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get_actor", get_actor)

    assert bootstrap.get_task_state_manager() is replacement

    assert [call.args[0] for call in kill.call_args_list] == [first_legacy, second_legacy]


def test_task_state_manager_replacement_gives_up_after_one_deadline(monkeypatch):
    """Older processes recreating the actor each time must not restart the 30 s budget."""
    import time

    now = iter(range(0, 1000, 5))
    monkeypatch.setattr(time, "monotonic", lambda: next(now))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", Mock(side_effect=lambda *_a, **_k: SimpleNamespace()))
    monkeypatch.setattr(ray, "kill", Mock())
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    with pytest.raises(RuntimeError, match="Timed out replacing legacy TaskStateManager"):
        bootstrap.get_task_state_manager()


def test_task_completion_tracker_is_detached_and_starts_recovery(monkeypatch):
    calls = []
    tracker = Mock()
    tracker.supports_cancellation_recovery.remote.return_value = "capability-ref"
    tracker.supports_degraded_stage_history.remote.return_value = "degradation-capability-ref"
    tracker.supports_error_reason_history.remote.return_value = "error-reason-capability-ref"
    tracker.supports_interrupted_stage_history.remote.return_value = "interrupted-stage-capability-ref"
    tracker.supports_file_slot_release.remote.return_value = "file-slot-capability-ref"
    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(ray, "get", Mock(return_value=True))

    def fake_get_or_create_actor(name, cls, **options):
        calls.append((name, cls, options))
        return tracker

    monkeypatch.setattr(bootstrap, "get_or_create_actor", fake_get_or_create_actor)

    assert bootstrap.get_task_completion_tracker() is tracker

    ((name, _cls, options),) = calls
    assert name == "TaskCompletionTracker"
    assert options == {
        "namespace": "openrag",
        "remote_args": ("openrag",),
        "lifetime": "detached",
    }
    tracker.recover.remote.assert_called_once_with()
    assert bootstrap.actor_creation_map["TaskCompletionTracker"]() is tracker


def test_legacy_task_completion_tracker_is_replaced_before_recovery(monkeypatch):
    legacy = SimpleNamespace(recover=SimpleNamespace(remote=Mock()))
    replacement = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        supports_error_reason_history=SimpleNamespace(remote=Mock(return_value="error-reason-capability-ref")),
        supports_interrupted_stage_history=SimpleNamespace(
            remote=Mock(return_value="interrupted-stage-capability-ref")
        ),
        supports_file_slot_release=SimpleNamespace(remote=Mock(return_value="file-slot-capability-ref")),
        supports_ray_failure_callbacks=SimpleNamespace(remote=Mock(return_value="ray-failure-callbacks-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get", Mock(return_value=True))
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_completion_tracker() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)
    replacement.recover.remote.assert_called_once_with()
    assert get_or_create.call_count == 2


def test_task_completion_tracker_without_durable_history_is_replaced(monkeypatch):
    # A tracker left detached by an earlier deployment answers the cancellation
    # check but never records a settled job or reconciles an orphaned one.
    legacy = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        recover=SimpleNamespace(remote=Mock()),
    )
    replacement = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        supports_error_reason_history=SimpleNamespace(remote=Mock(return_value="error-reason-capability-ref")),
        supports_interrupted_stage_history=SimpleNamespace(
            remote=Mock(return_value="interrupted-stage-capability-ref")
        ),
        supports_file_slot_release=SimpleNamespace(remote=Mock(return_value="file-slot-capability-ref")),
        supports_ray_failure_callbacks=SimpleNamespace(remote=Mock(return_value="ray-failure-callbacks-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get", Mock(return_value=True))
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_completion_tracker() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_completion_tracker_without_degraded_history_capability_is_replaced(monkeypatch):
    legacy = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    replacement = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        supports_error_reason_history=SimpleNamespace(remote=Mock(return_value="error-reason-capability-ref")),
        supports_interrupted_stage_history=SimpleNamespace(
            remote=Mock(return_value="interrupted-stage-capability-ref")
        ),
        supports_file_slot_release=SimpleNamespace(remote=Mock(return_value="file-slot-capability-ref")),
        supports_ray_failure_callbacks=SimpleNamespace(remote=Mock(return_value="ray-failure-callbacks-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get", Mock(return_value=True))
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_completion_tracker() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_completion_tracker_without_error_reason_history_is_replaced(monkeypatch):
    legacy = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    replacement = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        supports_error_reason_history=SimpleNamespace(remote=Mock(return_value="error-reason-capability-ref")),
        supports_interrupted_stage_history=SimpleNamespace(
            remote=Mock(return_value="interrupted-stage-capability-ref")
        ),
        supports_file_slot_release=SimpleNamespace(remote=Mock(return_value="file-slot-capability-ref")),
        supports_ray_failure_callbacks=SimpleNamespace(remote=Mock(return_value="ray-failure-callbacks-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get", Mock(return_value=True))
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_completion_tracker() is replacement

    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_completion_tracker_without_interrupted_stage_history_is_replaced(monkeypatch):
    legacy = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        supports_error_reason_history=SimpleNamespace(remote=Mock(return_value="error-reason-capability-ref")),
        supports_file_slot_release=SimpleNamespace(remote=Mock(return_value="file-slot-capability-ref")),
        supports_ray_failure_callbacks=SimpleNamespace(remote=Mock(return_value="ray-failure-callbacks-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    replacement = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        supports_error_reason_history=SimpleNamespace(remote=Mock(return_value="error-reason-capability-ref")),
        supports_interrupted_stage_history=SimpleNamespace(
            remote=Mock(return_value="interrupted-stage-capability-ref")
        ),
        supports_file_slot_release=SimpleNamespace(remote=Mock(return_value="file-slot-capability-ref")),
        supports_ray_failure_callbacks=SimpleNamespace(remote=Mock(return_value="ray-failure-callbacks-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get", Mock(return_value=True))
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_completion_tracker() is replacement
    kill.assert_called_once_with(legacy, no_restart=True)


def test_task_completion_tracker_without_file_slot_release_is_replaced(monkeypatch):
    # A tracker from before #664 settles jobs but never gives back the quota
    # slot of an upload that ends without a file, so it must not be kept.
    legacy = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        supports_error_reason_history=SimpleNamespace(remote=Mock(return_value="error-reason-capability-ref")),
        supports_interrupted_stage_history=SimpleNamespace(
            remote=Mock(return_value="interrupted-stage-capability-ref")
        ),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    replacement = SimpleNamespace(
        supports_cancellation_recovery=SimpleNamespace(remote=Mock(return_value="capability-ref")),
        supports_degraded_stage_history=SimpleNamespace(remote=Mock(return_value="degradation-capability-ref")),
        supports_error_reason_history=SimpleNamespace(remote=Mock(return_value="error-reason-capability-ref")),
        supports_interrupted_stage_history=SimpleNamespace(
            remote=Mock(return_value="interrupted-stage-capability-ref")
        ),
        supports_file_slot_release=SimpleNamespace(remote=Mock(return_value="file-slot-capability-ref")),
        supports_ray_failure_callbacks=SimpleNamespace(remote=Mock(return_value="ray-failure-callbacks-ref")),
        reconcile_jobs=SimpleNamespace(remote=Mock()),
        recover=SimpleNamespace(remote=Mock()),
    )
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get", Mock(return_value=True))
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_completion_tracker() is replacement
    kill.assert_called_once_with(legacy, no_restart=True)
    legacy.recover.remote.assert_not_called()


def test_task_completion_tracker_without_ray_failure_callbacks_is_replaced(monkeypatch):
    # A tracker from before #1535, left detached on a Ray cluster that outlives
    # the upgrade, fails a restart's orphans but never sends their callbacks.
    capabilities = {
        "supports_cancellation_recovery": "capability-ref",
        "supports_degraded_stage_history": "degradation-capability-ref",
        "supports_error_reason_history": "error-reason-capability-ref",
        "supports_interrupted_stage_history": "interrupted-stage-capability-ref",
        "supports_file_slot_release": "file-slot-capability-ref",
    }

    def tracker(**extra):
        methods = {
            name: SimpleNamespace(remote=Mock(return_value=ref)) for name, ref in {**capabilities, **extra}.items()
        }
        return SimpleNamespace(
            **methods, reconcile_jobs=SimpleNamespace(remote=Mock()), recover=SimpleNamespace(remote=Mock())
        )

    legacy = tracker()
    replacement = tracker(supports_ray_failure_callbacks="ray-failure-callbacks-ref")
    get_or_create = Mock(side_effect=[legacy, replacement])
    kill = Mock()

    monkeypatch.setattr(bootstrap, "actor_creation_map", {})
    monkeypatch.setattr(bootstrap, "get_or_create_actor", get_or_create)
    monkeypatch.setattr(ray, "kill", kill)
    monkeypatch.setattr(ray, "get", Mock(return_value=True))
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("actor removed")))

    assert bootstrap.get_task_completion_tracker() is replacement
    kill.assert_called_once_with(legacy, no_restart=True)
    legacy.recover.remote.assert_not_called()


@pytest.mark.parametrize("listed", [True, False])
def test_a_tracker_listing_its_methods_is_refused_without_ray_failure_callbacks(monkeypatch, listed):
    """Every capability answers True: only the listed names decide."""

    capabilities = (
        "supports_cancellation_recovery",
        "supports_degraded_stage_history",
        "supports_error_reason_history",
        "supports_interrupted_stage_history",
        "supports_file_slot_release",
        "supports_ray_failure_callbacks",
    )
    methods = {name: SimpleNamespace(remote=Mock(return_value=f"{name}-ref")) for name in capabilities}
    names = (*capabilities, "reconcile_jobs")
    if not listed:
        # An earlier tracker lists what it has; a handle may still resolve the
        # attribute, so the list is what tells.
        names = tuple(name for name in names if name != "supports_ray_failure_callbacks")
    tracker = SimpleNamespace(**methods, reconcile_jobs=SimpleNamespace(remote=Mock()), _ray_actor_method_names=names)
    monkeypatch.setattr(ray, "get", Mock(return_value=True))

    assert bootstrap._supports_task_completion_recovery(tracker) is listed


@pytest.mark.parametrize(
    ("actor_name", "module_name"),
    [
        ("MarkerPool", "services.workers.parsers.marker_workers"),
        ("DoclingPool", "services.workers.parsers.docling_workers"),
        ("WhisperPool", "services.workers.parsers.whisper_workers"),
    ],
)
def test_pool_factory_creates_the_named_pool(monkeypatch, actor_name, module_name):
    calls = _capture_actor_creations(monkeypatch)
    bootstrap.register_parser_pool_restart_factories()

    assert bootstrap.actor_creation_map[pool_actor_name(actor_name)]() == "actor-handle"

    pool_cls = getattr(importlib.import_module(module_name), actor_name)
    assert calls == [(pool_actor_name(actor_name), pool_cls, {"lifetime": "detached"})]


def test_whisper_actor_factory_creates_the_named_language_detector(monkeypatch):
    from services.workers.parsers.whisper_workers import WhisperLanguageDetector

    calls = _capture_actor_creations(monkeypatch)
    bootstrap.register_parser_pool_restart_factories()

    assert bootstrap.actor_creation_map[pool_actor_name("WhisperActor")]() == "actor-handle"
    assert calls == [
        (pool_actor_name("WhisperActor"), WhisperLanguageDetector, {"lifetime": "detached", "max_restarts": 5})
    ]
