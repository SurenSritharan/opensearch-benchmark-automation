#!/usr/bin/env bash
# Read a finished 500k job from the worker PVC. No OpenSearch cluster is needed.
set -euo pipefail

if [[ $# -ne 2 || ! "$1" =~ ^[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$ ]]; then
    echo "Usage: $0 JOB_ID OUTPUT_DIR" >&2
    exit 2
fi

job_id=$1
destination=$2
namespace=${API_NAMESPACE:-benchmark-api-develop}
worker=opensearch-benchmark-worker-jvector
pod=${worker}-0
mkdir -p "$destination"

replicas=$(kubectl get statefulset "$worker" -n "$namespace" -o jsonpath='{.spec.replicas}')
started_worker=false
cleanup() {
    if [[ "$started_worker" == true ]]; then
        kubectl scale statefulset "$worker" --replicas=0 -n "$namespace" >&2
    fi
}
trap cleanup EXIT
if [[ "$replicas" == 0 ]]; then
    # The Jenkins post block uses this marker if the shell is interrupted before
    # its EXIT trap can return the worker to zero replicas.
    touch ndcg-recovery-worker-started
    kubectl scale statefulset "$worker" --replicas=1 -n "$namespace" >&2
    started_worker=true
fi
kubectl rollout status "statefulset/$worker" -n "$namespace" --timeout=1200s >&2

# The Python program emits counts and paths only, never query text or credentials.
kubectl exec -i -n "$namespace" "$pod" -c worker -- python3 -I - "$job_id" <<'PY' > "$destination/diagnostic.json"
import json
import sys
from pathlib import Path

job_id = sys.argv[1]
root = Path('/results') / job_id / 'jvector'
# The dataset's queries_file is relative ("gt/..."), and OSB runs with cwd=/datasets,
# so the file normally lives in /datasets/gt. The older path is checked as a fallback.
query_candidates = [
    Path('/datasets/gt/cohere-msmarco-v21-500k-gt.json'),
    Path('/datasets/opensearch-benchmark/gt/cohere-msmarco-v21-500k-gt.json'),
]
query_file = next((p for p in query_candidates if p.is_file()), query_candidates[0])
report = {'job_id': job_id, 'result_directory_exists': root.is_dir(),
          'query_file_checked': [str(p) for p in query_candidates],
          'query_file_used': str(query_file) if query_file.is_file() else None,
          'query_file_exists': query_file.is_file(), 'scenarios': {}}
if query_file.is_file():
    try:
        payload = json.loads(query_file.read_text())
        queries = payload.get('queries', [])
        report['queries_total'] = len(queries)
        report['queries_with_qrels'] = sum(bool(q.get('qrels')) for q in queries)
    except (OSError, ValueError, TypeError) as error:
        report['query_file_error_type'] = type(error).__name__
if root.is_dir():
    for scenario in sorted(root.glob('*search*')):
        if not scenario.is_dir():
            continue
        summary = scenario / 'ndcg-summary.json'
        parts = sorted(scenario.glob('ndcg-summary.p*.json'))
        item = {'summary_exists': summary.is_file(), 'part_count': len(parts),
                'test_run_exists': (scenario / 'test_run.json').is_file()}
        if summary.is_file():
            try:
                data = json.loads(summary.read_text())
                item['queries_scored'] = data.get('queries_scored')
                item['judged_queries'] = data.get('judged_queries')
            except (OSError, ValueError, TypeError) as error:
                item['summary_error_type'] = type(error).__name__
        report['scenarios'][scenario.name] = item
print(json.dumps(report, indent=2))
PY

echo "Evidence saved to $destination" >&2
