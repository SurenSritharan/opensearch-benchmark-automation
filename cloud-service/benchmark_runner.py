#!/usr/bin/env python3
"""Cloud-native benchmark runner - executes opensearch-benchmark directly"""
import contextlib
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Any, Optional, List
import requests
import psutil
from async_profiler import AsyncProfiler
from config_loader import ConfigLoader, get_os_namespace, sweep_directory_name
from event_tracer import RunTrace, trace_event
from metrics_collector import MetricsCollector
from node_stats_poller import diff_node_stats

_CORE_ENGINES = {'jvector', 'faiss', 'lucene'}
# Pipelines whose search steps must produce a complete NDCG summary. The runner merges the
# per-process NDCG part files for these, injects the summary path, and fails a sweep whose
# summary is missing. Jenkins keeps the same list in isNdcgPipeline().
_NDCG_PIPELINES = frozenset({
    'openrag-hybrid-v2.1-500k',
    'openrag-hybrid-beir-nq-200k',
    'openrag-hybrid-beir-nq-1m',
    'openrag-hybrid-beir-nq-3m',
    'openrag-hybrid-beir-trec-covid',
})
_TIMED_SEARCH_SCENARIOS = {'vector-search', 'bm25-search', 'hybrid-search', 'openrag-hybrid-search'}


def _scenario_timeout_seconds(scenario: str, params: Dict[str, Any]) -> int:
    """Bound pure search runs; combined ingest/search can take much longer."""
    if scenario in _TIMED_SEARCH_SCENARIOS and params.get('time_period') is not None:
        return max(900, int(params.get('warmup_time_period') or 0) + int(params['time_period']) + 600)
    return 86400


def _sweep_status(returncode: int, cancel_event: Optional[threading.Event]) -> str:
    """A SIGKILL is a cancellation only when this job requested one."""
    if cancel_event is not None and cancel_event.is_set():
        return 'cancelled'
    return 'completed' if returncode == 0 else 'failed'


def _merge_ndcg_parts(workload_path: str, results_dir: Path) -> Optional[str]:
    """Combine the per-process NDCG part files into ndcg-summary.json.

    OSB runs search clients in multiprocessing children that end through os._exit(),
    so the workload cannot flush at exit; it appends scores to part files as it goes.
    The OSB process has finished by the time this runs, so every part file is complete.
    The merge logic lives in the workload (parquet/relevance.py, stdlib only) and is
    loaded from there so the two cannot drift apart.

    Returns an error string, or None when there was nothing to do or the merge worked.
    """
    if not list(results_dir.glob('ndcg-summary.p*.jsonl')):
        return None
    module_path = Path(workload_path) / 'relevance.py'
    try:
        spec = importlib.util.spec_from_file_location('workload_relevance', module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.merge_parts(str(results_dir / 'ndcg-summary.json'))
    except Exception as exc:  # a bad merge must fail the sweep, not the whole worker
        return f'Could not merge NDCG part files: {type(exc).__name__}: {exc}'
    return None


def _validate_ndcg_search_artifacts(results_dir: Path) -> Optional[str]:
    """Require usable search and relevance results for an NDCG comparison pipeline."""
    try:
        report = json.loads((results_dir / 'test_run.json').read_text())
        metrics = report['results']['op_metrics']
        if not metrics or any(metric.get('error_rate') != 0 for metric in metrics):
            return 'Search reported missing metrics or request errors'
        relevance = json.loads((results_dir / 'ndcg-summary.json').read_text())
        if relevance.get('queries_scored', 0) <= 0:
            return 'NDCG summary contains no scored queries'
    except (FileNotFoundError, ValueError, KeyError, TypeError) as exc:
        return f'Missing or invalid search/NDCG artifact: {exc}'
    return None

def _base_engine(engine: str) -> str:
    """Return the base engine name for dataset config / workload param lookups.

    "jvector-acl" is a separate worker pod but uses the same workload configs as
    "jvector".  Stripping the suffix here means datasets.yaml never needs an
    explicit "jvector-acl" section.
    """
    base = engine.split('-')[0]
    return base if base in _CORE_ENGINES else engine


@dataclass
class RunContext:
    """Everything needed to execute one benchmark sweep — fully resolved upfront."""
    target_host:    str
    workload_path:  str
    dataset_config: Dict[str, Any]
    params:         Dict[str, Any]   # merged base → procedure → sweep → runtime (no credentials)
    sweep_params:   Dict[str, Any]   # raw sweep-level params (for reporting only)
    results_dir:    Path             # pre-built results directory for this sweep
    username:       str = 'admin'   # cluster auth — kept off params so never sent to OSB
    password:       str = 'admin'
    client_timeout: int = 600       # HTTP client timeout (s) — runner-only, never sent to OSB
    pipeline_name:  str = ''        # originating pipeline name (e.g. "acl-sweep-1m") — runner-only


def _kill_proc_group(proc: subprocess.Popen) -> None:
    """Stop the launcher group and descendants that created their own sessions.

    Snapshot descendants before killing the launcher, while their parent links
    still exist. Thespian's admin uses setsid(), so group membership alone is
    insufficient to identify its actor tree.
    """
    try:
        descendants = [child.pid for child in psutil.Process(proc.pid).children(recursive=True)]
    except psutil.NoSuchProcess:
        descendants = []
    except (psutil.AccessDenied, OSError) as exc:
        logger.warning("Could not enumerate descendants of benchmark %s: %s", proc.pid, exc)
        descendants = []
    for pid in reversed(descendants):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as exc:
            logger.warning("Could not kill benchmark descendant %s: %s", pid, exc)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        if proc.poll() is None:
            proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logger.warning("Benchmark process %s did not exit after SIGKILL", proc.pid)

_CERT    = os.environ.get('OS_CERT', '/certs/admin.pem')
_KEY     = os.environ.get('OS_KEY', '/certs/admin-key.pem')
_CA      = os.environ.get('OS_CA', '/certs/root-ca.pem')
_BENCHMARK_HOME = Path(os.environ.get('BENCHMARK_HOME', '/datasets/opensearch-benchmark'))
_DATASETS_ROOT = Path(os.environ.get('DATASETS_ROOT', '/datasets'))


def _use_ssl() -> bool:
    return os.environ.get('USE_SSL', 'true').lower() == 'true'


def _request_kwargs(timeout: int) -> Dict[str, Any]:
    """Return GKE certificate or local basic-auth request settings."""
    if all(Path(path).exists() for path in (_CERT, _KEY, _CA)):
        return {'cert': (_CERT, _KEY), 'verify': _CA, 'timeout': timeout}
    return {
        'auth': (
            os.environ.get('AUTH_USER', 'admin'),
            os.environ.get('AUTH_PASS', 'admin'),
        ),
        'verify': os.environ.get('VERIFY_CERTS', 'false').lower() == 'true',
        'timeout': timeout,
    }


def _base_url(target_host: str) -> str:
    return f"{'https' if _use_ssl() else 'http'}://{target_host}"


def _save_index_snapshot(engine: str, target_host: str, index_name: str,
                         results_dir: Path) -> None:
    """Save index metadata beside the run that used this resolved index."""
    try:
        base_url = f"{_base_url(target_host)}/{index_name}"
        snapshot = {'index': index_name, 'engine': engine}
        for key, path in [('mapping', '/_mapping'), ('settings', '/_settings'), ('stats', '/_stats')]:
            response = requests.get(f'{base_url}{path}', **_request_kwargs(15))
            snapshot[key] = response.json() if response.ok else {'error': f'HTTP {response.status_code}'}

        results_dir.mkdir(parents=True, exist_ok=True)
        out = results_dir / 'index_snapshot.json'
        out.write_text(json.dumps(snapshot, indent=2))
        logger.info(f'Saved index snapshot for {index_name} to {out}')
    except Exception as e:
        logger.warning(f'Index snapshot failed for {index_name}: {e}')

def _fetch_node_stats(target_host: str, error_callback=None) -> Optional[Dict]:
    """Snapshot _nodes/stats from the OpenSearch cluster via REST API."""
    try:
        url = f"{_base_url(target_host)}/_nodes/stats/jvm,os,process,fs,thread_pool,indices"
        resp = requests.get(url, **_request_kwargs(15))
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logging.getLogger(__name__).warning(f"Could not fetch _nodes/stats: {e}")
        if error_callback is not None:
            error_callback(str(e))
        return None


logger = logging.getLogger(__name__)
# Params consumed by the runner itself — must never be forwarded to OSB as workload
# params because the workload loader raises WorkloadConfigError on unknown parameters.
_RUNNER_ONLY_KEYS = frozenset({'client_timeout', 'ingest_max_attempts'})


class BenchmarkRunner:
    """Executes opensearch-benchmark commands without kubectl dependencies"""
    
    def __init__(self, config_loader: ConfigLoader, results_dir: Optional[str] = None):
        self.config = config_loader
        self.results_dir = Path(results_dir or os.environ.get('RESULTS_DIR', '/results'))
        self.benchmark_home = _BENCHMARK_HOME
        self.datasets_root = _DATASETS_ROOT
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.metrics_collector = None
        self.profiler = AsyncProfiler()
        # Maps job_id -> (Popen process, cancel_event) for active benchmarks
        self._active: Dict[str, tuple] = {}
        self._active_lock = threading.Lock()
        # Callbacks injected by app.py to read/write job state without a circular import.
        # Set via set_job_callbacks() before running any benchmarks.
        self._get_job_fn = None
        self._save_job_fn = None
        # Atomic heap-dump append callback — avoids the read-modify-write race
        # between _check_and_dump_heap and process_batch_job's scenario saves.
        self._append_heap_dump_fn = None

    def set_job_callbacks(self, get_job_fn, save_job_fn) -> None:
        """Inject get_job / save_job from app.py so benchmark_runner can signal
        heap dump requests without importing app.py (which would be circular)."""
        self._get_job_fn = get_job_fn
        self._save_job_fn = save_job_fn

    def set_append_heap_dump_callback(self, append_heap_dump_fn) -> None:
        """Inject the atomic append_heap_dump_request callback from app.py.
        When set, _check_and_dump_heap uses this instead of a full read-modify-write
        so heap_dump_requests are never lost to a concurrent scenario save."""
        self._append_heap_dump_fn = append_heap_dump_fn

    # ── 1. Setup ──────────────────────────────────────────────────────────────

    def _get_run_contexts(
        self,
        job_id: str,
        dataset: str,
        engine: str,
        scenario: str,
        workload_params: Optional[Dict],
    ) -> List[RunContext]:
        """Sync workloads repo and return one fully-resolved RunContext per sweep.

        All param merging and directory creation happens here so the benchmark
        loop just iterates sweeps and executes — no resolution work inline.
        """
        self.config._git_pull_repo(self.config.workloads_dir, 'opensearch-benchmark-workloads')

        dataset_config = self.config.get_dataset_config(dataset)
        target_host    = self.config.get_target_host(engine)
        workload_path  = self.config.get_workload_path(dataset)

        # Base params: common → engine-specific
        base_params = {}
        common_params = dataset_config.get('common_params', {})
        if common_params:
            base_params.update(common_params)
            logger.info(f"Loaded common params: {list(common_params.keys())}")
        engine_params_config = dataset_config.get('engine_params', {})
        cfg_engine = _base_engine(engine)
        if engine_params_config and cfg_engine in engine_params_config:
            base_params.update(engine_params_config[cfg_engine])
            logger.info(f"Loaded engine params for {engine} (config key: {cfg_engine}): {list(engine_params_config[cfg_engine].keys())}")

        # Extract runner-only keys before they can bleed into workload params sent to OSB.
        # username/password are popped to prevent mutation leaking into subsequent calls.
        # client_timeout uses .get() — it is already blocked from ctx.params by _RUNNER_ONLY_KEYS.
        username       = (workload_params or {}).pop('username', None) or os.environ.get('AUTH_USER', 'admin')
        password       = (workload_params or {}).pop('password', None) or os.environ.get('AUTH_PASS', 'admin')
        step_u         = (workload_params or {}).pop('step_username',  '')
        step_p         = (workload_params or {}).pop('step_password',  '')
        pipeline_name  = (workload_params or {}).pop('pipeline_name',  '')
        client_timeout = (workload_params or {}).get('client_timeout', 600)

        # Per-step credentials override the job-level credentials when present.
        # global_u retains the original job-level username for credential-source logging below.
        global_u = username
        if step_u:
            username = step_u
            password = step_p or password

        # ACL tracking — log exactly which credential source won so it is visible
        # in the worker log for every step.
        if step_u:
            logger.info(
                f"[ACL] _get_run_contexts: dataset={dataset} scenario={scenario} "
                f"credential source=STEP step_username={step_u!r}"
            )
        elif global_u != 'admin':
            logger.info(
                f"[ACL] _get_run_contexts: dataset={dataset} scenario={scenario} "
                f"credential source=GLOBAL username={global_u!r}"
            )
        else:
            logger.info(
                f"[ACL] _get_run_contexts: dataset={dataset} scenario={scenario} "
                f"credential source=DEFAULT (admin/admin) — no step_username or global username set"
            )

        # Procedure config: scenario-level params + engine-specific overrides
        # workload_params has already had credentials popped above; use it directly.
        wp               = workload_params or {}
        runtime_sweeps   = wp.pop('parameter_sweeps', None)
        procedure_config = next(
            (p for p in self.config.get_test_procedures(dataset)
             if isinstance(p, dict) and p.get('name') == scenario),
            None
        )
        procedure_base_params = {}
        if procedure_config:
            procedure_base_params = procedure_config.get('params', {}).copy()
            if procedure_base_params:
                logger.info(f"Loaded procedure base params: {list(procedure_base_params.keys())}")
            proc_engine_params = procedure_config.get('engine_params', {})
            cfg_engine = _base_engine(engine)
            if proc_engine_params and cfg_engine in proc_engine_params:
                procedure_base_params.update(proc_engine_params[cfg_engine])
                logger.info(f"Loaded procedure engine params for {engine} (config key: {cfg_engine}): {list(proc_engine_params[cfg_engine].keys())}")

        # Raw sweeps from config or runtime request
        raw_sweeps = runtime_sweeps if runtime_sweeps is not None else (
            procedure_config.get('parameter_sweeps', []) if procedure_config else []
        )
        has_sweeps = bool(raw_sweeps)
        if has_sweeps:
            source = "request" if runtime_sweeps is not None else "config"
            logger.info(f"Found {len(raw_sweeps)} parameter sweeps for '{scenario}' (source: {source})")
        else:
            raw_sweeps = [{}]

        if wp:
            logger.info(f"Runtime params: {list(wp.keys())}")

        # Build one RunContext per sweep — all params resolved, results dir created
        sweeps = []
        for idx, raw_sweep in enumerate(raw_sweeps, 1):
            sweep_params = raw_sweep.get('params', {})
            sweep_dir_name = sweep_directory_name(idx, raw_sweep)
            if sweep_params:
                logger.info(f"Sweep {idx} params: {list(sweep_params.keys())}")
            merged       = {**base_params, **procedure_base_params, **sweep_params}
            final_params = self.config.resolve_workload_params(dataset, merged, workload_params, scenario=scenario)
            final_params = {k: v for k, v in final_params.items() if k not in _RUNNER_ONLY_KEYS}

            if '/' in job_id:
                base = self.results_dir / job_id
                results_dir = base / sweep_dir_name if has_sweeps else base
            else:
                base = self.results_dir / job_id / scenario
                results_dir = base / sweep_dir_name if has_sweeps else base
            results_dir.mkdir(parents=True, exist_ok=True)

            # This comparison's NDCG accumulator normally writes beside the GT
            # file in /datasets/gt, outside the per-scenario results Jenkins
            # copies. Keep each search's summary with its own result artifacts.
            if (pipeline_name in _NDCG_PIPELINES
                    and scenario in ('vector-search', 'bm25-search', 'openrag-hybrid-search')):
                final_params['ndcg_summary_file'] = str(results_dir / 'ndcg-summary.json')

            sweeps.append(RunContext(
                target_host    = target_host,
                workload_path  = workload_path,
                dataset_config = dataset_config,
                params         = final_params,
                sweep_params   = sweep_params,
                results_dir    = results_dir,
                username       = username,
                password       = password,
                client_timeout = client_timeout,
                pipeline_name  = pipeline_name,
            ))

        return sweeps

    # ── 2. Pre-flight ─────────────────────────────────────────────────────────

    def _check_cluster_health(self, target_host: str, retries: int = 30, retry_delay: int = 20) -> bool:
        """Check if OpenSearch cluster is healthy and ready.

        Retries up to `retries` times with `retry_delay` seconds between
        attempts so a transiently red/initializing cluster (e.g. just after
        scale-up) doesn't immediately fail all scenarios.
        """
        url = f"{_base_url(target_host)}/_cluster/health"
        for attempt in range(1, retries + 1):
            try:
                response = requests.get(
                    url,
                    **_request_kwargs(10)
                )
                if response.status_code == 200:
                    health = response.json()
                    status = health.get('status')
                    logger.info(f"Cluster health (attempt {attempt}/{retries}): {status}, nodes: {health.get('number_of_nodes')}")
                    if status in ['green', 'yellow']:
                        return True
                    logger.warning(f"Cluster status is '{status}' — waiting {retry_delay}s before retry")
                else:
                    logger.warning(f"Cluster health check HTTP {response.status_code} (attempt {attempt}/{retries}) — waiting {retry_delay}s")
            except Exception as e:
                logger.warning(f"Cluster health check error (attempt {attempt}/{retries}): {e} — waiting {retry_delay}s")
            if attempt < retries:
                time.sleep(retry_delay)
        logger.error(f"Cluster {target_host} not healthy after {retries} attempts")
        return False

    # ── 3. Per-sweep start ────────────────────────────────────────────────────

    def _start_metrics_collection(
        self, engine: str, target_host: str, sweep_results_dir: Path,
        dataset: str, scenario: str, sweep_idx: int,
    ) -> None:
        if self.metrics_collector is not None:
            if not self._stop_metrics_collection():
                message = (
                    "Previous metrics collection is still running; "
                    "skipping metrics collection for this sweep"
                )
                logger.warning(message)
                try:
                    trace_event(
                        sweep_results_dir,
                        "metrics_collection_skipped",
                        reason="previous_collector_still_running",
                        dataset=dataset,
                        scenario=scenario,
                        sweep=sweep_idx,
                    )
                except Exception:
                    logger.debug("Could not write metrics skipped trace", exc_info=True)
                return
        # Keep metrics best-effort: initialization, tracing, or thread startup
        # must not prevent the benchmark itself from running.
        try:
            collector = MetricsCollector(
                engine=engine, target_host=target_host, results_dir=sweep_results_dir,
                fetch_node_stats=_fetch_node_stats,
            )
            self.metrics_collector = collector
            collector.start(dataset=dataset, scenario=scenario, sweep=sweep_idx)
        except Exception as e:
            logger.warning("Could not start metrics collection: %s", e, exc_info=True)
            try:
                trace_event(
                    sweep_results_dir,
                    "metrics_collection_start_failed",
                    error=str(e),
                    dataset=dataset,
                    scenario=scenario,
                    sweep=sweep_idx,
                )
            except Exception:
                logger.debug("Could not write metrics start failure trace", exc_info=True)

    def _clear_benchmark_logs(self):
        """Clear benchmark log files and reset logging.json before each run."""
        osb_dir = self.benchmark_home / '.osb'
        log_dir = osb_dir / 'logs'

        # Truncate log files so previous run output doesn't bleed into the next run
        for log_name in ("benchmark.log", "http-trace.log"):
            log_path = log_dir / log_name
            try:
                with open(log_path, 'w') as f:
                    f.truncate(0)
                logger.info(f"Cleared {log_name}")
            except FileNotFoundError:
                pass
            except Exception as e:
                logger.warning(f"Could not clear {log_name}: {e}")

        # Delete any patched logging.json and its backup so that if log_level is
        # not set on this run, OSB starts fresh with its built-in default config.
        # (If log_level IS set, the patched config is written right after this.)
        for f in (osb_dir / 'logging.json', osb_dir / 'logging.json.bak'):
            try:
                f.unlink()
                logger.info(f"Removed {f.name}")
            except FileNotFoundError:
                pass
            except Exception as e:
                logger.warning(f"Could not remove {f.name}: {e}")

        # Remove result directories older than 21 days from the PVC.
        # Job IDs are YYYYMMDD-HHMMSS so age is derived directly from the name.
        self._purge_old_results(self.results_dir, max_age_days=21)

    def _purge_old_results(self, results_dir: Path, max_age_days: int = 21) -> None:
        """Delete old job result directories and OSB test-run entries from the PVC."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

        # 1. /results/<job_id>/ — job IDs are YYYYMMDD-HHMMSS, age from name
        deleted, errors = 0, 0
        try:
            for entry in results_dir.iterdir():
                if not entry.is_dir():
                    continue
                try:
                    job_date = datetime.strptime(entry.name[:15], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue  # not a job directory, skip
                if job_date < cutoff:
                    try:
                        shutil.rmtree(entry)
                        logger.info(f"Purged old result dir: {entry.name} ({job_date.date()})")
                        deleted += 1
                    except Exception as e:
                        logger.warning(f"Could not purge {entry.name}: {e}")
                        errors += 1
        except Exception as e:
            logger.warning(f"Error scanning results dir for purge: {e}")
        if deleted:
            logger.info(f"Purged {deleted} result dir(s) older than {max_age_days}d ({errors} errors)")

        # 2. .osb/benchmarks/test-runs/<uuid>/ — UUID-named so use mtime
        test_runs_dir = self.benchmark_home / '.osb' / 'benchmarks' / 'test-runs'
        cutoff_ts = cutoff.timestamp()
        deleted, errors = 0, 0
        try:
            for entry in test_runs_dir.iterdir():
                if not entry.is_dir():
                    continue
                try:
                    if entry.stat().st_mtime < cutoff_ts:
                        shutil.rmtree(entry)
                        deleted += 1
                except Exception as e:
                    logger.warning(f"Could not purge test-run {entry.name}: {e}")
                    errors += 1
        except Exception as e:
            logger.warning(f"Error scanning test-runs dir for purge: {e}")
        if deleted:
            logger.info(f"Purged {deleted} OSB test-run dir(s) older than {max_age_days}d ({errors} errors)")

    def _build_osb_command(
        self,
        ctx: RunContext,
        scenario: str,
        dataset: str,
        engine: str,
    ) -> list:
        """Assemble the opensearch-benchmark CLI command for one sweep."""
        user_tags = {
            'dataset':        dataset,
            'engine':         engine,
            'num_vectors':    ctx.params.get('target_index_num_vectors'),
            'dimension':      ctx.dataset_config.get('dimension'),
            'space_type':     ctx.dataset_config.get('space_type'),
            'query_k':        ctx.params.get('query_k'),
            'hnsw_m':         ctx.params.get('hnsw_m'),
            'ef_search':      ctx.params.get('ef_search'),
            'search_clients': ctx.params.get('search_clients'),
            'method_name':    ctx.params.get('method_name'),
        }
        user_tags_str  = ','.join(f"{k}:{v}" for k, v in user_tags.items() if v is not None)

        cmd = [
            'opensearch-benchmark', 'run',
            '--workload-path',   ctx.workload_path,
            '--target-hosts',    ctx.target_host,
            '--client-options',  f'timeout:{ctx.client_timeout},use_ssl:{str(_use_ssl()).lower()},verify_certs:{str(os.environ.get("VERIFY_CERTS", "false").lower() == "true").lower()},basic_auth_user:{ctx.username},basic_auth_password:{ctx.password}',
            '--test-procedure',  scenario,
            '--kill-running-processes',
            f'--user-tag={user_tags_str}',
        ]

        params_file = ctx.results_dir / 'workload-params.json'
        with open(params_file, 'w') as f:
            json.dump(ctx.params, f, indent=2)
        logger.info(f"Workload params written to: {params_file}")
        logger.info(f"Workload params content:\n{json.dumps(ctx.params, indent=2)}")
        logger.info(f"User tags: {user_tags_str}")
        # ACL tracking — log the username that will appear in --client-options.
        # This is the ground truth of who OSB actually authenticates as.
        logger.info(
            f"[ACL] _build_osb_command: scenario={scenario} "
            f"OSB will authenticate as user={ctx.username!r}"
        )

        cmd.extend(['--workload-params', str(params_file)])
        return cmd

    @contextlib.contextmanager
    def _log_level_override(self, log_level: Optional[str]):
        """Context manager that patches OSB's logging.json for the duration of
        a sweep and restores the original on exit (even if the sweep fails)."""
        benchmark_home  = self.benchmark_home
        log_path        = benchmark_home / '.osb' / 'logging.json'
        backup_path     = benchmark_home / '.osb' / 'logging.json.bak'

        valid_levels = {'debug', 'info', 'warning', 'error'}
        if not log_level or log_level.lower() not in valid_levels:
            if log_level:
                logger.warning(f"Ignoring unknown log_level '{log_level}'; valid: {valid_levels}")
            yield   # no-op — nothing to patch or restore
            return

        patched = False
        try:
            if log_path.exists():
                shutil.copy2(log_path, backup_path)

            level_upper = log_level.upper()
            log_dir     = benchmark_home / '.osb' / 'logs'
            log_dir.mkdir(parents=True, exist_ok=True)
            log_config = {
                "version": 1,
                "formatters": {
                    "normal":  {"format": "%(asctime)s,%(msecs)d %(actorAddress)s/PID:%(process)d %(name)s %(levelname)s %(message)s", "datefmt": "%Y-%m-%d %H:%M:%S", "()": "osbenchmark.log.configure_utc_formatter"},
                    "profile": {"format": "%(asctime)s,%(msecs)d PID:%(process)d %(name)s %(levelname)s %(message)s",                "datefmt": "%Y-%m-%d %H:%M:%S", "()": "osbenchmark.log.configure_utc_formatter"},
                    "trace":   {"format": "%(asctime)s %(message)s", "datefmt": "%Y-%m-%d %H:%M:%S"},
                },
                "filters":  {"isActorLog": {"()": "thespian.director.ActorAddressLogFilter"}},
                "handlers": {
                    "benchmark_log_handler":     {"class": "logging.handlers.WatchedFileHandler", "filename": str(log_dir / "benchmark.log"),  "encoding": "UTF-8", "formatter": "normal",  "filters": ["isActorLog"]},
                    "benchmark_profile_handler": {"class": "logging.FileHandler",                 "filename": str(log_dir / "profile.log"),     "delay": True, "encoding": "UTF-8", "formatter": "profile"},
                    "http_trace_handler":        {"class": "logging.handlers.WatchedFileHandler", "filename": str(log_dir / "http-trace.log"),  "encoding": "UTF-8", "formatter": "trace"},
                },
                "root":    {"handlers": ["benchmark_log_handler"], "level": level_upper},
                "loggers": {
                    "opensearch":         {"handlers": ["benchmark_log_handler"], "level": level_upper, "propagate": False},
                    "opensearchpy.trace": {"handlers": ["http_trace_handler"],    "level": level_upper, "propagate": False},
                    "benchmark.profile":  {"handlers": ["benchmark_profile_handler"], "level": "INFO", "propagate": False},
                },
            }
            with open(log_path, 'w') as f:
                json.dump(log_config, f, indent=2)
            patched = True
            logger.info(f"Logging config patched: level={level_upper}")
            yield
        except Exception as e:
            logger.warning(f"Failed to patch logging.json: {e}")
            yield
        finally:
            if patched:
                try:
                    if backup_path.exists():
                        shutil.move(str(backup_path), str(log_path))
                    else:
                        log_path.unlink(missing_ok=True)
                except Exception as e:
                    logger.warning(f"Failed to restore logging.json: {e}")

    # ── 4. Process lifecycle ──────────────────────────────────────────────────

    def _launch_process(
        self,
        cmd: list,
        env: dict,
        active_key: str,
        cancel_event: Optional[threading.Event],
        results_dir: Path,
    ) -> subprocess.Popen:
        """Launch the opensearch-benchmark subprocess in its own process group,
        register it for cross-Gunicorn-worker cancellation, and write its PGID
        to disk so other workers can kill it if needed."""
        run_dir = Path(os.environ.get('RUN_DIR', str(self.benchmark_home / 'run')))
        run_dir.mkdir(parents=True, exist_ok=True)
        pgid_file = run_dir / f"job_{active_key}.pgid"

        # OSB can emit more than a pipe buffer of progress/errors. Capturing both
        # streams in files prevents the child from blocking while we poll it.
        results_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = results_dir / 'osb-stdout.log'
        stderr_path = results_dir / 'osb-stderr.log'
        for path in (stdout_path, stderr_path):
            path.touch(mode=0o600, exist_ok=True)
            path.chmod(0o600)
        with open(stdout_path, 'w') as stdout_file, open(stderr_path, 'w') as stderr_file:
            proc = subprocess.Popen(
                cmd,
                stdout=stdout_file,
                stderr=stderr_file,
                text=True,
                env=env,
                cwd=str(self.datasets_root),
                start_new_session=True,  # Breaks into its own PGID
            )

        # start_new_session makes the child its own process-group leader. Using
        # its PID avoids a race if a short operation exits before getpgid().
        pgid_file.write_text(str(proc.pid))

        with self._active_lock:
            self._active[active_key] = (proc, cancel_event)

        return proc

    def _poll_until_done(
        self,
        proc: subprocess.Popen,
        cmd: list,
        job_id: str,
        active_key: str,
        target_host: str,
        cancel_event: Optional[threading.Event],
        engine: str = '',
        results_dir: Optional[Path] = None,
        timeout_seconds: int = 86400,
    ) -> subprocess.CompletedProcess:
        """Poll the benchmark subprocess until it finishes, is cancelled, times
        out, or the cluster health watchdog decides to kill it.

        The watchdog uses two separate counters to avoid killing a healthy but
        CPU-busy cluster (e.g. jvector force-merge saturating all cores so the
        Netty HTTP thread pool can't answer /_cluster/health in time):

          red_consecutive  — connection refused/reset (process is dead)
                             → kill after RED_TOLERANCE checks
          busy_consecutive — read timeout (process alive, HTTP thread queued)
                             → kill after BUSY_TOLERANCE checks (extended grace)

        The distinction is made entirely from the exception type raised by the
        HTTP request — no kubectl or external dependencies required.

        When heap usage on any node exceeds HEAP_DUMP_THRESHOLD_PCT a heap dump
        is triggered once per node per run via jcmd inside the opensearch
        container, then copied to results_dir/heap-dumps/.

        Returns a CompletedProcess with the exit code, stdout, and stderr.
        """
        POLL_INTERVAL          = 1.0     # seconds between loop iterations
        HEALTH_INTERVAL        = 60.0    # seconds between cluster health checks
        RED_TOLERANCE          = 5       # consecutive connection failures → kill
        BUSY_TOLERANCE         = 60      # consecutive read timeouts → kill
                                         # 60 × 60 s = 60 min grace; the 24-hour hard limit
                                         # is the real backstop for CPU-bound work like
                                         # jvector force-merge (final graph build can take
                                         # 2-4 h on small nodes for a 1.67M-vector shard)
        HEAP_DUMP_THRESHOLD_PCT = 95     # trigger a heap dump when any node exceeds this

        started_at         = time.monotonic()
        health_elapsed     = 0.0
        red_consecutive    = 0
        busy_consecutive   = 0
        heap_dumped_nodes: set = set()   # guard: at most one dump per node per run
        run_dir            = Path(os.environ.get('RUN_DIR', str(self.benchmark_home / 'run')))
        pgid_file          = run_dir / f"job_{active_key}.pgid"
        termination_reason = ''

        try:
            while proc.poll() is None:
                if cancel_event and cancel_event.is_set():
                    logger.info(f"Job {job_id}: cancel requested — killing process tree.")
                    _kill_proc_group(proc)
                    break

                if time.monotonic() - started_at >= timeout_seconds:
                    termination_reason = f'Exceeded scenario deadline ({timeout_seconds}s)'
                    logger.warning(f"Job {job_id}: {termination_reason} — killing process tree.")
                    _kill_proc_group(proc)
                    break

                health_elapsed += POLL_INTERVAL
                if health_elapsed >= HEALTH_INTERVAL:
                    health_elapsed = 0.0

                    # ── Heap-dump check ────────────────────────────────────────
                    # Requires the atomic append callback (preferred) or at minimum
                    # the legacy get/save pair so _check_and_dump_heap can persist
                    # the signal.
                    if engine and results_dir and (
                        self._append_heap_dump_fn or
                        (self._get_job_fn and self._save_job_fn)
                    ):
                        self._check_and_dump_heap(
                            target_host, engine, results_dir,
                            heap_dumped_nodes, HEAP_DUMP_THRESHOLD_PCT, job_id,
                        )

                    status, timed_out = self._poll_cluster_health(target_host)
                    if status in ('green', 'yellow'):
                        red_consecutive  = 0
                        busy_consecutive = 0
                    elif timed_out:
                        # Read timeout: the TCP connection was accepted but no response
                        # arrived within the window. The process is alive but its HTTP
                        # threads are CPU-starved (e.g. jvector graph build monopolising
                        # all cores). Use the longer busy tolerance.
                        busy_consecutive += 1
                        red_consecutive   = 0
                        logger.warning(
                            f"Job {job_id}: cluster health timed out (HTTP thread busy) "
                            f"— waiting... ({busy_consecutive}/{BUSY_TOLERANCE})"
                        )
                        if busy_consecutive >= BUSY_TOLERANCE:
                            termination_reason = 'Killed: cluster HTTP unresponsive (read timeout)'
                            logger.error(
                                f"Job {job_id}: cluster HTTP unresponsive for "
                                f"{busy_consecutive} consecutive checks — killing benchmark process."
                            )
                            _kill_proc_group(proc)
                            break
                    else:
                        # Connection refused/reset or other hard error: process is dead.
                        busy_consecutive  = 0
                        red_consecutive  += 1
                        logger.warning(
                            f"Job {job_id}: cluster health is '{status}' (connection failed) "
                            f"({red_consecutive}/{RED_TOLERANCE} consecutive checks)"
                        )
                        if red_consecutive >= RED_TOLERANCE:
                            termination_reason = 'Killed: cluster went red during execution'
                            logger.error(
                                f"Job {job_id}: cluster has been unreachable for "
                                f"{red_consecutive} consecutive checks — killing benchmark process."
                            )
                            _kill_proc_group(proc)
                            break

                time.sleep(POLL_INTERVAL)

            proc.wait()
            stdout = (results_dir / 'osb-stdout.log').read_text(errors='replace') if results_dir else ''
            stderr = (results_dir / 'osb-stderr.log').read_text(errors='replace') if results_dir else ''
            if termination_reason:
                stderr = f'{stderr}\n{termination_reason}'
            return subprocess.CompletedProcess(
                cmd, -1 if termination_reason else proc.returncode, stdout, stderr
            )

        finally:
            # Always clean up the PGID file and deregister the process
            if pgid_file.exists():
                try:
                    pgid_file.unlink()
                except Exception:
                    pass
            with self._active_lock:
                self._active.pop(active_key, None)

    def _poll_cluster_health(self, target_host: str) -> tuple:
        """Single non-retrying cluster health check used by the mid-run watchdog.

        Returns (status, timed_out) where:
          status    — 'green'/'yellow'/'red' or None if unreachable
          timed_out — True if the failure was a read timeout (process alive but
                      HTTP thread busy), False if connection was refused/reset
                      (process likely dead)
        """
        try:
            response = requests.get(
                f"{_base_url(target_host)}/_cluster/health",
                **_request_kwargs(10),
            )
            if response.status_code == 200:
                return response.json().get('status'), False
            return None, False
        except requests.exceptions.ReadTimeout:
            return None, True   # TCP connected, HTTP thread didn't respond in time
        except Exception:
            return None, False  # connection refused, reset, DNS failure, etc.

    # ── 5. Post-sweep cleanup ─────────────────────────────────────────────────

    def _save_server_stats(
        self,
        sweep_results_dir: Path,
        start_time: datetime,
        end_time: datetime,
        target_host: str,
        stats_before: Optional[Dict],
    ) -> None:
        """Diff node stats before/after and write server_stats.json."""
        stats_after = _fetch_node_stats(target_host)
        if stats_before and stats_after:
            try:
                server_stats = {
                    'captured_at_start': start_time.isoformat(),
                    'captured_at_end':   end_time.isoformat(),
                    'node_deltas':       diff_node_stats(stats_before, stats_after),
                    'snapshots':         {'before': stats_before, 'after': stats_after},
                }
                with open(sweep_results_dir / 'server_stats.json', 'w') as f:
                    json.dump(server_stats, f, indent=2)
            except Exception as e:
                logger.warning(f"Failed to save server_stats: {e}")

    def _stop_metrics_collection(self) -> bool:
        if self.metrics_collector is None:
            return True
        try:
            if self.metrics_collector.stop():
                self.metrics_collector = None
                return True
        except Exception as e:
            logger.warning("Could not stop metrics collection cleanly: %s", e, exc_info=True)
        return False

    def _start_profiling(self, engine: str, results_dir: Path, duration: int = 60) -> None:
        self.profiler.start(engine, results_dir, duration)

    def _check_and_dump_heap(
        self,
        target_host: str,
        engine: str,
        results_dir: Path,
        dumped_nodes: set,
        threshold_pct: int,
        job_id: str,
    ) -> None:
        """Check heap usage on all nodes; signal Jenkins to collect a heap dump
        for any node that exceeds threshold_pct and has not already been dumped
        this run.

        Uses self._append_heap_dump_fn (preferred — atomic under db_lock) or falls
        back to self._get_job_fn / self._save_job_fn when the atomic callback is not
        set. Errors are logged as warnings — a failed signal never affects the run.
        """
        stats = _fetch_node_stats(target_host)
        if not stats:
            return

        namespace = get_os_namespace(engine)

        # job_id may be a nested path like "20260917-024756-71a65b16/jvector/scenario"
        # — the top-level job key is the first segment.
        job_key = job_id.split('/')[0]

        for node_id, node in stats.get('nodes', {}).items():
            node_name = node.get('name', node_id)
            heap_pct  = node.get('jvm', {}).get('mem', {}).get('heap_used_percent', 0)

            if heap_pct < threshold_pct or node_name in dumped_nodes:
                continue

            logger.warning(
                f"[heap-dump] Job {job_id}: node {node_name!r} heap at {heap_pct}% "
                f"(>= {threshold_pct}%) — signalling Jenkins to collect heap dump"
            )
            dumped_nodes.add(node_name)  # mark before writing so a slow write isn't re-triggered

            entry = {'node': node_name, 'namespace': namespace, 'heap_pct': heap_pct}

            if self._append_heap_dump_fn:
                # Preferred path: atomic append under db_lock in app.py.
                # Avoids the race where process_batch_job's concurrent save_job call
                # overwrites heap_dump_requests with a stale copy that lacks this entry.
                try:
                    self._append_heap_dump_fn(job_key, entry)
                except Exception as e:
                    logger.warning(f"[heap-dump] Could not save heap dump request for {node_name}: {e}")
            else:
                # Fallback: full read-modify-write (original behaviour).
                try:
                    job_data = self._get_job_fn(job_key)
                    if job_data is None:
                        continue
                    job_data.setdefault('heap_dump_requests', []).append(entry)
                    self._save_job_fn(job_key, job_data)
                except Exception as e:
                    logger.warning(f"[heap-dump] Could not save heap dump request for {node_name}: {e}")

    def _stop_profiling(self) -> None:
        self.profiler.stop()

    def _add_run_context(self, test_run_data: Dict[str, Any], ctx: 'RunContext') -> Dict[str, Any]:
        """
        Inject live run context into test_run.json so each result file is
        self-describing: who ran it, against what, and what the index contained.

        All values come directly from the RunContext resolved at job submission
        time — no static data, no ACL file parsing.

        visible_doc_count is fetched as the same user that ran the benchmark so
        for DLS users it reflects the DLS-filtered doc count, not the total index
        size. Falls back to None if the cluster is unreachable — does NOT fail
        the run.

        run_context is only written for ACL pipelines (pipeline name starts with "acl-").
        Non-ACL runs are returned unchanged.
        """
        if ctx is None:
            return test_run_data

        if not ctx.pipeline_name.startswith('acl-'):
            return test_run_data

        try:
            params = ctx.params or {}

            index = params.get('target_index_name') or ''

            visible_doc_count = None
            if index:
                try:
                    url  = f"{_base_url(ctx.target_host)}/{index}/_count"
                    resp = requests.post(
                        url,
                        auth=(ctx.username, ctx.password),
                        verify=False,
                        timeout=10,
                        json={"query": {"match_all": {}}},
                    )
                    if resp.status_code == 200:
                        visible_doc_count = resp.json().get('count')
                    else:
                        logger.warning(
                            f"[run_context] _count returned HTTP {resp.status_code} "
                            f"for index={index!r} user={ctx.username!r}"
                        )
                except Exception as e:
                    logger.warning(
                        f"[run_context] Could not fetch _count for index={index!r} "
                        f"user={ctx.username!r}: {e}"
                    )

            space_type = (
                params.get('target_index_space_type')
                or (ctx.dataset_config or {}).get('space_type', '')
            )

            test_run_data['run_context'] = {
                'username':                    ctx.username,
                'index':                       index,
                'engine':                      params.get('engine', ''),
                'space_type':                  space_type,
                'query_k':                     params.get('query_k'),
                'hnsw_ef_search':              params.get('hnsw_ef_search'),
                'search_clients':              params.get('search_clients'),
                'num_vectors':                 params.get('num_vectors'),
                'visible_doc_count':           visible_doc_count,
                'target_host':                 ctx.target_host,
            }

            logger.info(
                f"[run_context] user={ctx.username!r} index={index!r} "
                f"visible_doc_count={visible_doc_count}"
            )

        except Exception as e:
            logger.error(f"Error adding run_context to test_run.json: {e}")

        return test_run_data



    def _download_artifacts(self, console_output: str, target_dir: Path,
                            ctx: 'RunContext' = None, stderr: str = ''):
        """
        Download benchmark artifacts from opensearch-benchmark home directory.
        Extracts test_run.json and benchmark.log from the benchmark execution.

        If the OSB benchmark.log is empty (e.g. OSB crashed before writing
        anything), falls back to writing stdout+stderr so the UI always has
        something to show.
        """
        BENCHMARK_HOME = self.benchmark_home
        
        # Regex match UUIDs for the target test execution run
        uuid_pattern = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
        match = re.search(uuid_pattern, console_output)
        
        if match:
            run_id = match.group(0)
            remote_json_path = f"{BENCHMARK_HOME}/.osb/benchmarks/test-runs/{run_id}/test_run.json"
            
            try:
                # Read the test_run.json file
                with open(remote_json_path, 'r') as f:
                    test_run_data = json.load(f)
                
                # Enhance with live run context metadata
                test_run_data = self._add_run_context(test_run_data, ctx)
                
                # Save to results directory
                (target_dir / "test_run.json").write_text(json.dumps(test_run_data, indent=2), encoding="utf-8")
                logger.info(f"Downloaded test_run.json for run {run_id}")
            except FileNotFoundError:
                logger.warning(f"test_run.json not found at {remote_json_path}")
            except Exception as e:
                logger.error(f"Error downloading test_run.json: {e}")
        else:
            logger.warning("Could not find run UUID in benchmark output")
        
        # Move benchmark.log into the results directory using a filesystem rename
        # so the full file is preserved without ever loading it into Python memory.
        # This avoids OOMKill when debug logging produces multi-GB log files.
        # _clear_benchmark_logs() will recreate a fresh empty file before the next run.
        log_src = Path(f"{BENCHMARK_HOME}/.osb/logs/benchmark.log")
        log_dst = target_dir / "benchmark.log"
        moved = False
        try:
            if log_src.exists() and log_src.stat().st_size > 0:
                shutil.move(str(log_src), str(log_dst))
                logger.info(f"Moved benchmark.log ({log_dst.stat().st_size / 1024 / 1024:.1f} MB)")
                moved = True
        except Exception as e:
            logger.error(f"Error moving benchmark.log: {e}")

        # If the log is missing or empty (fast crash / pre-launch failure), fall back
        # to writing stdout+stderr so the UI always has something to show.
        if not moved:
            fallback_parts = []
            if console_output and console_output.strip():
                fallback_parts.append("=== stdout ===\n" + console_output)
            if stderr and stderr.strip():
                fallback_parts.append("=== stderr ===\n" + stderr)
            if fallback_parts:
                log_dst.write_text('\n'.join(fallback_parts), encoding="utf-8")
                logger.info("benchmark.log was empty — writing stdout/stderr fallback")

    # ── 6. Aggregation ────────────────────────────────────────────────────────

    def _aggregate_results(
        self,
        all_results: list,
        job_id: str,
    ) -> Dict[str, Any]:
        """Collapse per-sweep results into a single job-level summary dict."""
        failed_sweeps    = [r for r in all_results if r.get('status') == 'failed']
        cancelled_sweeps = [r for r in all_results if r.get('status') == 'cancelled']
        total_duration   = sum(r.get('duration_seconds', 0) for r in all_results)

        if cancelled_sweeps:
            overall_status = 'cancelled'
        elif failed_sweeps:
            overall_status = 'partial_failure' if len(failed_sweeps) < len(all_results) else 'failed'
        else:
            overall_status = 'completed'

        return {
            'status':             overall_status,
            'total_sweeps':       len(all_results),
            'successful_sweeps':  len(all_results) - len(failed_sweeps) - len(cancelled_sweeps),
            'failed_sweeps':      len(failed_sweeps),
            'cancelled_sweeps':   len(cancelled_sweeps),
            'total_duration_seconds': total_duration,
            'results_dir':        str(self.results_dir / job_id),
            'sweep_results':      all_results,
        }

    # ── Public methods ────────────────────────────────────────────────────────

    def cancel(self, job_id: str) -> None:
        """Signal cancellation for job_id: set its event and kill its running process group."""
        with self._active_lock:
            entry = self._active.get(job_id)
        if entry is None:
            return
        proc, event = entry
        if event is not None:
            event.set()
        _kill_proc_group(proc)

    def validate_benchmark_request(
        self,
        dataset: str,
        engine: str,
        scenario: str
    ) -> Optional[str]:
        """
        Validate benchmark request parameters
        
        Returns:
            Error message if invalid, None if valid
        """
        # Check if dataset exists
        dataset_config = self.config.get_dataset_config(dataset)
        if not dataset_config:
            return f"Dataset '{dataset}' not found in configuration"
        
        # Check if engine is supported for this dataset.
        # Use the base engine name so "jvector-acl" matches the "jvector" entry in datasets.yaml.
        engine_params = dataset_config.get('engine_params', {})
        param_files = dataset_config.get('param_files', {})
        cfg_engine = _base_engine(engine)
        if cfg_engine not in engine_params and cfg_engine not in param_files:
            available_engines = list(engine_params.keys()) if engine_params else list(param_files.keys())
            available = ', '.join(available_engines)
            return f"Engine '{engine}' not supported for dataset '{dataset}'. Available: {available}"
        
        return None  # Valid — filesystem checks happen at execution time on the worker

    def run_benchmark(
        self,
        dataset: str,
        engine: str,
        scenario: str = 'search',
        job_id: Optional[str] = None,
        enable_profiling: bool = False,
        profiling_duration: int = 60,
        enable_metrics: bool = True,
        workload_params: Optional[Dict[str, Any]] = None,
        cancel_event: Optional[threading.Event] = None,
        log_level: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute a benchmark scenario across all parameter sweeps."""
        try:
            if job_id is None:
                job_id = str(uuid.uuid4())

            sweeps     = self._get_run_contexts(job_id, dataset, engine, scenario, workload_params)
            env        = {**os.environ, 'TERM': 'dumb', 'BENCHMARK_HOME': str(self.benchmark_home)}
            active_key = job_id.split('/')[0] if '/' in job_id else job_id

            run_root = self.results_dir / job_id
            trace_event(run_root, "run_started", job_id=job_id, dataset=dataset,
                         engine=engine, scenario=scenario, sweeps=len(sweeps),
                         metrics_enabled=enable_metrics,
                         profiling_enabled=enable_profiling)

            all_results = []
            for idx, ctx in enumerate(sweeps, 1):
                if cancel_event and cancel_event.is_set():
                    logger.info(f"Job {job_id}: cancellation requested before sweep {idx}")
                    trace_event(run_root, "run_cancelled_before_sweep", sweep=idx)
                    break

                logger.info(f"Running sweep {idx}/{len(sweeps)}: dataset={dataset}, engine={engine}, scenario={scenario}")
                trace_event(ctx.results_dir, "sweep_started", job_id=job_id,
                             dataset=dataset, engine=engine, scenario=scenario,
                             sweep=idx, resolved_param_keys=sorted(ctx.params))

                if not self.config.seed_gcs_cache_files(dataset, ctx.params):
                    trace_event(ctx.results_dir, "sweep_failed", phase="seed_dataset_cache",
                                 error="Failed to seed required GCS cache files")
                    trace_event(run_root, "run_finished", status="failed",
                                 failed_phase="seed_dataset_cache", sweep=idx)
                    return {
                        'status': 'failed',
                        'error': f'Failed to seed required GCS cache files for sweep {idx}.',
                    }

                if ctx.dataset_config and not self.config.download_dataset_files(dataset, ctx.params):
                    trace_event(ctx.results_dir, "sweep_failed", phase="download_dataset",
                                 error="Failed to download dataset files")
                    trace_event(run_root, "run_finished", status="failed",
                                 failed_phase="download_dataset", sweep=idx)
                    return {'status': 'failed', 'error': f'Failed to download dataset files for sweep {idx}.'}

                logger.info(f"Checking cluster health for {engine}...")
                cluster_healthy = self._check_cluster_health(ctx.target_host)
                trace_event(ctx.results_dir, "cluster_health_checked", healthy=cluster_healthy)
                if not cluster_healthy:
                    trace_event(ctx.results_dir, "sweep_failed", phase="cluster_health",
                                 error="Cluster is not ready")
                    all_results.append({
                        'status': 'failed', 'error': f'Cluster {ctx.target_host} is not ready.',
                        'exit_code': -1, 'sweep_index': idx, 'sweep_params': ctx.sweep_params,
                        'results_dir': str(ctx.results_dir),
                    })
                    continue

                if enable_metrics:
                    self._start_metrics_collection(engine, ctx.target_host, ctx.results_dir, dataset, scenario, idx)
                else:
                    trace_event(ctx.results_dir, "metrics_collection_skipped", reason="disabled_for_run")
                if enable_profiling:
                    self._start_profiling(engine, ctx.results_dir, profiling_duration)

                self._clear_benchmark_logs()
                cmd = self._build_osb_command(ctx, scenario, dataset, engine)
                logger.info(f"Command: {' '.join(cmd)}")
                trace_event(ctx.results_dir, "benchmark_process_starting",
                             executable=cmd[0], procedure=scenario,
                             workload_path=ctx.workload_path,
                             workload_params_file=str(ctx.results_dir / "workload-params.json"))

                start_time   = datetime.utcnow()
                stats_before = _fetch_node_stats(ctx.target_host)
                result       = None

                with self._log_level_override(log_level):
                    try:
                        with RunTrace(ctx.results_dir, job_id=job_id, dataset=dataset,
                                      engine=engine, scenario=scenario, sweep=idx) as trace:
                            with trace.span("benchmark_process", procedure=scenario):
                                proc = self._launch_process(cmd, env, active_key, cancel_event, ctx.results_dir)
                                result = self._poll_until_done(
                                    proc, cmd, job_id, active_key, ctx.target_host, cancel_event,
                                    engine=engine, results_dir=ctx.results_dir,
                                    timeout_seconds=_scenario_timeout_seconds(scenario, ctx.params),
                                )
                            trace.event("benchmark_process_finished",
                                        exit_code=result.returncode if result else None)
                    finally:
                        end_time = datetime.utcnow()
                        self._save_server_stats(ctx.results_dir, start_time, end_time, ctx.target_host, stats_before)
                        self._stop_metrics_collection()
                        self._stop_profiling()

                duration = (end_time - start_time).total_seconds()

                if result is None:
                    trace_event(ctx.results_dir, "sweep_failed", phase="benchmark_process",
                                 error="Process failed to initialize")
                    all_results.append({
                        'status': 'failed', 'error': 'Process failed to initialize',
                        'sweep_index': idx, 'sweep_params': ctx.sweep_params,
                        'results_dir': str(ctx.results_dir),
                    })
                    continue

                self._download_artifacts(result.stdout, ctx.results_dir, ctx, stderr=result.stderr)
                trace_event(ctx.results_dir, "artifacts_collected",
                             test_run=(ctx.results_dir / "test_run.json").exists(),
                             benchmark_log=(ctx.results_dir / "benchmark.log").exists(),
                             metrics_file=(ctx.results_dir / "k8s_metrics.json").exists())

                sweep_status = _sweep_status(result.returncode, cancel_event)
                is_cancelled = sweep_status == 'cancelled'
                validation_error = None
                if (sweep_status == 'completed'
                        and ctx.pipeline_name in _NDCG_PIPELINES
                        and scenario in ('vector-search', 'bm25-search', 'openrag-hybrid-search')):
                    validation_error = (_merge_ndcg_parts(ctx.workload_path, ctx.results_dir)
                                        or _validate_ndcg_search_artifacts(ctx.results_dir))
                    if validation_error:
                        sweep_status = 'failed'
                        logger.error('NDCG search result validation failed: %s', validation_error)
                # Snapshot from this sweep's resolved RunContext, so telemetry
                # uses the same index name and output directory as the OSB run.
                if result.returncode == 0 and not is_cancelled:
                    index_name = ctx.params.get('target_index_name') or ctx.params.get('index')
                    if index_name:
                        _save_index_snapshot(engine, ctx.target_host, index_name, ctx.results_dir)

                sweep_result = {
                    'status':           sweep_status,
                    'exit_code':        result.returncode,
                    'duration_seconds': duration,
                    'started_at':       start_time.isoformat(),
                    'completed_at':     end_time.isoformat(),
                    'results_dir':      str(ctx.results_dir),
                    'sweep_index':      idx,
                    'sweep_params':     ctx.sweep_params,
                    'command':          ' '.join(cmd),
                    'stdout_tail':      result.stdout[-5000:] if result.stdout else '',
                    'stderr_tail':      result.stderr[-5000:] if result.stderr else '',
                }
                if validation_error:
                    sweep_result['error'] = validation_error
                all_results.append(sweep_result)
                trace_event(ctx.results_dir, "sweep_finished",
                             status=sweep_status,
                             exit_code=result.returncode, duration_seconds=duration)

                if is_cancelled:
                    _kill_proc_group(proc)
                    break

            summary = self._aggregate_results(all_results, job_id)
            trace_event(run_root, "run_finished", status=summary.get("status"),
                         total_sweeps=summary.get("total_sweeps"),
                         failed_sweeps=summary.get("failed_sweeps"),
                         cancelled_sweeps=summary.get("cancelled_sweeps"))
            return summary

        except Exception as e:
            logger.error(f"Benchmark execution error: {e}", exc_info=True)
            trace_job_id = job_id if job_id is not None else str(uuid.uuid4())
            trace_event(self.results_dir / trace_job_id, "run_failed", phase="benchmark_execution",
                         error=str(e))
            return {'status': 'error', 'error': str(e)}

    def _resolve_target_host(self, engine: str) -> str:
        """Return the target host for *engine* from config."""
        return self.config.get_target_host(engine)
