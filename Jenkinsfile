pipeline {
    // Unified Jenkinsfile — works on main, develop, and any feature/pipeline branch.
    //
    // Branch → environment mapping (resolved at runtime by getNamespace()):
    //   main / test-prod/*  → os-<engine>          in benchmark-api
    //   any other branch    → os-develop-<engine>   in benchmark-api-develop
    //
    // Namespace convention:
    //   os-<engine>              prod standard   (e.g. os-jvector, os-faiss, os-lucene)
    //   os-develop-<engine>      develop         (e.g. os-develop-jvector)
    //   os-<engine>-<pipeline>   prod isolated   (e.g. os-jvector-acl)
    //
    // The namespace must exist in GKE and have a RoleBinding in jenkins-agent-rbac.yaml.
    //
    // Adding a new isolated pipeline (e.g. ACL):
    //   1. Create GKE namespace: kubectl create namespace os-jvector-acl
    //   2. Add RoleBinding in jenkins-agent-rbac.yaml and re-apply it
    //   3. Create a separate Jenkins job pointing at this Jenkinsfile (own disableConcurrentBuilds)
    //   4. Set ENGINE_TARGET = jvector-acl in that job's default parameters
    //   No changes to this Jenkinsfile required.
    //
    // Set FORCE_PROD=true to force a develop-branch build to target the prod clusters.
    //
    // Multi-engine behaviour:
    //   prod  (isProd=true)  → engines run in PARALLEL   (fast, independent clusters)
    //   develop (isProd=false) → engines run SEQUENTIALLY (shared dev resources)
    //
    // Prerequisites on the Jenkins node: kubectl, curl, jq, bash
    // Kubeconfig is sourced from the gke-kubeconfig Secret file credential.
    agent any

    parameters {
        text(
            name: 'WAIT_FOR_JOBS',
            defaultValue: '',
            description: 'Newline-separated list of Jenkins job names to wait for before starting. The pipeline will block until all listed jobs finish. Leave blank to skip.'
        )
        string(
            name: 'DESCRIPTION',
            defaultValue: '',
            description: 'Optional: free-text note describing this run (e.g. what you are testing). Shown as the build description in Jenkins.'
        )
        choice(
            name: 'PIPELINE',
            choices: [
                // ── ACL benchmark sweep (run all variants in one job) ──────
                'acl-sweep-1m',
                'acl-sweep-5m',
                'acl-sweep-10m',
                // ── ACL individual persona pipelines (search-only) ────────
                'acl-unrestricted',
                'acl-role-group',
                'acl-group-only',
                'acl-group-name',
                'acl-role-only',
                'acl-name-only',
                'acl-group-sensitive',
                'acl-ultrastrict',
                'acl-ultrastrict-narrow',
                'acl-ultrastrict-micro',
                'acl-ultrastrict-fixed',
                // ── Standard non-ACL pipelines ────────────────────────────
                'complete',
                'search-all',
                'search-compare',
                'dev-compare',
                'complete-5m-profile-ingest',
                'search-all-overquery',
                'openai-large-5m',
                'overquery-5m-k10',
                'search-1m',
                'search-5m',
                'complete-1m',
                'complete-5m',
                'complete-8m',
                'complete-1m-profile-ingest',
                'msmarco-jvector-hq-build',
                'msmarco-jvector-hq-full',
                'msmarco-jvector-hq-search',
                'msmarco-jvector-index-sweep-1m',
                'msmarco-jvector-index-sweep-auto-1m',
                'parquet-50k',
                'parquet-1m',
                'dbpedia-parquet-50k',
                'dbpedia-parquet-500k',
                'dbpedia-parquet-1m',
                'neural-search-quora',
                'neural-search-quora-semantic',
                'complete-5m-test',
                'bulk-ingest-and-search',
                'bulk-ingest-and-search-refresh-sweep-1m.json',
                //Created for comparison with sequential vs parallel runs
                'sequential',
                'parallel',
            ],
            description: 'Pipeline to run. Corresponds to a file in the pipelines/ directory.'
        )
        string(
            name: 'PIPELINE_OVERRIDE',
            defaultValue: '',
            description: 'Optional: name of any pipeline in pipelines/ (overrides the choice above). Must exist as pipelines/<name>.json.'
        )
        string(
            name: 'RECOVER_NDCG_JOB_ID',
            defaultValue: '',
            description: 'Optional: inspect an existing 500k JVector job on the worker PVC. Skips all benchmark and OpenSearch cluster stages.'
        )
        choice(
            name: 'ENGINE_TARGET',
            choices: ['all', 'jvector', 'faiss', 'lucene'],
            description: 'Engine to run. ACL pipelines always target jvector-acl automatically — this selector is ignored for acl-* pipelines.'
        )
        booleanParam(
            name: 'FORCE_PROD',
            defaultValue: false,
            description: 'Force this build to target prod clusters (os-<engine> / benchmark-api) regardless of branch. Useful on develop for hotfix validation.'
        )
        string(
            name: 'API_URL',
            defaultValue: '',
            description: 'Base URL of the benchmark cloud service API. Leave blank to use the branch default (prod: http://34.132.114.18, develop: http://136.116.139.175).'
        )
        booleanParam(
            name: 'SCALE_CLUSTERS',
            defaultValue: true,
            description: 'Scale up engine clusters + benchmark workers before benchmarking and scale them down afterwards.'
        )
        booleanParam(
            name: 'REDEPLOY_CLUSTERS',
            defaultValue: false,
            description: 'Re-deploy OpenSearch clusters before benchmarking (applies OPENSEARCH_VERSION). Implies scale-up.'
        )
        string(
            name: 'OPENSEARCH_VERSION',
            defaultValue: '3.7.0',
            description: 'OpenSearch version to deploy (used when REDEPLOY_CLUSTERS is true, or on first-time deploy). Use 3.5.0.2 for baseline, 3.6.0 for Derived Source, 3.7.0 for latest, 3.8.0 for NVQ. Use a -dev suffix with a GHE tag (e.g. 3.8.0-dev_pr754) for custom jvector builds.'
        )
        string(
            name: 'OSB_BRANCH',
            defaultValue: 'main',
            description: 'Branch of opensearch-benchmark to clone on the worker pod. Use "develop" to test pre-release benchmark changes.'
        )
        string(
            name: 'OSB_WORKLOADS_BRANCH',
            defaultValue: 'main',
            description: 'Branch of opensearch-benchmark-workloads to clone on the worker pod. Use a feature branch to test workload changes.'
        )
        string(
            name: 'NUM_DATA_REPLICAS',
            defaultValue: '',
            description: 'Number of OpenSearch data node replicas. Leave blank to use the namespace default (develop=1, prod=3). Set to 3 on a develop namespace for a full-scale test.'
        )
        booleanParam(
            name: 'DELETE_PVCS',
            defaultValue: false,
            description: 'Delete PVCs during re-deploy — destroys all indexed data. Only applies when REDEPLOY_CLUSTERS is true.'
        )
        booleanParam(
            name: 'SKIP_SCALE_DOWN',
            defaultValue: false,
            description: 'Skip post-run scale-down so clusters and workers stay up for investigation.'
        )
        choice(
            name: 'LOG_LEVEL',
            choices: ['', 'debug', 'info', 'warning', 'error'],
            description: 'opensearch-benchmark log level. Leave blank to use the pipeline default. Set to "debug" for verbose OSB internal logging.'
        )
        booleanParam(
            name: 'ENABLE_PROFILING',
            defaultValue: false,
            description: 'Enable profiling to capture CPU profiling and flame graphs.'
        )
        string(
            name: 'PROFILING_DURATION',
            defaultValue: '60',
            description: 'Duration in seconds for async-profiler sampling (used when ENABLE_PROFILING is true).'
        )
        string(
            name: 'STATS_INTERVAL',
            defaultValue: '',
            description: 'Interval in seconds to poll OpenSearch _nodes/stats during the run. Set to 0 or blank to disable. Each sample is appended as an NDJSON record to server-stats-timeseries.ndjson — one record per node per interval.'
        )
        booleanParam(
            name: 'ENABLE_PROFILING',
            defaultValue: false,
            description: 'Profile all steps in this run. Off by default. Use for ad-hoc investigation without editing pipeline JSON — e.g. pick search-1m and check this to profile every step. Individual steps can also be profiled permanently via "profile": true in the pipeline JSON, which takes precedence over this flag.'
        )
        string(
            name: 'PROFILING_DURATION',
            defaultValue: '60',
            description: 'How many seconds to run async-profiler per step (default: 60). The profiler starts at the beginning of each profiled step and stops after this duration — the step itself continues to completion. Recommended: 30–60s for CPU flame graphs.'
        )
    }

    environment {
        RESULTS_DIR = "results/${BUILD_ID}"
        KUBECONFIG  = "${env.WORKSPACE}/.kube/config"
        GHE_TOKEN   = credentials('ghe-token')
    }

    // triggers {
    //     // No automatic cron — interns trigger manually or on a schedule they define.
    //     // Uncomment and adjust to enable a cadence:
    //     cron('0 8 * * *')
    // }

    options {
        buildDiscarder(logRotator(numToKeepStr: '30', artifactNumToKeepStr: '10'))
        timestamps()
        timeout(time: 7, unit: 'DAYS')
        disableConcurrentBuilds()
    }

    stages {

        // ── 0. Wait for upstream jobs ──────────────────────────────────────────
        // Block until every job listed in WAIT_FOR_JOBS is no longer building.
        // Jobs are polled in parallel; each waits independently. Polls every 60 s;
        // times out after 4 hours per job.
        stage('Wait for Upstream Jobs') {
            when {
                expression { params.WAIT_FOR_JOBS?.trim() }
            }
            steps {
                script {
                    def jobs = params.WAIT_FOR_JOBS.split('\n').collect { it.trim() }.findAll { it }
                    echo "Waiting for upstream job(s): ${jobs.join(', ')}"

                    def waitBranches = jobs.collectEntries { jobName ->
                        [(jobName): {
                            def apiUrl = "${env.JENKINS_URL}job/${jobName.replace(' ', '%20')}/lastBuild/api/json"
                            timeout(time: 4, unit: 'HOURS') {
                                waitUntil(initialRecurrencePeriod: 60000) {
                                    def building = sh(
                                        script: """curl -sf --max-time 10 '${apiUrl}' | python3 -c "import sys,json; d=json.load(sys.stdin); print('true' if d.get('building') else 'false')" 2>/dev/null || echo 'false'""",
                                        returnStdout: true
                                    ).trim()
                                    if (building == 'true') {
                                        echo "'${jobName}' is currently running — waiting 60 s..."
                                        return false
                                    }
                                    echo "'${jobName}' is not running — proceeding."
                                    return true
                                }
                            }
                        }]
                    }

                    parallel waitBranches
                }
            }
        }

        // ── 1. Prepare ─────────────────────────────────────────────────────────
        stage('Prepare') {
            steps {
                withCredentials([file(credentialsId: 'gke-kubeconfig', variable: 'KUBECONFIG_SRC')]) {
                    sh '''
                        mkdir -p "$(dirname "${KUBECONFIG}")"
                        cp "${KUBECONFIG_SRC}" "${KUBECONFIG}"
                        chmod 600 "${KUBECONFIG}"
                    '''
                }
                sh 'chmod +x gke-manifest/*.sh cloud-service/scripts/*.sh'
                script {
                    if (params.DESCRIPTION?.trim()) {
                        currentBuild.description = params.DESCRIPTION.trim()
                    }
                    // Resolve and display environment context for this build.
                    def apiNs       = getApiNamespace()
                    def resolvedUrl = getApiUrl()
                    def engines     = getEngines()
                    echo "Branch context : ${isProd() ? 'PROD' : 'DEVELOP'}"
                    echo "API namespace  : ${apiNs}"
                    echo "API URL        : ${resolvedUrl}"
                    echo "Engines        : ${engines.join(', ')}"
                    echo "Results dir    : ${env.WORKSPACE}/${RESULTS_DIR}"
                }
            }
        }

        stage('Recover 500k NDCG Evidence') {
            when {
                expression { params.RECOVER_NDCG_JOB_ID?.trim() }
            }
            steps {
                script {
                    def jobId = params.RECOVER_NDCG_JOB_ID.trim()
                    if (isProd() || params.ENGINE_TARGET != 'jvector' ||
                        !(jobId ==~ /[0-9]{8}-[0-9]{6}-[0-9a-f]{8}/)) {
                        error('NDCG recovery requires develop, ENGINE_TARGET=jvector, and a valid job ID')
                    }
                    sh "cloud-service/scripts/collect-ndcg-evidence.sh '${jobId}' '${RESULTS_DIR}/ndcg-recovery/${jobId}'"
                    archiveArtifacts artifacts: "${RESULTS_DIR}/ndcg-recovery/${jobId}/diagnostic.json", allowEmptyArchive: false
                }
            }
        }

        // ── 2. Copy Certs ──────────────────────────────────────────────────────
        //    The opensearch-shared-certs secret is created by deploy-namespace-cluster.sh
        //    on first deploy and persists in the OS namespace indefinitely.
        //    Copy it into the API namespace so worker pods can mount it.
        //    All engine namespaces share the same CA — copy from the first targeted engine.
        //    Always runs — certs must be current regardless of whether clusters are scaled.
        //
        //    IMPORTANT: certs are always read from the live cluster secret, never from
        //    the Jenkins workspace filesystem. Reading from disk is unsafe when two jobs
        //    (e.g. main pipeline + ACL pipeline) run concurrently — each job's workspace
        //    may have been initialised with a different root CA, causing TLS handshake
        //    failures on already-running clusters (unknown_ca alert).
        stage('Copy Certs') {
            when {
                expression { !params.RECOVER_NDCG_JOB_ID?.trim() && getPipeline() != 'openrag-hybrid-v2.1-plugin-check' }
            }
            steps {
                script {
                    def apiNs = getApiNamespace()
                    def srcNs = getNamespace(getEngines()[0])
                    sh """
                        echo "Copying opensearch-shared-certs from ${srcNs} → ${apiNs}..."

                        # Resolve the source namespace: prefer the first targeted engine namespace,
                        # but fall back to any os-* namespace that already has the secret.
                        # This handles the case where the target cluster is being deployed for the
                        # first time and its secret does not exist yet.
                        RESOLVED_SRC="${srcNs}"
                        if ! kubectl get secret opensearch-shared-certs -n "${srcNs}" -o name >/dev/null 2>&1; then
                            echo "  Secret not found in ${srcNs} — searching for an existing os-* namespace..."
                            RESOLVED_SRC=\$(kubectl get namespaces -o jsonpath='{.items[*].metadata.name}' \
                                | tr ' ' '\\n' \
                                | grep -E '^os-' \
                                | while read ns; do
                                    kubectl get secret opensearch-shared-certs -n "\$ns" &>/dev/null && echo "\$ns" && break
                                  done)
                        fi

                        if [ -z "\$RESOLVED_SRC" ]; then
                            echo "⚠️  opensearch-shared-certs not found in any os-* namespace — skipping cert copy."
                            echo "   Run deploy-namespace-cluster.sh ${srcNs} first to generate certs."
                        else
                            echo "  Source namespace: \$RESOLVED_SRC"
                            kubectl get secret opensearch-shared-certs -n "\$RESOLVED_SRC" -o json \
                                | python3 -c "
import sys, json
s = json.load(sys.stdin)
s['metadata'] = {'name': s['metadata']['name'], 'namespace': '${apiNs}'}
print(json.dumps(s))
" | kubectl apply -f -
                            echo "✅ Certs copied into ${apiNs} (sourced from cluster:\$RESOLVED_SRC)"
                        fi
                    """
                }
            }
        }

        // ── 3. Prepare Workers ─────────────────────────────────────────────────
        //    Brings up the shared API server. Individual benchmark workers are
        //    started just-in-time inside Run Benchmarks, immediately before the
        //    engine that needs them — one at a time on both prod and develop.
        stage('Prepare Workers') {
            when {
                expression { !params.RECOVER_NDCG_JOB_ID?.trim() && params.SCALE_CLUSTERS && getPipeline() != 'openrag-hybrid-v2.1-plugin-check' }
            }
            steps {
                script {
                    def apiNs = getApiNamespace()
                    sh """
                        export NAMESPACE="${apiNs}"
                        MANIFEST=\$(envsubst < gke-manifest/opensearch-benchmark-api-server.yaml)

                        # Check if the API server is already running and the manifest is unchanged.
                        # If so, skip the bounce — restarting it would interrupt any concurrent job
                        # sharing the same benchmark-api namespace (e.g. a main run while an ACL
                        # job starts up).
                        ALREADY_AVAILABLE=false
                        if kubectl get deployment opensearch-benchmark-api-server \
                                -n ${apiNs} >/dev/null 2>&1; then
                            # Spec unchanged and already available — no restart needed.
                            if echo "\$MANIFEST" | kubectl apply --dry-run=server -f - >/dev/null 2>&1; then
                                READY=\$(kubectl get deployment opensearch-benchmark-api-server \
                                    -n ${apiNs} \
                                    -o jsonpath='{.status.availableReplicas}' 2>/dev/null || echo 0)
                                if [ "\${READY:-0}" -ge 1 ]; then
                                    echo "API server already running and manifest unchanged — skipping restart."
                                    ALREADY_AVAILABLE=true
                                fi
                            else
                                # Deployment spec.selector is immutable — delete and recreate.
                                echo "Deployment spec changed — deleting and recreating opensearch-benchmark-api-server..."
                                kubectl delete deployment opensearch-benchmark-api-server \
                                    -n ${apiNs}
                                kubectl wait --for=delete pod \
                                    -l app=opensearch-benchmark,component=api-server \
                                    -n ${apiNs} --timeout=120s || true
                            fi
                        fi

                        if [ "\$ALREADY_AVAILABLE" = "false" ]; then
                            echo "\$MANIFEST" | kubectl apply -f -
                            kubectl scale deployment opensearch-benchmark-api-server \
                                --replicas=0 -n ${apiNs}
                            kubectl wait --for=delete pod \
                                -l app=opensearch-benchmark,component=api-server \
                                -n ${apiNs} --timeout=120s || true
                            kubectl scale deployment opensearch-benchmark-api-server \
                                --replicas=1 -n ${apiNs}
                            kubectl wait --for=condition=available deployment/opensearch-benchmark-api-server \
                                -n ${apiNs} --timeout=600s
                        fi
                    """
                }
            }
        }

        // ── 3. Verify Health ───────────────────────────────────────────────────
        stage('Verify Health') {
            when {
                expression { !params.RECOVER_NDCG_JOB_ID?.trim() && getPipeline() != 'openrag-hybrid-v2.1-plugin-check' }
            }
            steps {
                script {
                    def apiNs   = getApiNamespace()
                    def engines = getEngines()
                    sh """
                        echo "=== OpenSearch Clusters ==="
                        for ns in ${engines.collect { getNamespace(it) }.join(' ')}; do
                            echo "--- \$ns ---"
                            kubectl get pods -n \$ns 2>/dev/null || echo "(not deployed)"
                        done
                        echo ""
                        echo "=== Benchmark API (${apiNs}) ==="
                        kubectl get pods -n ${apiNs}
                    """
                    sh """
                        curl -sf ${getApiUrl()}/health || \
                            (echo "WARNING: API health check failed — service may still be starting" && true)
                    """
                }
            }
        }

        // ── 4. Run Benchmarks ──────────────────────────────────────────────────
        //    Per engine, in order:
        //      a) Start worker (just-in-time — only one worker up at a time)
        //      b) Scale up / deploy OpenSearch cluster
        //      c) Run benchmark pipeline; the worker seeds any required GCS cache
        //      d) Fetch & save results
        //
        //    PROD:    engines run in parallel (independent clusters + resource pools)
        //    DEVELOP: engines run sequentially (shared dev node)
        //    Results land in <RESULTS_DIR>/<version>/<node_size>/.
        stage('Run Benchmarks') {
            when {
                expression { !params.RECOVER_NDCG_JOB_ID?.trim() }
            }
            steps {
                script {
                    def apiNs          = getApiNamespace()
                    def engines        = getEngines()
                    def prodRun        = isProd()
                    def apiUrl         = getApiUrl()
                    def rawAutomationBranch = prodRun ? 'main' : (env.BRANCH_NAME ?: env.GIT_BRANCH ?: 'main')
                    def automationBranch = rawAutomationBranch.contains('/') ? rawAutomationBranch.tokenize('/').last() : rawAutomationBranch

                    def pipeline = getPipeline()

                    // Cancel any running/queued jobs from a previous build of this same job.
                    // Each engine name is unique end-to-end (jvector, jvector-acl, faiss, lucene)
                    // so this loop is always safe to run concurrently across different pipelines.
                    // The plugin inventory diagnostic does not submit a benchmark job and
                    // must not cancel an unrelated benchmark while inspecting the cluster.
                    if (pipeline != 'openrag-hybrid-v2.1-plugin-check') {
                    sh """
                        for engine in ${engines.join(' ')}; do
                            JOBS=\$(curl -s "${apiUrl}/api/v1/benchmark?engine=\$engine" \
                                | jq -r '.jobs[] | select(.status == "running" or .status == "queued") | .job_id' 2>/dev/null || true)
                            for JOB_ID in \$JOBS; do
                                echo "Cancelling stale \$engine job: \$JOB_ID"
                                curl -s -X POST "${apiUrl}/api/v1/benchmark/\$JOB_ID/cancel?engine=\$engine" || true
                            done
                        done
                    """
                    }

                    def pipelineJson = readJSON file: "pipelines/${pipeline}.json"

                    if (pipeline == 'openrag-hybrid-v2.1-plugin-check') {
                        if (prodRun || engines != ['jvector']) {
                            error('Plugin check requires the develop JVector cluster only')
                        }
                        if (!params.SCALE_CLUSTERS || params.REDEPLOY_CLUSTERS ||
                            params.SKIP_SCALE_DOWN || params.DELETE_PVCS) {
                            error('Plugin check requires SCALE_CLUSTERS=true, REDEPLOY_CLUSTERS=false, SKIP_SCALE_DOWN=false, DELETE_PVCS=false')
                        }
                    }

                    // ── GHE tag resolution ────────────────────────────────────────────────
                    // Versions containing '-dev' are GHE builds. The version string itself is
                    // used as the GHE release tag (e.g. "3.8.0-dev_pr754").
                    // The deploy script strips everything from '-dev' onward to get the Docker
                    // image version (e.g. "3.8.0"), and stores the full string as the GHE tag.

                    def rawVersions = (pipelineJson.versions ?: [params.OPENSEARCH_VERSION])
                    // ── Build the runs list ───────────────────────────────────────────────
                    def rawSizes = pipelineJson.node_sizes ?: (pipelineJson.node_size ? [pipelineJson.node_size] : ['small'])
                    def versionCounts = [:]
                    rawVersions.each { v -> versionCounts[v] = (versionCounts[v] ?: 0) + 1 }
                    def versionOccurrence = [:]
                    def runs = []
                    rawVersions.each { v ->
                        def occ = (versionOccurrence[v] ?: 0) + 1
                        versionOccurrence[v] = occ
                        def versionLabel = (versionCounts[v] > 1) ? "${v}_run${occ}" : v
                        def gheTag = v.contains('-dev') ? v : null
                        rawSizes.each { s -> runs << [version: v, nodeSize: s, versionLabel: versionLabel, gheTag: gheTag] }
                    }

                    sh "mkdir -p ${RESULTS_DIR}"

                    def statsInterval         = params.STATS_INTERVAL?.trim() ?: (pipelineJson.stats_interval ? "${pipelineJson.stats_interval}" : "")
                    def redeploy              = params.REDEPLOY_CLUSTERS || pipelineJson.redeploy == true
                    def multiRun              = (pipelineJson.versions || pipelineJson.node_sizes) ? true : false
                    def hasFirstRunSteps      = pipelineJson.first_run_steps && pipelineJson.first_run_steps.size() > 0
                    // When true, first_run_steps re-execute on every version change (not just the
                    // first run). Useful when you want ingest perf data for each version, not just
                    // search. PVCs are still preserved — create-index + bulk-ingest overwrite in-place.
                    def rebuildOnVersionChange  = pipelineJson.rebuild_on_version_change == true
                    // When true, PVCs are wiped and first_run_steps re-execute on every version or
                    // size change. Complements rebuild_on_version_change (in-place re-ingest without
                    // a disk wipe) — both can coexist independently.
                    def deletePvcsOnChange      = pipelineJson.delete_pvcs_on_change == true
                    // When true, PVCs are wiped and first_run_steps re-execute on version change only.
                    // Size changes keep the PVCs, so every node size searches the index built by the
                    // first size for that version.
                    def deletePvcsOnVersionChange = pipelineJson.delete_pvcs_on_version_change == true
                    // When true, the cluster is restarted after first_run_steps complete and before
                    // the first search run — ensures all version/size comparisons start from the
                    // same cold JVM/cache state.
                    def restartAfterBuild     = pipelineJson.restart_after_build == true

                    // Build a closure that runs all (version × size) iterations for a single engine.
                    def makeEngineClosure = { String engine ->
                        def ns = getNamespace(engine)
                        return {
                            catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {

                                // ── a) Start this engine's worker just-in-time ─────────
                                if (params.SCALE_CLUSTERS && pipeline != 'openrag-hybrid-v2.1-plugin-check') {
                                    def workerStorageClaim = prodRun \
                                        ? "benchmark-worker-storage-${engine}" \
                                        : "benchmark-worker-storage"
                                    sh """
                                        export ENGINE="${engine}"
                                        export NAMESPACE="${apiNs}"
                                        export AUTOMATION_BRANCH="${automationBranch}"
                                        export OSB_BRANCH="${params.OSB_BRANCH ?: 'main'}"
                                        export OSB_WORKLOADS_BRANCH="${params.OSB_WORKLOADS_BRANCH ?: 'main'}"
                                        export WORKER_STORAGE_CLAIM="${workerStorageClaim}"
                                        export OS_NAMESPACE="${getNamespace(engine)}"
                                        MANIFEST=\$(envsubst < gke-manifest/opensearch-benchmark-worker-template.yaml)

                                        if kubectl get statefulset opensearch-benchmark-worker-${engine} \
                                                -n ${apiNs} >/dev/null 2>&1; then
                                            if ! echo "\$MANIFEST" | kubectl apply --dry-run=server -f - >/dev/null 2>&1; then
                                                echo "StatefulSet spec changed — deleting and recreating opensearch-benchmark-worker-${engine}..."
                                                kubectl delete statefulset opensearch-benchmark-worker-${engine} \
                                                    -n ${apiNs} --cascade=orphan
                                                kubectl wait --for=delete pod \
                                                    -l app=opensearch-benchmark,component=worker,engine=${engine} \
                                                    -n ${apiNs} --timeout=120s || true
                                            fi
                                        fi

                                        echo "\$MANIFEST" | kubectl apply -f -
                                        kubectl scale statefulset opensearch-benchmark-worker-${engine} \
                                            --replicas=0 -n ${apiNs}
                                        kubectl wait --for=delete pod \
                                            -l app=opensearch-benchmark,component=worker,engine=${engine} \
                                            -n ${apiNs} --timeout=120s || true
                                        kubectl scale statefulset opensearch-benchmark-worker-${engine} \
                                            --replicas=1 -n ${apiNs}
                                        kubectl rollout status statefulset/opensearch-benchmark-worker-${engine} \
                                            -n ${apiNs} --timeout=1200s

                                        # rollout status only means the pod is Running — the app
                                        # inside may still be starting. Poll the worker pod's own
                                        # /health endpoint directly (port 8080) until it responds,
                                        # then verify the API server can proxy to it before proceeding.
                                        WORKER_POD="opensearch-benchmark-worker-${engine}-0"
                                        WORKER_NS="${apiNs}"
                                        echo "Waiting for worker-${engine} app to be ready..."
                                        for i in \$(seq 1 60); do
                                            STATUS=\$(kubectl exec -n \$WORKER_NS \$WORKER_POD -- \
                                                curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/health \
                                                2>/dev/null || echo 000)
                                            if [ "\$STATUS" = "200" ]; then
                                                echo "  ✅ worker-${engine} app ready (attempt \$i)"
                                                break
                                            fi
                                            echo "  [attempt \$i/60] worker-${engine} not ready (HTTP \$STATUS) — retrying in 5s"
                                            sleep 5
                                        done
                                        if [ "\$STATUS" != "200" ]; then
                                            echo "❌ worker-${engine} did not become reachable after 5 minutes"
                                            exit 1
                                        fi
                                    """
                                }

                                // Multi-run PVC lifecycle rules:
                                //
                                //   first run:
                                //     PVCs are DELETED (fresh start). first_run_steps execute (build + search).
                                //
                                //   all subsequent runs (size change or version change):
                                //     Cluster is redeployed with new resources/version. PVCs are PRESERVED —
                                //     indexes on disk are reused as-is. Only search steps execute.
                                //
                                //   DELETE_PVCS=true          → always wipe PVCs on every run
                                //   delete_pvcs_on_change     → wipe PVCs on every version or size change
                                //   delete_pvcs_on_version_change → wipe PVCs on version change only
                                //   rebuild_on_version_change → re-run first_run_steps in-place (no PVC wipe)
                                def engineFirstRun = true
                                def lastVersion    = null
                                def lastSize       = null
                                runs.each { run ->
                                    if (currentBuild.currentResult == 'ABORTED') { return }
                                    def version         = run.version
                                    def runSize         = run.nodeSize
                                    def versionLabel    = run.versionLabel
                                    def runKey          = "${versionLabel}/${runSize}"
                                    def isFirstRun      = engineFirstRun
                                    def isVersionChange = !isFirstRun && (version != lastVersion)
                                    def isSizeChange    = !isFirstRun && (runSize != lastSize)
                                    def isAnyChange     = isVersionChange || isSizeChange
                                    // PVC deletion rules (priority order):
                                    //   1. DELETE_PVCS=true          → always wipe (Jenkins param override)
                                    //   2. isFirstRun + first_run_steps → wipe on first run (automatic fresh start)
                                    //   3. delete_pvcs_on_change     → wipe on every version or size change
                                    //   4. delete_pvcs_on_version_change → wipe on version change only
                                    def pvcsWillBeDeleted = params.DELETE_PVCS \
                                        || (isFirstRun && hasFirstRunSteps) \
                                        || (isAnyChange && deletePvcsOnChange) \
                                        || (isVersionChange && deletePvcsOnVersionChange)
                                    // first_run_steps execution rules:
                                    //   1. isFirstRun                        → always on first run
                                    //   2. rebuild_on_version_change         → in-place re-ingest on version change
                                    //   3. pvcsWillBeDeleted on non-first run → must rebuild after disk wipe
                                    def runFirstRunSteps = isFirstRun \
                                        || (isVersionChange && rebuildOnVersionChange) \
                                        || (!isFirstRun && pvcsWillBeDeleted && hasFirstRunSteps)
                                    engineFirstRun      = false
                                    lastVersion         = version
                                    lastSize            = runSize

                                    def gheTag    = run.gheTag
                                    def ghePluginArg = gheTag ? "--ghe-tag ${gheTag} --ghe-token \$GHE_TOKEN" : ""
                                    def runExtraArgs = "--version ${version} --node-size ${runSize} --force ${ghePluginArg}".trim()
                                    // PVC deletion — see pvcsWillBeDeleted above for full rules
                                    if (pvcsWillBeDeleted) { runExtraArgs += " --delete-pvcs" }
                                    if (params.NUM_DATA_REPLICAS?.trim()) { runExtraArgs += " --data-replicas ${params.NUM_DATA_REPLICAS.trim()}" }

                                    stage("${engine} / ${versionLabel} / ${runSize} — Prepare Cluster") {
                                        // ── a) Scale up or deploy this engine's cluster ────
                                        if (params.SCALE_CLUSTERS) {
                                            if (pipeline == 'openrag-hybrid-v2.1-plugin-check') {
                                                // Inventory the installed deployment. Never redeploy it
                                                // as part of a diagnostic that is meant to inspect it.
                                                sh """
                                                    if ! kubectl get statefulset/opensearch-cluster-manager statefulset/opensearch-data \
                                                            -n ${ns} >/dev/null 2>&1; then
                                                        echo "Expected an existing JVector cluster in ${ns}; refusing to deploy one."
                                                        exit 1
                                                    fi
                                                    CM_REPLICAS=\$(kubectl get statefulset/opensearch-cluster-manager -n ${ns} -o jsonpath='{.spec.replicas}')
                                                    DATA_REPLICAS=\$(kubectl get statefulset/opensearch-data -n ${ns} -o jsonpath='{.spec.replicas}')
                                                    if [ "\$CM_REPLICAS" != "0" ] || [ "\$DATA_REPLICAS" != "0" ]; then
                                                        echo "Cluster ${ns} is already running; refusing to alter another build's cluster."
                                                        exit 1
                                                    fi
                                                    touch native-hybrid-diagnostic-cluster-started-${BUILD_ID}
                                                    gke-manifest/scale-up-clusters.sh ${ns}
                                                    kubectl rollout status statefulset/opensearch-cluster-manager -n ${ns} --timeout=600s
                                                    kubectl rollout status statefulset/opensearch-data -n ${ns} --timeout=600s
                                                """
                                            } else {
                                            sh """
                                                WORKER_POD="opensearch-benchmark-worker-${engine}-0"
                                                WORKER_NS="${apiNs}"

                                                if [ "${multiRun}" = "true" ] || [ "${redeploy}" = "true" ]; then
                                                    echo "Deploying ${ns} (version ${version}, size ${runSize})..."
                                                    gke-manifest/deploy-namespace-cluster.sh ${ns} ${runExtraArgs}
                                                else
                                                    STS_COUNT=\$(kubectl get statefulset -n ${ns} --no-headers 2>/dev/null | wc -l | tr -d ' ')
                                                    if [ "\$STS_COUNT" -gt 0 ]; then
                                                        echo "Scaling up existing cluster in ${ns}..."
                                                        gke-manifest/scale-up-clusters.sh ${ns}
                                                    else
                                                        echo "No StatefulSets in ${ns} — running initial deploy..."
                                                        gke-manifest/deploy-namespace-cluster.sh ${ns} ${runExtraArgs}
                                                    fi
                                                fi

                                                # Wait for manager pod
                                                kubectl rollout status statefulset/opensearch-cluster-manager -n ${ns} --timeout=600s

                                                # Wait for all data pods to be Running
                                                echo "Waiting for opensearch-data pods to be Running in ${ns}..."
                                                RUNNING=0
                                                LAST_PROGRESS=\${SECONDS}
                                                STALL_LIMIT=900

                                                while true; do
                                                    NEW_RUNNING=\$(kubectl get pods -n ${ns} -l app=opensearch-data --field-selector=status.phase=Running --no-headers 2>/dev/null | wc -l | tr -d ' ')
                                                    TOTAL=\$(kubectl get pods -n ${ns} -l app=opensearch-data --no-headers 2>/dev/null | wc -l | tr -d ' ')

                                                    echo "  [${ns}] data pods Running: \${NEW_RUNNING}/\${TOTAL}"
                                                    if [ "\$NEW_RUNNING" -ge 3 ] && [ "\$TOTAL" -ge 3 ]; then
                                                        echo "  ✅ [${ns}] all data pods Running"
                                                        break
                                                    fi

                                                    if [ "\$NEW_RUNNING" -gt "\$RUNNING" ]; then
                                                        RUNNING=\$NEW_RUNNING
                                                        LAST_PROGRESS=\${SECONDS}
                                                    fi

                                                    STALLED=\$((SECONDS - LAST_PROGRESS))
                                                    if [ "\$STALLED" -ge "\$STALL_LIMIT" ]; then
                                                        echo "❌ [${ns}] data pods stalled at \${RUNNING}/3 for \${STALL_LIMIT}s — giving up"
                                                        exit 1
                                                    fi
                                                    sleep 10
                                                done

                                                # Wait for cluster to reach green with no initializing shards.
                                                # Uses the benchmark worker pod as a proxy to hit the cluster
                                                # service endpoint — the same host the benchmark runner uses —
                                                # so a passing health check guarantees the runner can connect.
                                                OS_HOST="opensearch-cluster.${ns}.svc.cluster.local:9200"
                                                echo "Waiting for ${ns} cluster health (green + 0 initializing shards)..."
                                                LAST_PROGRESS=\${SECONDS}
                                                LAST_ACTIVE=9999
                                                STALL_LIMIT=7200
                                                RETRIED=0

                                                while true; do
                                                    HEALTH=\$(kubectl exec -n \$WORKER_NS \$WORKER_POD -c worker -- \
                                                        curl -s --cert /certs/admin.pem --key /certs/admin-key.pem --cacert /certs/root-ca.pem \
                                                        "https://\$OS_HOST/_cluster/health" 2>/dev/null || echo "{}")

                                                    STATUS=\$(echo "\$HEALTH" | grep -o '"status":"[^"]*"' | cut -d'"' -f4)
                                                    [ -z "\$STATUS" ] && STATUS="unknown"

                                                    INIT=\$(echo "\$HEALTH" | grep -o '"initializing_shards":[0-9]*' | cut -d':' -f2)
                                                    [ -z "\$INIT" ] && INIT=0

                                                    RELOC=\$(echo "\$HEALTH" | grep -o '"relocating_shards":[0-9]*' | cut -d':' -f2)
                                                    [ -z "\$RELOC" ] && RELOC=0

                                                    UNASSIGNED=\$(echo "\$HEALTH" | grep -o '"unassigned_shards":[0-9]*' | cut -d':' -f2)
                                                    [ -z "\$UNASSIGNED" ] && UNASSIGNED=0

                                                    ACTIVE=\$(kubectl exec -n \$WORKER_NS \$WORKER_POD -c worker -- \
                                                        curl -s --cert /certs/admin.pem --key /certs/admin-key.pem --cacert /certs/root-ca.pem \
                                                        "https://\$OS_HOST/_cat/recovery?h=stage&active_only=true" 2>/dev/null \
                                                        | grep -c .) || ACTIVE=0

                                                    if [ "\$STATUS" = "green" ] && [ "\$INIT" -eq 0 ]; then
                                                        echo "  ✅ [${ns}] cluster green — ready"
                                                        break
                                                    fi

                                                    STALLED=\$((SECONDS - LAST_PROGRESS))
                                                    echo "  [${ns}] status=\${STATUS}  initializing=\${INIT}  relocating=\${RELOC}  unassigned=\${UNASSIGNED}  active_recoveries=\${ACTIVE}  (stall \${STALLED}s/\${STALL_LIMIT}s)"

                                                    if [ "\$ACTIVE" -lt "\$LAST_ACTIVE" ]; then
                                                        LAST_PROGRESS=\${SECONDS}
                                                    fi
                                                    LAST_ACTIVE=\$ACTIVE

                                                    STALLED=\$((SECONDS - LAST_PROGRESS))
                                                    if [ "\$STALLED" -ge "\$STALL_LIMIT" ]; then
                                                        if [ "\$RETRIED" -eq 0 ]; then
                                                            echo "⚠️  [${ns}] shard recovery stalled for \${STALL_LIMIT}s — retrying failed shards"
                                                            kubectl exec -n \$WORKER_NS \$WORKER_POD -c worker -- \
                                                                curl -s -X POST --cert /certs/admin.pem --key /certs/admin-key.pem --cacert /certs/root-ca.pem \
                                                                "https://\$OS_HOST/_cluster/reroute?retry_failed=true" > /dev/null || true
                                                            RETRIED=1
                                                            LAST_PROGRESS=\${SECONDS}
                                                            LAST_ACTIVE=9999
                                                        else
                                                            echo "❌ [${ns}] shard recovery stalled for \${STALL_LIMIT}s after retry — giving up"
                                                            exit 1
                                                        fi
                                                    fi
                                                    sleep 10
                                                done
                                            """
                                            }
                                        }
                                    } // Prepare Cluster stage

                                    stage("${engine} / ${versionLabel} / ${runSize} — Run Benchmark") {
                                    try {
                                        // ── a2) ACL Setup ──────────────────────────────────
                                        // Only runs when the selected pipeline starts with "acl-".
                                        // Bootstraps the ingest pipeline, index template, DLS roles,
                                        // and benchmark users before the first benchmark step fires.
                                        // Idempotent — every call is a PUT, safe to re-run on redeploy.
                                        //
                                        // Worker readiness wait is required: cluster-green only confirms
                                        // OpenSearch is ready, not the worker pod. acl-setup.sh routes
                                        // all curl calls through kubectl exec on the worker pod — if the
                                        // pod is still starting its git pull the TCP connection to the
                                        // OpenSearch service is refused (exit 7).
                                        script {
                                            if (pipeline.startsWith('acl-')) {
                                                sh """
                                                    echo "=== [${engine}] Waiting for worker pod to be Ready before ACL setup ==="
                                                    kubectl wait --for=condition=ready pod \
                                                        opensearch-benchmark-worker-${engine}-0 \
                                                        -n ${apiNs} --timeout=300s
                                                    echo "=== [${engine}] ACL Setup for ${ns} ==="
                                                    gke-manifest/acl-setup.sh ${ns}
                                                """
                                            } else {
                                                echo "[${engine}] Non-ACL pipeline — skipping ACL setup"
                                            }
                                        }

                                        // Build phase: when restart_after_build is set, run first_run_steps
                                        // alone (--build-only), then redeploy the cluster to get a cold
                                        // JVM/cache state, then run search steps as a separate call.
                                        // Without restart_after_build, --first-run runs both phases together
                                        // (existing behaviour for all other pipelines).
                                        // RESULTS_DEST + WORKER_POD are consumed by run-pipeline.sh's
                                        // incremental copy helper so each scenario is pulled to the
                                        // Jenkins workspace as soon as it finishes.
                                        def buildFlag = (hasFirstRunSteps && runFirstRunSteps)
                                            ? (restartAfterBuild ? "--build-only" : "--first-run")
                                            : ""

                                        if (pipeline == 'openrag-hybrid-v2.1-plugin-check') {
                                            // Inspect the existing JVector cluster before any ingest or
                                            // search. The result is captured even when the check fails.
                                            sh """
                                                DEST="${RESULTS_DIR}/${runKey}"
                                                mkdir -p "\$DEST"
                                                set +e
                                                OS_NAMESPACE="${ns}" \
                                                    bash gke-manifest/check-jvector-hybrid-readiness.sh \
                                                    > "\$DEST/jvector-hybrid-readiness.json"
                                                CHECK_RC=\$?
                                                cat "\$DEST/jvector-hybrid-readiness.json"
                                                exit \$CHECK_RC
                                            """
                                        } else {
                                        sh """
                                            set +e
                                            DEST="${RESULTS_DIR}/${runKey}/test-runs/${engine}"
                                            mkdir -p "\$DEST"
                                            API_URL=${apiUrl} \
                                            RESULTS_DEST="\$DEST" \
                                            OS_NAMESPACE="${ns}" \
                                            API_NAMESPACE="${apiNs}" \
                                            WORKER_POD="opensearch-benchmark-worker-${engine}-0" \
                                            cloud-service/scripts/run-pipeline.sh \
                                                --pipeline ${pipeline} \
                                                ${buildFlag} \
                                                ${params.LOG_LEVEL ? "--log-level ${params.LOG_LEVEL}" : ""} \
                                                ${params.ENABLE_PROFILING ? "--enable-profiling" : ""} \
                                                ${params.ENABLE_PROFILING ? "--profiling-duration ${params.PROFILING_DURATION}" : ""} \
                                                ${statsInterval ? "--stats-interval ${statsInterval}" : ""} \
                                                ${engine} \
                                                2>&1 | tee benchmark-run-${engine}-${versionLabel}-${runSize}.log
                                            PIPE_RC=\${PIPESTATUS[0]}

                                            JOB_ID=\$(grep -oP '(?<=Job ID: )\\S+' benchmark-run-${engine}-${versionLabel}-${runSize}.log | tail -1 || true)
                                            if [ -n "\$JOB_ID" ]; then
                                                echo "\$JOB_ID" > job_id_${engine}-${versionLabel}-${runSize}.txt
                                                echo "[${engine}] Job ID captured: \$JOB_ID"
                                            fi

                                            exit \$PIPE_RC
                                        """
                                        }

                                        // After --build-only: redeploy the cluster (same version + size,
                                        // preserve PVCs) to clear JVM heap and OS page cache, then run
                                        // search steps so the first comparison run starts cold.
                                        if (hasFirstRunSteps && runFirstRunSteps && restartAfterBuild) {
                                            sh """
                                                echo "Restarting cluster ${ns} after build to ensure cold start for search..."
                                                gke-manifest/deploy-namespace-cluster.sh ${ns} --version ${version} --node-size ${runSize} --force ${ghePluginArg}

                                                kubectl rollout status statefulset/opensearch-cluster-manager -n ${ns} --timeout=600s

                                                echo "Waiting for opensearch-data pods to be Running in ${ns}..."
                                                RUNNING=0
                                                LAST_PROGRESS=\${SECONDS}
                                                STALL_LIMIT=900
                                                while true; do
                                                    NEW_RUNNING=\$(kubectl get pods -n ${ns} -l app=opensearch-data --field-selector=status.phase=Running --no-headers 2>/dev/null | wc -l | tr -d ' ')
                                                    TOTAL=\$(kubectl get pods -n ${ns} -l app=opensearch-data --no-headers 2>/dev/null | wc -l | tr -d ' ')
                                                    echo "  [${ns}] data pods Running: \${NEW_RUNNING}/\${TOTAL}"
                                                    if [ "\$NEW_RUNNING" -ge 3 ] && [ "\$TOTAL" -ge 3 ]; then
                                                        echo "  ✅ [${ns}] all data pods Running"
                                                        break
                                                    fi
                                                    if [ "\$NEW_RUNNING" -gt "\$RUNNING" ]; then
                                                        RUNNING=\$NEW_RUNNING
                                                        LAST_PROGRESS=\${SECONDS}
                                                    fi
                                                    STALLED=\$((SECONDS - LAST_PROGRESS))
                                                    if [ "\$STALLED" -ge "\$STALL_LIMIT" ]; then
                                                        echo "❌ [${ns}] data pods stalled at \${RUNNING}/3 for \${STALL_LIMIT}s — giving up"
                                                        exit 1
                                                    fi
                                                    sleep 10
                                                done

                                                WORKER_POD="opensearch-benchmark-worker-${engine}-0"
                                                WORKER_NS="${apiNs}"
                                                OS_HOST="opensearch-cluster.${ns}.svc.cluster.local:9200"
                                                echo "Waiting for ${ns} cluster health (green + 0 initializing shards)..."
                                                LAST_PROGRESS=\${SECONDS}
                                                LAST_ACTIVE=9999
                                                STALL_LIMIT=7200
                                                RETRIED=0
                                                while true; do
                                                    HEALTH=\$(kubectl exec -n \$WORKER_NS \$WORKER_POD -c worker -- \
                                                        curl -s --cert /certs/admin.pem --key /certs/admin-key.pem --cacert /certs/root-ca.pem \
                                                        "https://\$OS_HOST/_cluster/health" 2>/dev/null || echo "{}")
                                                    STATUS=\$(echo "\$HEALTH" | grep -o '"status":"[^"]*"' | cut -d'"' -f4)
                                                    [ -z "\$STATUS" ] && STATUS="unknown"
                                                    INIT=\$(echo "\$HEALTH" | grep -o '"initializing_shards":[0-9]*' | cut -d':' -f2)
                                                    [ -z "\$INIT" ] && INIT=0
                                                    ACTIVE=\$(kubectl exec -n \$WORKER_NS \$WORKER_POD -c worker -- \
                                                        curl -s --cert /certs/admin.pem --key /certs/admin-key.pem --cacert /certs/root-ca.pem \
                                                        "https://\$OS_HOST/_cat/recovery?h=stage&active_only=true" 2>/dev/null \
                                                        | grep -c .) || ACTIVE=0
                                                    if [ "\$STATUS" = "green" ] && [ "\$INIT" -eq 0 ]; then
                                                        echo "  ✅ [${ns}] cluster green after restart — ready for search"
                                                        break
                                                    fi
                                                    STALLED=\$((SECONDS - LAST_PROGRESS))
                                                    echo "  [${ns}] status=\${STATUS}  initializing=\${INIT}  active_recoveries=\${ACTIVE}  (stall \${STALLED}s/\${STALL_LIMIT}s)"
                                                    if [ "\$ACTIVE" -lt "\$LAST_ACTIVE" ]; then
                                                        LAST_PROGRESS=\${SECONDS}
                                                    fi
                                                    LAST_ACTIVE=\$ACTIVE
                                                    STALLED=\$((SECONDS - LAST_PROGRESS))
                                                    if [ "\$STALLED" -ge "\$STALL_LIMIT" ]; then
                                                        if [ "\$RETRIED" -eq 0 ]; then
                                                            echo "⚠️  [${ns}] shard recovery stalled for \${STALL_LIMIT}s — retrying failed shards"
                                                            kubectl exec -n \$WORKER_NS \$WORKER_POD -c worker -- \
                                                                curl -s -X POST --cert /certs/admin.pem --key /certs/admin-key.pem --cacert /certs/root-ca.pem \
                                                                "https://\$OS_HOST/_cluster/reroute?retry_failed=true" > /dev/null || true
                                                            RETRIED=1
                                                            LAST_PROGRESS=\${SECONDS}
                                                            LAST_ACTIVE=9999
                                                        else
                                                            echo "❌ [${ns}] shard recovery stalled for \${STALL_LIMIT}s after retry — giving up"
                                                            exit 1
                                                        fi
                                                    fi
                                                    sleep 10
                                                done
                                            """

                                            sh """
                                                set +e
                                                DEST="${RESULTS_DIR}/${runKey}/test-runs/${engine}"
                                                mkdir -p "\$DEST"
                                                API_URL=${apiUrl} \
                                                RESULTS_DEST="\$DEST" \
                                                OS_NAMESPACE="${ns}" \
                                                API_NAMESPACE="${apiNs}" \
                                                WORKER_POD="opensearch-benchmark-worker-${engine}-0" \
                                                cloud-service/scripts/run-pipeline.sh \
                                                    --pipeline ${pipeline} \
                                                    ${params.LOG_LEVEL ? "--log-level ${params.LOG_LEVEL}" : ""} \
                                                    ${params.ENABLE_PROFILING ? "--enable-profiling" : ""} \
                                                    ${params.ENABLE_PROFILING ? "--profiling-duration ${params.PROFILING_DURATION}" : ""} \
                                                    ${statsInterval ? "--stats-interval ${statsInterval}" : ""} \
                                                    ${engine} \
                                                    2>&1 | tee benchmark-run-${engine}-${versionLabel}-${runSize}-search.log
                                                PIPE_RC=\${PIPESTATUS[0]}

                                                JOB_ID=\$(grep -oP '(?<=Job ID: )\\S+' benchmark-run-${engine}-${versionLabel}-${runSize}-search.log | tail -1 || true)
                                                if [ -n "\$JOB_ID" ]; then
                                                    echo "\$JOB_ID" > job_id_${engine}-${versionLabel}-${runSize}.txt
                                                    echo "[${engine}] Job ID captured: \$JOB_ID"
                                                fi

                                                exit \$PIPE_RC
                                            """
                                        }

                                        // ── b2) Post-ingest ACL verification ───────────────
                                        // Only for ACL pipelines. Confirms after all benchmark
                                        // steps complete that:
                                        //   [A] index default_pipeline = acl_guard
                                        //   [B] 10 random docs have ACL fields populated
                                        //   [C] DLS is restrictive (ACL user sees fewer docs than admin)
                                        script {
                                            if (pipeline.startsWith('acl-')) {
                                                sh """
                                                    echo "=== [${engine}] Post-ingest ACL verification ==="
                                                    gke-manifest/acl-setup.sh ${ns} verify
                                                """
                                            }
                                        }
                                    } finally {
                                        // ── c) Fetch & save results ────────────────────────
                                        // Scenario subdirs are already copied incrementally by
                                        // run-pipeline.sh during the run. This block captures the
                                        // run log and final job-status JSON, and does a catch-up
                                        // kubectl cp in case any copy was missed mid-run.
                                        if (pipeline == 'openrag-hybrid-v2.1-plugin-check') {
                                            archiveArtifacts artifacts: "${RESULTS_DIR}/${runKey}/jvector-hybrid-readiness.json", allowEmptyArchive: true
                                            echo "Plugin inventory: ${RESULTS_DIR}/${runKey}/jvector-hybrid-readiness.json"
                                        } else {
                                        sh """
                                            mkdir -p ${RESULTS_DIR}/${runKey}
                                            cp benchmark-run-${engine}-${versionLabel}-${runSize}.log ${RESULTS_DIR}/${runKey}/ 2>/dev/null || true
                                            FUSION_RC=125  # skipped until the experiment actually runs

                                            if [ -f job_id_${engine}-${versionLabel}-${runSize}.txt ]; then
                                                JOB_ID=\$(cat job_id_${engine}-${versionLabel}-${runSize}.txt)
                                                echo "=== ${engine} @ ${versionLabel}/${runSize} (job: \$JOB_ID) ==="

                                                curl -s "${apiUrl}/api/v1/benchmark/\$JOB_ID?engine=${engine}" \
                                                    | jq '.' > ${RESULTS_DIR}/${runKey}/job-status-${engine}.json
                                                jq '{job_id, status, scenarios_completed, scenarios_total}' \
                                                    ${RESULTS_DIR}/${runKey}/job-status-${engine}.json

                                                if [ "${isNdcgPipeline(pipeline)}" = 'true' ] \
                                                    && [ "${engine}" = 'jvector' ] \
                                                    && [ "\$(jq -r '.status' ${RESULTS_DIR}/${runKey}/job-status-${engine}.json)" = 'completed' ]; then
                                                    echo 'Collecting judged-query candidates and fusion scores...'
                                                    FUSION_RC=0
                                                    timeout 3700s kubectl exec -n ${apiNs} opensearch-benchmark-worker-${engine}-0 -c worker -- \
                                                        python3 /workspace/cloud-service/scripts/hybrid_fusion_experiment.py \
                                                        --job-dir /results/\$JOB_ID/${engine} || FUSION_RC=\$?
                                                fi

                                                DEST="${RESULTS_DIR}/${runKey}/test-runs/${engine}"
                                                mkdir -p "\$DEST"
                                                kubectl cp -c worker ${apiNs}/opensearch-benchmark-worker-${engine}-0:/results/\$JOB_ID/${engine}/. "\$DEST/" >/dev/null 2>&1 \
                                                    || echo "WARNING: catch-up kubectl cp failed for ${engine} — worker pod may not be running"

                                                echo "  View: ${apiUrl}/results.html?job_id=\$JOB_ID"
                                                echo "  Results dir: ${BUILD_URL}artifact/${RESULTS_DIR}/${runKey}"
                                            else
                                                echo "WARNING: no job_id for ${engine} @ ${versionLabel}/${runSize} — benchmark may not have submitted"
                                            fi

                                            # ── Worker log ─────────────────────────────────
                                            WORKER_LOG="${RESULTS_DIR}/${runKey}/server-logs/worker-${engine}.log"
                                            mkdir -p "${RESULTS_DIR}/${runKey}/server-logs"
                                            kubectl logs statefulset/opensearch-benchmark-worker-${engine} \
                                                -n ${apiNs} --tail=5000 2>&1 > "\$WORKER_LOG" || true
                                            echo "Worker log: \$WORKER_LOG (\$(wc -l < \$WORKER_LOG) lines)"
                                            echo "\$FUSION_RC" > ${RESULTS_DIR}/${runKey}/fusion-experiment.exit
                                        """
                                        if (isNdcgPipeline(pipeline)) {
                                            // Keep the small comparison artifacts available after
                                            // workspace cleanup, including a failed search run.
                                            archiveArtifacts artifacts: "${RESULTS_DIR}/${runKey}/test-runs/${engine}/*/test_run.json,${RESULTS_DIR}/${runKey}/test-runs/${engine}/*/ndcg-summary.json,${RESULTS_DIR}/${runKey}/test-runs/${engine}/*/index_snapshot.json,${RESULTS_DIR}/${runKey}/test-runs/${engine}/fusion-experiment/*.json,${RESULTS_DIR}/${runKey}/test-runs/${engine}/fusion-experiment/*.jsonl,${RESULTS_DIR}/${runKey}/job-status-${engine}.json,${RESULTS_DIR}/${runKey}/benchmark-run-${engine}-${versionLabel}-${runSize}.log", allowEmptyArchive: true
                                            if (engine == 'jvector') {
                                                sh """
                                                    STATUS=\$(jq -r '.status' ${RESULTS_DIR}/${runKey}/job-status-${engine}.json)
                                                    if [ "\$STATUS" != completed ]; then
                                                        echo "Benchmark job status is \$STATUS; fusion was skipped. Inspect job-status-${engine}.json for sweep errors."
                                                        exit 1
                                                    fi
                                                    for MODE in vector-search bm25-search openrag-hybrid-search; do
                                                        SUMMARY=\$(ls ${RESULTS_DIR}/${runKey}/test-runs/${engine}/*-\$MODE-k10/ndcg-summary.json 2>/dev/null | head -1)
                                                        [ -n "\$SUMMARY" ] && jq -e '.judged_queries > 0 and .queries_scored == .judged_queries' "\$SUMMARY" >/dev/null || {
                                                            echo "Incomplete NDCG query coverage for \$MODE"
                                                            exit 1
                                                        }
                                                    done
                                                    test "\$(cat ${RESULTS_DIR}/${runKey}/fusion-experiment.exit)" -eq 0
                                                    jq -e '.queries_scored > 0' ${RESULTS_DIR}/${runKey}/test-runs/${engine}/fusion-experiment/summary.json
                                                """
                                            }
                                        }
                                        }
                                    } // try/finally
                                    } // Run Benchmark stage
                                } // runs.each
                            } // catchError
                        } // closure
                    }

                    // Build the engine branch map.
                    def engineBranches = engines.collectEntries { engine ->
                        [(engine): makeEngineClosure(engine)]
                    }

                    if (currentBuild.currentResult == 'ABORTED') {
                        echo "Build aborted — skipping engine runs"
                    } else if (prodRun) {
                        // PROD: run all engines in parallel — independent clusters, maximise throughput.
                        parallel engineBranches
                    } else {
                        // DEVELOP: run engines sequentially — shared dev node, avoid contention.
                        // Scale down each engine's worker after it finishes before the next one
                        // starts, regardless of SKIP_SCALE_DOWN (which only controls what stays
                        // up after the final engine completes).
                        engines.eachWithIndex { engine, idx ->
                            engineBranches[engine].call()
                            def isLast = (idx == engines.size() - 1)
                            if (params.SCALE_CLUSTERS && !isLast) {
                                sh """
                                    kubectl scale statefulset opensearch-benchmark-worker-${engine} \
                                        --replicas=0 -n ${apiNs} || true
                                    kubectl wait --for=delete pod \
                                        -l app=opensearch-benchmark,component=worker,engine=${engine} \
                                        -n ${apiNs} --timeout=120s || true
                                """
                            }
                        }
                    }
                }
            }
        }

        // ── 6. Build Summary ───────────────────────────────────────────────────
        stage('Build Summary') {
            when {
                expression { !params.RECOVER_NDCG_JOB_ID?.trim() }
            }
            steps {
                script {
                    def engines  = getEngines()
                    def apiUrl   = getApiUrl()
                    def pipeline = getPipeline()

                    sh """
                        cat > ${RESULTS_DIR}/BUILD_SUMMARY.txt << EOF
========================================
OpenSearch Benchmark Build Summary
========================================
Build ID:  ${BUILD_ID}
Build URL: ${BUILD_URL}
Date:      \$(date -u +"%Y-%m-%d %H:%M:%S UTC")

Parameters:
  Pipeline:           ${pipeline}
  Engine Target:      ${params.ENGINE_TARGET}
  Engines (resolved): ${engines.join(', ')}
  Environment:        ${isProd() ? 'prod' : 'develop'}
  API URL:            ${apiUrl}
  Scale Clusters:     ${params.SCALE_CLUSTERS}
  Redeploy Clusters:  ${params.REDEPLOY_CLUSTERS}
  OpenSearch Version: ${params.OPENSEARCH_VERSION}
  Enable Profiling:   ${params.ENABLE_PROFILING}

Results (all version × size × engine runs):
EOF
                        # Enumerate every job_id_<engine>-<version>-<size>.txt written during the run.
                        # Files are named: job_id_<engine>-<versionLabel>-<nodeSize>.txt
                        # Group them by engine for readability.
                        for engine in ${engines.join(' ')}; do
                            FILES=\$(ls job_id_\${engine}-*.txt 2>/dev/null | sort || true)
                            if [ -z "\$FILES" ]; then
                                echo "  \${engine}: no jobs submitted" >> ${RESULTS_DIR}/BUILD_SUMMARY.txt
                                continue
                            fi
                            echo "  --- \${engine} ---" >> ${RESULTS_DIR}/BUILD_SUMMARY.txt
                            for f in \$FILES; do
                                # Extract version+size label from filename: strip "job_id_<engine>-" prefix and ".txt" suffix
                                RUN_LABEL=\$(basename "\$f" .txt | sed "s/^job_id_\${engine}-//")
                                JOB_ID=\$(cat "\$f")
                                echo "    \${RUN_LABEL}: ${apiUrl}/results.html?job_id=\${JOB_ID}&engine=\${engine}" \
                                    >> ${RESULTS_DIR}/BUILD_SUMMARY.txt
                            done
                        done
                        echo "========================================" >> ${RESULTS_DIR}/BUILD_SUMMARY.txt
                        cat ${RESULTS_DIR}/BUILD_SUMMARY.txt
                    """
                    def resultsUrl = BUILD_URL + "execution/node/3/ws/results/" + BUILD_ID
                    println "Results workspace: ${resultsUrl}"
                }
            }
        }

    }

    post {
        always {
            script {
                if (!params.RECOVER_NDCG_JOB_ID?.trim()) {
                def engines = getEngines()
                def apiNs   = getApiNamespace()
                def apiUrl  = getApiUrl()

                // Cancel any running cloud service jobs before scale-down kills the worker pods.
                if (getPipeline() != 'openrag-hybrid-v2.1-plugin-check' &&
                    currentBuild.currentResult in ['ABORTED', 'FAILURE']) {
                    echo "Build ${currentBuild.currentResult} — cancelling any running cloud service jobs..."

                    def apiRunning = sh(
                        script: """
                            PHASE=\$(kubectl get pods -n ${apiNs} -l app=opensearch-benchmark,component=api-server \
                                --no-headers 2>/dev/null | awk '{print \$3}' | head -1)
                            [ "\$PHASE" = "Running" ]
                        """,
                        returnStatus: true
                    ) == 0

                    if (apiRunning) {
                        engines.each { engine ->
                            sh """
                                for JOB_FILE in job_id_${engine}-*.txt; do
                                    [ -f "\$JOB_FILE" ] || continue
                                    JOB_ID=\$(cat "\$JOB_FILE")
                                    echo "Cancelling ${engine} job \$JOB_ID..."
                                    curl -s -X POST "${apiUrl}/api/v1/benchmark/\$JOB_ID/cancel?engine=${engine}" || true

                                    echo "Waiting for ${engine} job \$JOB_ID to stop..."
                                    for attempt in \$(seq 1 12); do
                                        RESP=\$(curl -s "${apiUrl}/api/v1/benchmark/\$JOB_ID?engine=${engine}")
                                        STATUS=\$(echo "\$RESP" | jq -r '.status // "unknown"')
                                        SRV_ERR=\$(echo "\$RESP" | jq -r '.error // empty')
                                        if [ -n "\$SRV_ERR" ]; then
                                            echo "  [${engine}] job \$JOB_ID not found on server — skipping wait"
                                            break
                                        fi
                                        echo "  [${engine}] status: \$STATUS"
                                        case "\$STATUS" in
                                            completed|failed|partial|cancelled|error) break ;;
                                        esac
                                        sleep 5
                                    done
                                done
                            """
                        }
                    } else {
                        echo "API server pod is not running — skipping cancel"
                    }
                }

                if (params.SCALE_CLUSTERS && !params.SKIP_SCALE_DOWN) {
                    if (getPipeline() == 'openrag-hybrid-v2.1-plugin-check') {
                        if (fileExists("native-hybrid-diagnostic-cluster-started-${BUILD_ID}")) {
                            echo 'Scaling down inspected OpenSearch cluster...'
                            sh "gke-manifest/scale-down-clusters.sh ${getNamespace('jvector')} || true"
                        } else {
                            echo 'Diagnostic did not start the cluster; leaving cluster state unchanged.'
                        }
                    } else {
                    echo "Scaling down benchmark worker(s)..."
                    engines.each { engine ->
                        sh """
                            kubectl scale statefulset opensearch-benchmark-worker-${engine} \
                                --replicas=0 -n ${apiNs} || true
                        """
                    }

                    // Only scale down the API server if no other worker pods are still
                    // running in the same namespace. This allows two jobs (e.g. the main
                    // pipeline and an ACL pipeline both using FORCE_PROD / benchmark-api)
                    // to run concurrently — the first to finish won't kill the API server
                    // while the second job's worker is still active.
                    def otherWorkersRunning = sh(
                        script: """
                            OTHER=\$(kubectl get pods -n ${apiNs} \
                                -l app=opensearch-benchmark,component=worker \
                                --field-selector=status.phase=Running \
                                --no-headers 2>/dev/null \
                                | grep -v -E '${engines.collect { "worker-${it}-" }.join('|')}' \
                                | wc -l)
                            echo \$OTHER
                        """,
                        returnStdout: true
                    ).trim().toInteger()

                    if (otherWorkersRunning > 0) {
                        echo "Skipping API server scale-down — ${otherWorkersRunning} other worker pod(s) still active in ${apiNs}."
                    } else {
                        echo "Scaling down API server..."
                        sh """
                            kubectl scale deployment opensearch-benchmark-api-server \
                                --replicas=0 -n ${apiNs} || true
                        """
                    }

                    echo "Scaling down OpenSearch cluster(s)..."
                    engines.each { engine ->
                        def ns = getNamespace(engine)
                        sh "gke-manifest/scale-down-clusters.sh ${ns} || true"
                    }
                    }
                }

                sh """
                    if [ -f ${RESULTS_DIR}/BUILD_SUMMARY.txt ]; then
                        cat ${RESULTS_DIR}/BUILD_SUMMARY.txt
                    fi
                """
                } else if (fileExists('ndcg-recovery-worker-started')) {
                    // Recovery starts only the worker; never change OpenSearch or API replicas.
                    sh "kubectl scale statefulset opensearch-benchmark-worker-jvector --replicas=0 -n ${getApiNamespace()} || true"
                }
            }
        }

        success { echo params.RECOVER_NDCG_JOB_ID?.trim() ? 'NDCG evidence collection completed.' : 'Benchmark pipeline completed successfully.' }
        failure { echo "Benchmark pipeline failed. Check logs for details." }

        cleanup {
            cleanWs(
                deleteDirs: true,
                patterns: [
                    [pattern: '.kube/**',        type: 'INCLUDE'],
                    [pattern: '.pytest_cache/**', type: 'INCLUDE'],
                    [pattern: '__pycache__/**',   type: 'INCLUDE']
                ]
            )
        }
    }
}

// ── Helper functions ───────────────────────────────────────────────────────────
//
// isProd()           → true when running on main, test-prod/*, or FORCE_PROD=true
// getNamespace(eng)  → os-<eng>         (prod)  or os-develop-<eng>  (develop)
// getApiNamespace()  → benchmark-api    (prod)  or benchmark-api-develop
// getApiUrl()        → resolved API URL (param > branch default)
// getEngines()       → list of engine strings derived from ENGINE_TARGET param

def isProd() {
    def rawBranch = env.BRANCH_NAME ?: env.GIT_BRANCH ?: scm.branches[0].name
    def branch = rawBranch.contains('/') ? rawBranch.tokenize('/').last() : rawBranch
    return params.FORCE_PROD || branch == 'main' || branch.startsWith('test-prod')
}

def getNamespace(String engine) {
    return "${isProd() ? 'os' : 'os-develop'}-${engine}"
}

def getApiNamespace() {
    return isProd() ? 'benchmark-api' : 'benchmark-api-develop'
}

def getApiUrl() {
    def overrideUrl = params.API_URL?.trim()
    if (overrideUrl) { return overrideUrl }
    return isProd() ? 'http://34.132.114.18' : 'http://136.116.139.175'
}

// Pipelines whose search steps must end with a complete NDCG summary. Keep this list in step
// with _NDCG_PIPELINES in cloud-service/benchmark_runner.py.
def isNdcgPipeline(String pipelineName) {
    return pipelineName in ['openrag-hybrid-v2.1-500k', 'openrag-hybrid-beir-nq-200k', 'openrag-hybrid-beir-nq-1m', 'openrag-hybrid-beir-nq-3m', 'openrag-hybrid-beir-trec-covid']
}

def getPipeline() {
    // PIPELINE_OVERRIDE wins over the PIPELINE choice. Accept either a bare name
    // or one with a trailing ".json" so both "foo" and "foo.json" resolve to
    // pipelines/foo.json.
    def pipeline = params.PIPELINE_OVERRIDE?.trim() ?: params.PIPELINE
    return pipeline?.replaceFirst(/\.json$/, '')
}

def getEngines() {
    // ACL pipelines always run on jvector-acl — ENGINE_TARGET is ignored.
    def pipeline = getPipeline()
    if (pipeline?.startsWith('acl-')) {
        return ['jvector-acl']
    }
    def target = params.ENGINE_TARGET?.trim() ?: 'all'
    if (target == 'all') {
        // On develop, run only jvector by default — the shared dev node handles one
        // engine at a time.
        return isProd() ? ['jvector', 'faiss', 'lucene'] : ['jvector']
    }
    return target.split(',').collect { it.trim() }.findAll { it }
}

// Made with Bob
