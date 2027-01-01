"""
JobEngine - The runner daemon for executing jobs.

Plan B engine: consumes jobs from Redis Lists (per-channel queues),
tracks in-flight jobs in a ZSET with visibility timeout, and executes
registered handlers.
"""
import sys
import signal
import socket
import time
import json
import threading
import random
import traceback
import uuid
from collections import Counter
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Set, Tuple

from django.db import InterfaceError, OperationalError
from django.db.models import F
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

from mojo.helpers.settings import settings
from mojo.helpers import logit
from mojo.helpers.async_db import database_connection_boundary, database_thread_target
from .keys import JobKeys
from .adapters import get_adapter
from .models import Job, JobEvent
import concurrent.futures
import importlib
from threading import Lock, Semaphore
from typing import Callable

from mojo.apps import metrics
from mojo.helpers import dates
from .execution_context import execution
from .manager import (
    CHECKED_EXECUTE_MAX_PAYLOAD_BYTES,
    CHECKED_EXECUTE_MAX_REPLY_BYTES,
    CHECKED_EXECUTE_PROTOCOL,
    valid_checked_correlation,
)

logger = logit.get_logger("jobs", "jobs.log", debug=True)


from . import (
    DEFAULT_CHANNELS,
    DEFAULT_CHANNEL_LIMITS,
    ENGINE_CHANNEL_SUFFIX,
    REAPED_JOB_ERROR,
    get_startup_hooks,
    register_sched_channel,
)

JOBS_ENGINE_CLAIM_BATCH = settings.get_static('JOBS_ENGINE_CLAIM_BATCH', 5)
JOBS_CHANNELS = settings.get_static('JOBS_CHANNELS', DEFAULT_CHANNELS)
JOBS_ENGINE_MAX_WORKERS = settings.get_static('JOBS_ENGINE_MAX_WORKERS', 10)
# Worker slots that ordinary channels may never fill. Only the `priority`
# channel and this engine's own box-direct channel may claim into them, so a
# fleet deploy (orchestrator on `priority`, node updates box-direct) still
# starts while every other worker is busy with renditions (item #4857).
# Unset: min(2, max_workers // 4) — a pool of 8+ reserves two, 4-7 one, a
# smaller pool nothing. Set explicitly: honoured as given, 0 disables, and
# the value is clamped below max_workers so an ordinary slot always remains.
JOBS_ENGINE_RESERVED_WORKERS = settings.get_static('JOBS_ENGINE_RESERVED_WORKERS', None)
RESERVED_CHANNELS = ('priority',)
# BRPOP wait while only the reserved channels are on offer. A full second there
# would leave a freed ordinary slot idle for up to a second per claim; this is
# the same tenth the full-pool sleep uses.
RESERVED_ONLY_POP_TIMEOUT = 0.1
# Per-channel concurrency caps on this engine (item #7407). Unset: the
# framework default, DEFAULT_CHANNEL_LIMITS ({'renditions': 1}), so a burst of
# uploads can never hold every worker. An explicit dict REPLACES the default —
# it does not merge — and a channel at 0 (or absent from the dict) is
# uncapped. A capped channel's jobs wait on their queue in Redis while every
# other channel keeps being claimed. The jobs CLI's --channel-limits overrides
# this for one process.
JOBS_CHANNEL_LIMITS = settings.get_static('JOBS_CHANNEL_LIMITS', None)


def channel_limits_for(channels, configured=None):
    """{channel: cap} for the channels this engine consumes.

    ``configured`` None → DEFAULT_CHANNEL_LIMITS. Not a dict → warning and the
    default (a typo must never uncap). ``0`` → that channel is uncapped and
    dropped. Negative or not an integer → warning and the default's value for
    that channel, if it has one. Channels the engine does not consume are
    dropped so the result is this engine's effective caps. Caps are not
    clamped to the pool: a cap at or above max_workers is simply inert.
    """
    if configured is None:
        configured = DEFAULT_CHANNEL_LIMITS
    elif not isinstance(configured, dict):
        logger.warning(
            f"JOBS_CHANNEL_LIMITS must be a dict of channel -> max concurrent "
            f"jobs, got {type(configured).__name__}; using the default "
            f"{DEFAULT_CHANNEL_LIMITS}")
        configured = DEFAULT_CHANNEL_LIMITS
    consumed = set(channels)
    limits = {}
    for channel, value in configured.items():
        if channel not in consumed:
            continue
        try:
            cap = int(value)
        except (TypeError, ValueError):
            cap = -1
        if cap < 0:
            fallback = DEFAULT_CHANNEL_LIMITS.get(channel)
            logger.warning(
                f"JOBS_CHANNEL_LIMITS[{channel!r}] must be a whole number "
                f"(0 = uncapped), got {value!r}; using "
                f"{fallback if fallback else 'no cap'}")
            if not fallback:
                continue
            cap = fallback
        if cap == 0:
            continue
        limits[channel] = cap
    return limits


def reserved_worker_count(max_workers, configured=None):
    """How many of ``max_workers`` slots only reserved channels may claim."""
    max_workers = int(max_workers or 0)
    if configured is None:
        return min(2, max_workers // 4)
    return max(0, min(int(configured), max_workers - 1))


def engine_reserve(channels, runner_id, max_workers, configured=None):
    """(reserved_channels, reserved_workers) for one engine.

    The reserved channels are `priority` and the engine's box-direct channel,
    but only those it actually consumes. An engine that consumes neither holds
    nothing back: the slots could never be used.
    """
    reserved_channels = (set(RESERVED_CHANNELS) | {runner_id}) & set(channels)
    if not reserved_channels:
        return reserved_channels, 0
    return reserved_channels, reserved_worker_count(max_workers, configured)


JOBS_ENGINE_CLAIM_BUFFER = settings.get_static('JOBS_ENGINE_CLAIM_BUFFER', 2)
JOBS_RUNNER_HEARTBEAT_SEC = settings.get_static('JOBS_RUNNER_HEARTBEAT_SEC', 5)
JOBS_VISIBILITY_TIMEOUT_MS = settings.get_static('JOBS_VISIBILITY_TIMEOUT_MS', 30000)
JOBS_DEBUG = settings.get_static('JOBS_DEBUG', False)
JOBS_HOSTNAME_CHANNEL = settings.get_static('JOBS_HOSTNAME_CHANNEL', True)


def host_channel() -> str:
    """
    This box's hostname in channel-safe form (lowercased, '.'/'_' → '-').

    Feeds the default runner id, "<host_channel()>-engine" — and the runner id
    IS the engine's box-direct channel: every engine consumes a channel named
    after its runner id (unless JOBS_HOSTNAME_CHANNEL is False), so a
    publisher can address one specific engine with no configuration at all:
    jobs.publish(..., channel="web-01-engine"). The '-engine' suffix is what
    makes those channels implicitly allowed — see is_channel_allowed().
    """
    return socket.gethostname().lower().replace('.', '-').replace('_', '-')


def load_job_function(func_path: str) -> Callable:
    """
    Dynamically import a job function.
    Example: 'mojo.apps.account.jobs.send_invite'
    """
    try:
        module_path, func_name = func_path.rsplit('.', 1)
        module = importlib.import_module(module_path)
        return getattr(module, func_name)
    except (ImportError, AttributeError, ValueError) as e:
        raise ImportError(f"Cannot load job function '{func_path}': {e}")


class JobEngine:
    """
    Job execution engine that runs as a daemon process.

    Plan B: Consumes jobs from Redis List queues and executes handlers dynamically
    with support for retries, cancellation, and parallel execution. Tracks in-flight
    jobs in a ZSET to enable crash recovery via a reaper.
    """

    def __init__(self, channels: Optional[List[str]] = None,
                 runner_id: Optional[str] = None,
                 max_workers: Optional[int] = None,
                 channel_limits=None):
        """
        Initialize the job engine.

        Args:
            channels: List of channels to consume from (default: from
                settings.JOBS_CHANNELS). The engine's own box-direct channel —
                named after its runner id — is appended unless
                JOBS_HOSTNAME_CHANNEL is False.
            runner_id: Unique runner identifier (auto-generated as
                "<hostname>-engine" if not provided). Doubles as the engine's
                box-direct channel name.
            max_workers: Maximum thread pool workers (default from settings)
            channel_limits: Per-channel concurrency caps for this engine
                (default from settings.JOBS_CHANNEL_LIMITS, itself defaulting
                to DEFAULT_CHANNEL_LIMITS). An explicit dict replaces the
                default; 0 means uncapped. See channel_limits_for().
        """
        self.runner_id = runner_id or self._generate_runner_id()
        # list() matters: appending the direct channel to the module-level
        # JOBS_CHANNELS would mutate it for every later engine in this process.
        self.channels = list(channels or JOBS_CHANNELS)
        if JOBS_HOSTNAME_CHANNEL and self.runner_id not in self.channels:
            self.channels.append(self.runner_id)
        self.redis = get_adapter()
        self.keys = JobKeys()

        # Thread pool configuration
        self.max_workers = max_workers or JOBS_ENGINE_MAX_WORKERS
        self.executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix=f"JobWorker-{self.runner_id}"
        )

        # Track active jobs
        self.active_jobs = {}
        self.active_lock = Lock()

        # Limit claimed jobs to actual execution capacity
        # Don't claim more than we can execute - let other engines help
        self.max_claimed = self.max_workers
        self.claim_semaphore = Semaphore(self.max_claimed)
        # Reserved slots: ordinary channels stop claiming at
        # max_claimed - reserved_workers; the reserved channels claim to the
        # ceiling. At least one ordinary slot always remains.
        self.reserved_channels, self.reserved_workers = engine_reserve(
            self.channels, self.runner_id, self.max_claimed,
            JOBS_ENGINE_RESERVED_WORKERS)
        # Per-channel caps: a channel at its cap is left out of the claim
        # BRPOP until one of its jobs finishes (item #7407).
        configured_limits = (JOBS_CHANNEL_LIMITS if channel_limits is None
                             else channel_limits)
        self.channel_limits = channel_limits_for(self.channels, configured_limits)
        self._warn_channel_limits(configured_limits)

        # Control flags
        self.running = False
        self.is_initialized = False
        self.stop_event = threading.Event()
        self.shutdown_requested = threading.Event()
        self._control_stop = threading.Event()
        self._stop_lock = Lock()
        self._claim_lock = Lock()
        self._fleet_state = None
        self._fleet_ready = False

        # Heartbeat thread
        self.heartbeat_thread = None
        self.heartbeat_interval = JOBS_RUNNER_HEARTBEAT_SEC

        # Control channel listener
        self.control_thread = None
        from .capabilities import CapabilityCache
        self.capability_cache = CapabilityCache(self)

        # Stats
        self.jobs_processed = 0
        self.jobs_failed = 0
        self.start_time = None

        logger.info(f"JobEngine initialized: runner_id={self.runner_id}, "
                  f"channels={self.channels}, channel_limits={self.channel_limits}")

    def _warn_channel_limits(self, configured):
        """Two loud-but-harmless configuration warnings, never a refusal.

        An explicit dict REPLACES the default, so one that omits a default-
        capped channel this engine consumes has uncapped it — say so, because
        `{"webhooks": 3}` reads like an addition. And an engine whose every
        ordinary channel is capped can never use the rest of its pool.
        """
        if isinstance(configured, dict):
            dropped = [ch for ch in DEFAULT_CHANNEL_LIMITS
                       if ch in self.channels and ch not in configured]
            if dropped:
                logger.warning(
                    f"JOBS_CHANNEL_LIMITS is explicit and omits {dropped}: "
                    f"those channels are now uncapped on {self.runner_id} "
                    f"(the default {DEFAULT_CHANNEL_LIMITS} is replaced, not "
                    f"merged); add them to keep the default cap")
        ordinary = [ch for ch in self.channels if ch not in self.reserved_channels]
        if ordinary and all(ch in self.channel_limits for ch in ordinary):
            usable = sum(self.channel_limits[ch] for ch in ordinary)
            ordinary_slots = self.max_claimed - self.reserved_workers
            if usable < ordinary_slots:
                logger.warning(
                    f"{self.runner_id}: every ordinary channel it consumes is "
                    f"capped ({self.channel_limits}), so only {usable} of its "
                    f"{ordinary_slots} ordinary worker slots can ever be used; "
                    f"pass --channel-limits or set JOBS_CHANNEL_LIMITS to raise "
                    f"or lift the cap")

    def _generate_runner_id(self) -> str:
        """Generate a consistent runner ID based on hostname. The '-engine'
        suffix keeps the id — and therefore the box-direct channel named after
        it — inside the implicitly-allowed publish namespace."""
        return f"{host_channel()}{ENGINE_CHANNEL_SUFFIX}"

    def _runner_started(self) -> str:
        """Return this engine object's stable execution incarnation.

        A daemon assigns ``start_time`` during ``initialize()`` before it can
        consume work or advertise a heartbeat.  The synchronous JobEngine
        execution seam used by testit and other in-process callers deliberately
        never initializes a daemon, but it is still a real execution context
        and therefore needs a stable incarnation value.  Allocate that value
        lazily without publishing a runner heartbeat.
        """
        if self.start_time is None:
            self.start_time = dates.utcnow()
        return self.start_time.isoformat()

    def initialize(self):
        if (self.is_initialized):
            logger.warning("JobEngine already initialized")
            return
        self.is_initialized = True

        logger.info(f"Initializing JobEngine {self.runner_id}")
        self.running = True
        self.start_time = dates.utcnow()
        self.stop_event.clear()
        self.shutdown_requested.clear()
        self._control_stop.clear()

        # A runner must be discoverable before initialization succeeds and
        # before startup hooks or job consumption can begin.
        try:
            self._publish_heartbeat()
        except Exception:
            self.running = False
            self.is_initialized = False
            raise

        # Start heartbeat thread
        self._start_heartbeat()

        # Start control listener thread
        self._start_control_listener()

        # Register signal handlers
        self._setup_signal_handlers()

    def start(self):
        """
        Start the job engine.

        Sets up consumer groups, starts heartbeat, runs registered startup
        hooks, and begins processing.
        """
        if self.running:
            logger.warning("JobEngine already running")
            return

        self.initialize()
        from . import fleet_state
        self._fleet_state = fleet_state.begin("engine")

        # Main processing loop
        try:
            self.capability_cache.start()
            self._run_startup_hooks()
            # Hooks intentionally run asynchronously. Ready means this
            # process completed startup and can now enter queue consumption.
            self._fleet_ready = True
            fleet_state.publish(self._fleet_state)
            self._main_loop()
        except KeyboardInterrupt:
            logger.info("JobEngine interrupted by user")
        except Exception as e:
            logger.error(f"JobEngine crashed: {e}")
            raise
        finally:
            self.stop()

    def _run_startup_hooks(self, hooks=None):
        """
        Run registered startup hooks (see jobs.register_startup_hook).

        Called from start() and ONLY start(), deliberately: initialize() is
        also reachable from in-process tooling and tests, and hooks must fire
        only when a real runner daemon comes up. Each hook runs on the worker
        pool so a slow one never delays job consumption and a broken one
        never stops the engine.

        `hooks` overrides the registry — the injection seam for tests, which
        must not touch the process-global list (test modules run in parallel
        threads and the real registry carries other apps' hooks). Returns the
        submitted futures so tests can wait on them; the daemon path ignores
        them.
        """
        if hooks is None:
            hooks = get_startup_hooks()
        futures = []
        for func_path in hooks:
            futures.append(
                self.executor.submit(self._run_startup_hook, func_path))
        return futures

    def _run_startup_hook(self, func_path):
        try:
            func = load_job_function(func_path)
            result = func(self)
            logger.info(f"startup hook {func_path}: {result}")
        except Exception as e:
            logger.error(f"startup hook {func_path} failed: {e}")

    def request_shutdown(self):
        """Stop accepting work; the main loop owns draining and teardown."""
        self.shutdown_requested.set()

    def stop(self, timeout=30.0):
        """Drain claimed work, then stop. ``timeout`` remains API-compatible.

        Active jobs and startup hooks are never abandoned on timeout. Their
        heartbeat and visibility leases remain live until all work finishes.
        Signals and control callbacks must use request_shutdown instead.
        """
        self.request_shutdown()
        with self._stop_lock:
            self._finish_stop()

    def _finish_stop(self):
        if self.running:
            logger.info(f"Draining JobEngine {self.runner_id}...")
            from . import fleet_state
            if self._fleet_ready:
                fleet_state.publish(self._fleet_state, draining=True)
            # A public stop() caller can race the main loop between BRPOP
            # and executor submission. Let that already-admitted claim finish
            # registration before closing the executor to submissions.
            with self._claim_lock:
                pass
            self.executor.shutdown(wait=True)
            # A checked/broadcast callback already executing on the control
            # thread owns work too. Finish it before retiring this process.
            self._control_stop.set()
            if (self.control_thread and self.control_thread.is_alive()
                    and self.control_thread is not threading.current_thread()):
                self.control_thread.join()
            self.running = False
            self.stop_event.set()
            self._fleet_ready = False

        # Stop heartbeat
        if (self.heartbeat_thread and self.heartbeat_thread.is_alive()
                and self.heartbeat_thread is not threading.current_thread()):
            self.heartbeat_thread.join(timeout=5.0)

        # Stop control listener
        if (self.control_thread and self.control_thread.is_alive()
                and self.control_thread is not threading.current_thread()):
            self.control_thread.join(timeout=5.0)

        # Clean up Redis keys
        for channel in sorted(set(self.channels)):
            try:
                self.redis.zrem(
                    self.keys.runner_registry(channel), self.runner_id)
            except Exception as e:
                logger.warning(f"Failed to remove runner registry entry: {e}")
        try:
            self.redis.delete(self.keys.runner_hb(self.runner_id))
        except Exception as e:
            logger.warning(f"Failed to clean up runner keys: {e}")

        from . import fleet_state
        fleet_state.remove(self._fleet_state)

        logger.info(f"JobEngine {self.runner_id} stopped. "
                  f"Processed: {self.jobs_processed}, Failed: {self.jobs_failed}")

    def _cleanup_consumer_groups(self):
        """
        Clean up consumer group registrations on shutdown.
        This prevents accumulation of dead consumers.
        """
        logger.info(f"Cleaning up consumer registrations for {self.runner_id}")

        for channel in self.channels:
            try:
                stream_key = self.keys.stream(channel)
                group_key = self.keys.group_workers(channel)
                broadcast_stream = self.keys.stream_broadcast(channel)
                runner_group = self.keys.group_runner(channel, self.runner_id)

                client = self.redis.get_client()

                # For main stream: reclaim and ACK any pending jobs before deletion
                try:
                    pending_info = client.execute_command(
                        'XPENDING', stream_key, group_key, '-', '+', '100', self.runner_id
                    )

                    if pending_info:
                        message_ids = [msg[0] for msg in pending_info]
                        if message_ids:
                            # Reclaim and immediately ACK to clear them
                            try:
                                claimed = client.execute_command(
                                    'XCLAIM', stream_key, group_key, self.runner_id,
                                    '0', *message_ids
                                )
                                if claimed:
                                    client.execute_command('XACK', stream_key, group_key, *message_ids)
                                    logger.info(f"Cleared {len(message_ids)} pending jobs during cleanup for {channel}")
                            except Exception as e:
                                logger.warning(f"Failed to clear pending jobs during cleanup: {e}")

                except Exception as e:
                    logger.debug(f"No pending jobs to clean for {channel}: {e}")

                # Delete consumer from main group
                try:
                    client.execute_command('XGROUP', 'DELCONSUMER', stream_key, group_key, self.runner_id)
                    logger.debug(f"Removed consumer {self.runner_id} from group {group_key}")
                except Exception as e:
                    logger.debug(f"Consumer {self.runner_id} was not in group {group_key}: {e}")

                # Delete consumer from broadcast group
                try:
                    client.execute_command('XGROUP', 'DELCONSUMER', broadcast_stream, runner_group, self.runner_id)
                    logger.debug(f"Removed consumer {self.runner_id} from broadcast group {runner_group}")
                except Exception as e:
                    logger.debug(f"Consumer {self.runner_id} was not in broadcast group {runner_group}: {e}")

            except Exception as e:
                logger.warning(f"Failed to cleanup consumer groups for {channel}: {e}")

    def _setup_consumer_groups(self):
        """No-op in Plan B (List + ZSET)."""
        logger.info("Plan B mode: no consumer groups to set up.")

    def _setup_signal_handlers(self):
        """Register signal handlers for graceful shutdown."""
        def handle_signal(signum, frame):
            logger.info(f"Received signal {signum}, initiating graceful shutdown")
            self.request_shutdown()

        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

    def _start_heartbeat(self):
        """Start the heartbeat and reaper threads."""
        self.heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"Heartbeat-{self.runner_id}",
            daemon=True
        )
        self.heartbeat_thread.start()
        # Reaper thread for visibility timeout
        self.reaper_thread = threading.Thread(
            target=self._reaper_loop,
            name=f"Reaper-{self.runner_id}",
            daemon=True
        )
        self.reaper_thread.start()

    def _heartbeat_loop(self):
        """Heartbeat thread main loop."""
        while self.running and not self.stop_event.is_set():
            try:
                self._publish_heartbeat()

                # Touch visibility timeout for active jobs to prevent premature reaping
                try:
                    now_ms = int(time.time() * 1000)
                    # Snapshot active jobs to minimize lock hold time
                    with self.active_lock:
                        active_snapshot = [(jid, meta.get('channel')) for jid, meta in self.active_jobs.items()]
                    for jid, ch in active_snapshot:
                        if not ch:
                            continue
                        # Update in-flight ZSET score to extend visibility timeout
                        self.redis.zadd(self.keys.processing(ch), {jid: now_ms})
                except Exception as te:
                    logger.debug(f"Heartbeat touch failed: {te}")

                from . import fleet_state
                if self._fleet_ready:
                    fleet_state.publish(self._fleet_state,
                                        draining=self.shutdown_requested.is_set())

            except Exception as e:
                logger.warning(f"Heartbeat update failed: {e}")

            # Event-interruptible sleep: returns immediately on stop (maestro
            # #2789); the old 1s-granularity loop left up to a second of
            # residual on every engine stop.
            self.stop_event.wait(self.heartbeat_interval)

    def _publish_heartbeat(self):
        """Publish one fail-closed heartbeat and its channel indexes."""
        now = time.time()
        stale_before = now - (self.heartbeat_interval * 3)
        # Declare the runner in every channel first. If the heartbeat write
        # then fails, discovery sees a missing/stale declared document and
        # fails closed instead of silently omitting a live runner.
        for channel in sorted(set(self.channels)):
            registry = self.keys.runner_registry(channel)
            self.redis.zremrangebyscore(registry, "-inf", stale_before)
            self.redis.zadd(registry, {self.runner_id: now})
            # Shared channel keys stay alive while any runner refreshes them;
            # abandoned one-runner channel keys disappear after a crash.
            self.redis.expire(registry, self.heartbeat_interval * 6)
        self.redis.set(self.keys.runner_hb(self.runner_id), json.dumps({
            'runner_id': self.runner_id,
            'hostname': host_channel(),
            'channels': self.channels,
            'jobs_processed': self.jobs_processed,
            'jobs_failed': self.jobs_failed,
            'started': self.start_time.isoformat(),
            'last_heartbeat': dates.utcnow().isoformat(),
            'draining': self.shutdown_requested.is_set(),
            'channel_limits': self.channel_limits,
            'capabilities': {'execute_checked': CHECKED_EXECUTE_PROTOCOL,
                             **self.capability_cache.snapshot()},
        }), ex=self.heartbeat_interval * 3)  # TTL = 3x interval

    def _start_control_listener(self):
        """Start the control channel listener thread."""
        self.control_thread = threading.Thread(
            target=self._control_loop,
            name=f"Control-{self.runner_id}",
            daemon=True
        )
        self.control_thread.start()

    def _remove_from_processing(self, channel: str, job_id: str, max_retries: int = 3, stale_before=None):
        """Remove a receipt, optionally only when still stale at this pass's cutoff."""
        for attempt in range(max_retries):
            try:
                if stale_before is None:
                    result = self.redis.zrem(self.keys.processing(channel), job_id)
                else:
                    # One-key compare/delete is atomic on standalone and cluster
                    # Redis. A worker may have replaced this ID after requeue.
                    result = self.redis.get_client().eval(
                        "local score = redis.call('ZSCORE', KEYS[1], ARGV[1]); "
                        "if score and tonumber(score) <= tonumber(ARGV[2]) then "
                        "return redis.call('ZREM', KEYS[1], ARGV[1]) end; return 0",
                        1, self.keys.processing(channel), job_id, stale_before)
                if stale_before is not None or result or attempt == max_retries - 1:
                    return result
                time.sleep(0.1 * (attempt + 1))  # Exponential backoff
            except Exception as e:
                if attempt == max_retries - 1:
                    logger.error(f"Failed to remove job {job_id} from processing after {max_retries} attempts: {e}")
                else:
                    logger.debug(f"Retry {attempt + 1} removing job {job_id} from processing: {e}")
                time.sleep(0.1 * (attempt + 1))
        return False

    def _control_loop(self):
        """Control channel listener loop."""
        control_key = self.keys.runner_ctl(self.runner_id)
        broadcast_key = self.keys.runners_broadcast()
        pubsub = self.redis.pubsub()
        # Listen to runner-specific control and global broadcast control
        pubsub.subscribe(control_key, broadcast_key)

        try:
            while (self.running and not self.stop_event.is_set()
                   and not self._control_stop.is_set()):
                # Short timeout so stop_event is observed promptly (maestro
                # #2789): at 5.0 every stop() waited a uniform 0-5s for this
                # thread to fall out of get_message.
                message = pubsub.get_message(timeout=0.25)
                if message and message.get('type') == 'message':
                    self._handle_control_message(message.get('data'), message.get('channel'))
        finally:
            pubsub.close()

    def _handle_control_message(self, data, channel=None):
        """Handle a control channel message or broadcast command."""
        try:
            if isinstance(data, bytes):
                data = data.decode('utf-8')
            message = json.loads(data)
            command = message.get('command')

            if command == 'execute':
                # Execute function on this runner
                func_path = message.get('func')
                if func_path:
                    try:
                        if self.shutdown_requested.is_set():
                            raise RuntimeError("runner_draining")
                        logger.info(f"Executing broadcast function {func_path}")
                        func = load_job_function(func_path)
                        # Execute with immutable provenance context. A broadcast
                        # has no Job row, so its generated execution id is also
                        # its bounded job identity.
                        broadcast_job_id = uuid.uuid4().hex
                        with execution(
                                broadcast_job_id, func_path, 1,
                                str(message.get("channel") or "broadcast"),
                                self.runner_id, broadcast=True,
                                runner_started=self._runner_started()):
                            result = func(message.get('data', {}))
                        logger.info(f"Executed broadcast function {func_path}: {result}")

                        # Send reply if reply_channel is provided
                        reply_channel = message.get('reply_channel')
                        if reply_channel:
                            reply = {
                                'runner_id': self.runner_id,
                                'func': func_path,
                                'result': result,
                                'status': 'success',
                                'timestamp': dates.utcnow().isoformat(),
                            }
                            try:
                                self.redis.publish(reply_channel, json.dumps(reply))
                            except Exception as e:
                                logger.warning(f"Failed to publish execute reply: {e}")
                    except Exception as e:
                        logger.exception(f"Broadcast execution failed for {func_path}: {e}")

                        # Send error reply if reply_channel is provided
                        reply_channel = message.get('reply_channel')
                        if reply_channel:
                            reply = {
                                'runner_id': self.runner_id,
                                'func': func_path,
                                'error': str(e),
                                'status': 'error',
                                'timestamp': dates.utcnow().isoformat(),
                            }
                            try:
                                self.redis.publish(reply_channel, json.dumps(reply))
                            except Exception:
                                pass
                else:
                    logger.warning("Execute command received without func path")

            elif command == 'execute_checked':
                self._handle_checked_execute(message, channel)

            elif command == 'ping':
                # Respond with pong
                # Support both old response_key (Redis key) and new reply_channel (pub/sub)
                response_key = message.get('response_key')
                reply_channel = message.get('reply_channel')

                if reply_channel:
                    # New pub/sub method
                    try:
                        self.redis.publish(reply_channel, 'pong')
                    except Exception as e:
                        logger.warning(f"Failed to publish ping reply: {e}")
                elif response_key:
                    # Legacy Redis key method
                    self.redis.set(response_key, 'pong', ex=5)

                logger.info("Responded to ping from control channel")

            elif command == 'status':
                # Broadcast status reply
                reply_channel = message.get('reply_channel')
                if reply_channel:
                    reply = {
                        'runner_id': self.runner_id,
                        'channels': self.channels,
                        'jobs_processed': self.jobs_processed,
                        'jobs_failed': self.jobs_failed,
                        'started': self._runner_started(),
                        'timestamp': dates.utcnow().isoformat(),
                    }
                    try:
                        self.redis.publish(reply_channel, json.dumps(reply))
                    except Exception as e:
                        logger.warning(f"Failed to publish status reply: {e}")

            elif command == 'shutdown':
                logger.info("Received shutdown command from control channel/broadcast")
                self.request_shutdown()

            else:
                logger.warning(f"Unknown control command: {command}")

        except Exception as e:
            logger.exception(f"Failed to handle control message: {e}")

    def _handle_checked_execute(self, message, source_channel=None):
        """Execute the identity-correlated v2 checked command.

        The command is accepted only on this runner's direct control channel.
        The outer dispatcher gives legacy engines a safe unknown-command path,
        which is the rolling-upgrade boundary for the distinct protocol.
        """
        expected_channel = self.keys.runner_ctl(self.runner_id)
        if isinstance(source_channel, bytes):
            try:
                source_channel = source_channel.decode("utf-8")
            except UnicodeError:
                return
        if source_channel != expected_channel:
            return
        reply_channel = message.get("reply_channel")
        correlation_id = message.get("correlation_id")
        func_path = message.get("func")
        try:
            payload_size = len(json.dumps(
                message.get("data", {}), sort_keys=True,
                separators=(",", ":"), allow_nan=False).encode())
        except (TypeError, ValueError):
            payload_size = CHECKED_EXECUTE_MAX_PAYLOAD_BYTES + 1
        runner_started = (
            self.start_time.isoformat() if self.start_time is not None else None)
        valid = (
            getattr(self, "is_initialized", False) and
            runner_started is not None and
            message.get("protocol") == CHECKED_EXECUTE_PROTOCOL and
            isinstance(reply_channel, str) and reply_channel and
            valid_checked_correlation(correlation_id) and
            reply_channel == self.keys.reply_channel(correlation_id) and
            isinstance(func_path, str) and 1 <= len(func_path) <= 255 and
            isinstance(message.get("channel"), str) and
            message.get("channel") in self.channels and
            isinstance(message.get("data", {}), dict) and
            message.get("target") == {
                "runner_id": self.runner_id,
                "hostname": host_channel(),
                "started": runner_started,
            } and
            payload_size <= CHECKED_EXECUTE_MAX_PAYLOAD_BYTES)
        if not valid:
            return
        reply = {
            "schema": "mojo.jobs.execute-checked-reply",
            "version": CHECKED_EXECUTE_PROTOCOL,
            "correlation_id": correlation_id,
            "runner_id": self.runner_id,
            "hostname": host_channel(),
            "started": runner_started,
            "func": func_path,
        }
        if self.shutdown_requested.is_set():
            reply.update(status="error", error="runner_draining")
        else:
            try:
                func = load_job_function(func_path)
            except (ImportError, AttributeError, ValueError):
                reply.update(status="error", error="function_unavailable")
            else:
                try:
                    with execution(
                            correlation_id, func_path, 1,
                            message["channel"], self.runner_id, broadcast=True,
                            runner_started=runner_started):
                        result = func(message.get("data", {}))
                    if not isinstance(result, dict):
                        raise TypeError("checked result must be an object")
                    reply.update(status="success", result=result)
                except TypeError:
                    reply.update(status="error", error="result_unserializable")
                except Exception:
                    logger.exception("Checked execution failed for %s", func_path)
                    reply.update(status="error", error="execution_failed")
        try:
            encoded = json.dumps(
                reply, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            reply.pop("result", None)
            reply.update(status="error", error="result_unserializable")
            encoded = json.dumps(
                reply, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(encoded.encode()) > CHECKED_EXECUTE_MAX_REPLY_BYTES:
            reply.pop("result", None)
            reply.update(status="error", error="result_unserializable")
            encoded = json.dumps(reply, sort_keys=True, separators=(",", ":"))
        try:
            self.redis.publish(reply_channel, encoded)
        except Exception:
            logger.warning("Failed to publish checked execute reply")

    def _main_loop(self):
        """Main processing loop - claims jobs from List queues based on capacity."""
        logger.info(f"JobEngine {self.runner_id} entering main loop (Plan B)")

        while (self.running and not self.stop_event.is_set()
               and not self.shutdown_requested.is_set()):
            try:
                # Check available capacity, globally and per channel
                with self.active_lock:
                    active_count = len(self.active_jobs)
                    active_by_channel = Counter(
                        meta.get('channel') for meta in self.active_jobs.values())

                queue_keys = self.claimable_queues(active_count, active_by_channel)
                if not queue_keys:
                    # Every offered channel is withheld (full pool, reserve,
                    # or caps) — wait for a completion rather than spin.
                    time.sleep(0.1)
                    continue

                # Claim one job at a time to avoid over-claiming
                popped = self.redis.brpop(
                    queue_keys,
                    timeout=self.claim_pop_timeout(active_count, active_by_channel))
                if not popped:
                    continue

                queue_key, job_id = popped
                with self._claim_lock:
                    if self.shutdown_requested.is_set():
                        # BRPOP may have been waiting when TERM arrived. This
                        # item was never claimed; restore its original queue
                        # end before exiting, retrying transient Redis errors.
                        while True:
                            try:
                                self.redis.rpush(queue_key, job_id)
                                break
                            except Exception:
                                logger.warning("Waiting to restore unclaimed job during drain")
                                time.sleep(0.5)
                        break
                    channel = queue_key.split(':')[-1]

                    try:
                        if JOBS_DEBUG:
                            logger.info(f"Claiming job {job_id} from channel {channel}")
                        self.redis.zadd(self.keys.processing(channel), {job_id: int(time.time() * 1000)})
                    except Exception as e:
                        logger.warning(f"Failed to add job {job_id} to processing ZSET: {e}")

                    future = self.executor.submit(self.execute_job, channel, job_id)
                    with self.active_lock:
                        self.active_jobs[job_id] = {
                            'future': future,
                            'started': dates.utcnow(),
                            'channel': channel
                        }
                    future.add_done_callback(lambda f, jid=job_id: self._job_completed(jid))

            except Exception as e:
                logger.error(f"Error in main loop: {e}")
                time.sleep(0.5)

    def claimable_queues(self, active_count, active_by_channel=None):
        """The queue keys this engine may BRPOP at ``active_count`` in flight.

        Priority first, then this engine's box-direct channel (a node update
        must not sit behind every queued ordinary job), then the rest in
        configured order. Empty when every slot is taken. Once the
        ordinary slots (max_claimed - reserved_workers) are full, only the
        reserved channels — `priority` and this engine's box-direct channel —
        are offered, so a saturated queue of ordinary work leaves a deploy
        somewhere to start. Reserved-channel jobs may also use ordinary slots.

        ``active_by_channel`` is the per-channel count of in-flight jobs; a
        channel at its cap (see channel_limits) is left out, so its jobs wait
        on their queue while the others keep flowing. ``None`` means the
        caller did not count and applies no cap — `_main_loop` is the only
        production caller and always passes it.
        """
        if active_count >= self.max_claimed:
            return []
        first = [c for c in ('priority', self.runner_id) if c in self.channels]
        channels_ordered = first + [c for c in self.channels if c not in first]
        if self.reserved_only(active_count):
            channels_ordered = [c for c in channels_ordered if c in self.reserved_channels]
        capped = self.capped_channels(active_by_channel)
        if capped:
            channels_ordered = [c for c in channels_ordered if c not in capped]
        return [self.keys.queue(ch) for ch in channels_ordered]

    def capped_channels(self, active_by_channel):
        """Consumed channels whose in-flight count has reached their cap.

        ``active_by_channel`` is the per-channel count of ``active_jobs``
        taken under ``active_lock``; ``None`` (or empty) means nothing is
        capped. ``active_jobs`` is keyed by job id, so a duplicate delivery
        of one id (a reaper retry after a lapsed lease) under-counts by one —
        the same pre-existing quirk as the global count.
        """
        if not active_by_channel or not self.channel_limits:
            return set()
        return {ch for ch, cap in self.channel_limits.items()
                if active_by_channel.get(ch, 0) >= cap}

    def reserved_only(self, active_count):
        """True when the ordinary slots are full and reserved ones remain."""
        return (self.reserved_workers > 0
                and self.max_claimed - self.reserved_workers <= active_count < self.max_claimed)

    def claim_pop_timeout(self, active_count, active_by_channel=None):
        """Seconds the claim BRPOP may block at ``active_count`` in flight.

        While only reserved channels are offered, or any channel is withheld
        by its cap, the loop must come back quickly: a slot that frees during
        the wait is not seen until the pop returns. The cost is ten O(1)
        BRPOPs a second for as long as a capped channel is at its cap — with
        the default cap, for the whole of every rendition job.
        """
        if self.reserved_only(active_count) or self.capped_channels(active_by_channel):
            return RESERVED_ONLY_POP_TIMEOUT
        return 1

    def claim_jobs_by_channel(self, channel: str, count: int) -> List[Tuple[str, str, str]]:
        """Plan B: not used. Kept for compatibility."""
        return []

    def claim_jobs(self, count: int) -> List[Tuple[str, str, str]]:
        """
        Claim up to 'count' jobs from Redis streams.

        Args:
            count: Maximum number of jobs to claim

        Returns:
            List of (stream_key, msg_id, job_id) tuples
        """
        claimed = []
        # Prioritize 'priority' channel first if present
        channels_ordered = list(self.channels)
        if 'priority' in channels_ordered:
            channels_ordered = ['priority'] + [c for c in channels_ordered if c != 'priority']
        for channel in channels_ordered:
            if len(claimed) >= count:
                break
            channel_messages = self.claim_jobs_by_channel(channel, count - len(claimed))
            claimed.extend(channel_messages)
        return claimed

    def _ack_message(self, stream_key: str, msg_id: str):
        """Plan B: not used. Kept for compatibility."""
        return

    @database_thread_target
    def execute_job(self, channel: str, job_id: str):
        """Execute job and handle all state updates (Plan B)."""
        job = None
        try:
            # Load job from database
            if JOBS_DEBUG:
                logger.info(f"Loading job {job_id} from database...")
            if JOBS_DEBUG:
                logger.info(f"Loading job {job_id} before durable claim...")
            # The compare-and-set below is the execution lock. Redis delivery
            # is intentionally treated as at-least-once.
            job = Job.objects.get(id=job_id)
            if JOBS_DEBUG:
                logger.info(f"Successfully loaded job {job_id} from database")
        except (OperationalError, InterfaceError) as e:
            # The row is not claimed. Keep the in-flight receipt so the
            # existing reaper can recover this same delivery after DB recovery.
            logger.warning(f"Database unavailable loading job {job_id}; retaining delivery: {e}")
            return
        except Exception as e:
            logger.exception(f"Failed to load job {job_id}: {e}")
            # Remove from processing to avoid leak
            try:
                self.redis.zrem(self.keys.processing(channel), job_id)
            except Exception:
                pass
            return

        try:
            if JOBS_DEBUG:
                logger.info(f"Executing job {job_id} from channel {channel}")
            # Only one Redis delivery may claim a pending row. Duplicate queue
            # entries can occur after an ambiguous Redis write or a reaper
            # retry; the database transition is the execution fence.
            if job.status != 'pending':
                self._remove_from_processing(channel, job_id)
                return

            # Check expiration
            if job.is_expired:
                job.status = 'expired'
                job.finished_at = dates.utcnow()
                job.save(update_fields=['status', 'finished_at'])

                # Event: expired
                try:
                    JobEvent.objects.create(
                        job=job,
                        channel=job.channel,
                        event='expired',
                        runner_id=self.runner_id,
                        attempt=job.attempt,
                        details={'reason': 'job_expired_before_execution'}
                    )
                except Exception:
                    pass

                # Remove from processing after DB update
                self._remove_from_processing(channel, job_id)
                metrics.record("jobs.expired")
                return

            started_at = dates.utcnow()
            claimed = Job.objects.filter(pk=job_id, status='pending').update(
                status='running',
                started_at=started_at,
                runner_id=self.runner_id,
                attempt=F('attempt') + 1,
            )
            if not claimed:
                self._remove_from_processing(channel, job_id)
                return
            job.refresh_from_db()

            # Event: running
            try:
                JobEvent.objects.create(
                    job=job,
                    channel=job.channel,
                    event='running',
                    runner_id=self.runner_id,
                    attempt=job.attempt,
                    details={'queue': self.keys.queue(channel)}
                )
            except Exception:
                pass

            # Load and execute function
            func = load_job_function(job.func)
            with execution(
                    job.id, job.func, job.attempt, job.channel,
                    self.runner_id, broadcast=bool(job.broadcast),
                    runner_started=self._runner_started(),
                    shutdown=self.request_shutdown):
                func(job)
            if JOBS_DEBUG:
                logger.info(f"Completed job {job_id} from channel {channel}")
            # Mark complete
            job.status = 'completed'
            job.finished_at = dates.utcnow()
            job.save(update_fields=['status', 'finished_at', 'metadata'])
            if JOBS_DEBUG:
                logger.info(f"Job {job.id} completed")
            # Event: completed
            try:
                JobEvent.objects.create(
                    job=job,
                    channel=job.channel,
                    event='completed',
                    runner_id=self.runner_id,
                    attempt=job.attempt,
                    details={}
                )
            except Exception:
                pass

            # Remove from processing after DB update with retries to prevent reaper issues
            self._remove_from_processing(channel, job_id)

            # Metrics
            metrics.record("jobs.completed", count=1)
            metrics.record(f"jobs.channel.{job.channel}.completed", category="jobs_channels", count=1)
            # metrics.record("jobs.duration_ms", count=job.duration_ms)

        except Exception as e:
            try:
                if job:
                    job.add_log(f"Failed to complete job: {e}", kind="error")
            except Exception:
                pass
            self._handle_job_failure(job_id, channel, e)

    def _handle_job_failure(self, job_id: str, channel: str, error: Exception):
        """Handle job failure with retries (Plan B)."""
        try:
            job = Job.objects.get(id=job_id)

            # Record error
            job.last_error = str(error)
            job.stack_trace = traceback.format_exc()

            # Check retry eligibility
            if getattr(error, "retryable", True) and job.attempt < job.max_retries:
                # Calculate backoff with jitter
                backoff = min(
                    job.backoff_base ** job.attempt,
                    job.backoff_max_sec
                )
                jitter = backoff * (0.8 + random.random() * 0.4)

                # Schedule retry
                job.run_at = dates.utcnow() + timedelta(seconds=jitter)
                job.status = 'pending'
                job.save(update_fields=[
                    'status', 'run_at', 'last_error', 'stack_trace'
                ])

                # Event: retry scheduled
                try:
                    JobEvent.objects.create(
                        job=job,
                        channel=job.channel,
                        event='retry',
                        runner_id=self.runner_id,
                        attempt=job.attempt,
                        details={'reason': 'failure', 'next_run_at': job.run_at.isoformat()}
                    )
                except Exception:
                    pass

                # Add to scheduled ZSET (route by broadcast)
                score = job.run_at.timestamp() * 1000
                target_zset = self.keys.sched_broadcast(job.channel) if job.broadcast else self.keys.sched(job.channel)
                self.redis.zadd(target_zset, {job_id: score})

                # A retry is scheduled work: register the channel so whichever
                # box holds the scheduler lock promotes it back onto the queue.
                register_sched_channel(job.channel)

                metrics.record("jobs.retried")
            else:
                # Max retries exceeded
                job.status = 'failed'
                job.finished_at = dates.utcnow()
                job.save(update_fields=[
                    'status', 'finished_at', 'last_error', 'stack_trace'
                ])

                # Event: failed
                try:
                    JobEvent.objects.create(
                        job=job,
                        channel=job.channel,
                        event='failed',
                        runner_id=self.runner_id,
                        attempt=job.attempt,
                        details={'error': job.last_error}
                    )
                except Exception:
                    pass

                metrics.record("jobs.failed")
                metrics.record(f"jobs.channel.{job.channel}.failed")

            # Always remove from processing to prevent leaks - critical for reaper
            self._remove_from_processing(channel, job_id)

        except Exception as e:
            logger.exception(f"Failed to handle job failure: {e}")

    def _job_completed(self, job_id: str):
        """Callback when job future completes."""
        with self.active_lock:
            self.active_jobs.pop(job_id, None)
        self.jobs_processed += 1

    def _reaper_loop(self):
        """Requeue stale in-flight jobs based on visibility timeout (Plan B)."""
        while self.running and not self.stop_event.is_set():
            try:
                now_ms = int(time.time() * 1000)
                cutoff = now_ms - JOBS_VISIBILITY_TIMEOUT_MS
                for ch in self.channels:
                    # Acquire short-lived lock to avoid duplicate requeues across engines
                    acquired = False
                    try:
                        acquired = self.redis.set(self.keys.reaper_lock(ch), self.runner_id, nx=True, px=2000)
                    except Exception as le:
                        logger.debug(f"Reaper lock error for {ch}: {le}")
                        acquired = False
                    if not acquired:
                        # Another engine is handling this channel right now
                        continue
                    # Fetch stale entries: claimed earlier than cutoff
                    try:
                        stale_ids = self.redis.zrangebyscore(self.keys.processing(ch), float("-inf"), cutoff, limit=100)
                    except Exception as e:
                        logger.debug(f"Reaper fetch failed for {ch}: {e}")
                        stale_ids = []
                    for jid in stale_ids:
                        try:
                            with database_connection_boundary():
                                # Check if job should be retried before requeuing
                                try:
                                    job = Job.objects.get(id=jid)

                                    # Already over — just clean up Redis. `failed`
                                    # and `expired` belong here as much as
                                    # `completed` and `canceled` do: the requeue
                                    # below cannot touch a non-running row anyway,
                                    # so leaving them out only meant the reaper
                                    # rewrote a finished job's story with a
                                    # max-retries claim on the way past. A node
                                    # that deploys itself produces exactly this
                                    # state — terminal row, engine killed before
                                    # the ZREM.
                                    if job.status in ('completed', 'canceled',
                                                      'failed', 'expired'):
                                        logger.debug(f"Reaper: Job {jid} already {job.status}, removing from processing")
                                        self._remove_from_processing(ch, jid, stale_before=cutoff)
                                        continue

                                    # Check if job is expired
                                    if job.is_expired:
                                        logger.info(f"Reaper: Job {jid} expired, marking as expired instead of requeuing")
                                        job.status = 'expired'
                                        job.finished_at = dates.utcnow()
                                        job.save(update_fields=['status', 'finished_at'])
                                        JobEvent.objects.create(
                                            job=job, channel=ch, event='expired',
                                            runner_id=self.runner_id, attempt=job.attempt,
                                            details={'reason': 'reaper_expired'}
                                        )
                                        self._remove_from_processing(ch, jid, stale_before=cutoff)
                                        continue

                                    # Check retry limits (prevent infinite requeuing)
                                    if job.attempt >= job.max_retries:
                                        logger.info(f"Reaper: Job {jid} is not retryable ({job.attempt}/{job.max_retries}), marking as failed")
                                        job.status = 'failed'
                                        job.finished_at = dates.utcnow()
                                        # Most jobs that land here were published
                                        # max_retries=0 and exceeded nothing; what
                                        # actually happened is that their in-flight
                                        # lease ran out with no retry available.
                                        job.last_error = REAPED_JOB_ERROR
                                        job.save(update_fields=['status', 'finished_at', 'last_error'])
                                        JobEvent.objects.create(
                                            job=job, channel=ch, event='failed',
                                            runner_id=self.runner_id, attempt=job.attempt,
                                            details={'reason': 'reaper_max_retries_exceeded'}
                                        )
                                        self._remove_from_processing(ch, jid, stale_before=cutoff)
                                        continue

                                    # Job can be retried. Return the durable row to
                                    # pending before publishing another Redis copy;
                                    # execute_job's compare-and-set claim fences
                                    # duplicate deliveries of the same ID.
                                    if job.status == 'running':
                                        reset = Job.objects.filter(
                                            pk=job.pk, status='running',
                                        ).update(status='pending', runner_id=None)
                                        if not reset:
                                            self._remove_from_processing(ch, jid, stale_before=cutoff)
                                            continue
                                        job.status = 'pending'
                                        job.runner_id = None
                                    elif job.status != 'pending':
                                        self._remove_from_processing(ch, jid, stale_before=cutoff)
                                        continue
                                    try:
                                        self.redis.rpush(self.keys.queue(ch), jid)
                                    except (RedisConnectionError, RedisTimeoutError) as e:
                                        # The write may have landed. Keep the old
                                        # receipt or a new worker's receipt intact;
                                        # the next normal pass retries this same ID.
                                        logger.warning(f"Reaper queue delivery uncertain for job {jid} on {ch}: {e}")
                                        continue

                                    JobEvent.objects.create(
                                        job=job, channel=ch, event='retry',
                                        runner_id=self.runner_id, attempt=job.attempt,
                                        details={'reason': 'reaper_timeout'}
                                    )
                                    self._remove_from_processing(ch, jid, stale_before=cutoff)
                                    logger.info(f"Reaper requeued stale job {jid} on {ch} (attempt {job.attempt}/{job.max_retries})")

                                except Job.DoesNotExist:
                                    # Job deleted from DB but still in Redis - clean it up
                                    logger.info(f"Reaper: Job {jid} not found in DB, removing from processing")
                                    self._remove_from_processing(ch, jid, stale_before=cutoff)

                        except (OperationalError, InterfaceError) as e:
                            # A DB outage is not proof the job is broken. Leave
                            # its receipt available to the next bounded pass.
                            logger.warning(f"Reaper database unavailable for job {jid} on {ch}; retaining delivery: {e}")
                        except Exception as e:
                            logger.warning(f"Reaper failed to handle job {jid} on {ch}: {e}")
                            # Remove from processing to prevent infinite retries on broken jobs
                            self._remove_from_processing(ch, jid, stale_before=cutoff)
            except Exception as e:
                logger.warning(f"Reaper loop error: {e}")
            # Event-interruptible sleep before the next pass (maestro #2789).
            self.stop_event.wait(5)
