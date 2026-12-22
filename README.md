# langgraph-k8s-deploy

A LangGraph agent service in Python, containerised and deployed to a local
Kubernetes cluster by Terraform, with a GitHub Actions pipeline that lints,
tests, deploys, and smoke-tests it on every push.

A small open model, Qwen2.5 1.5B Instruct, runs inside the cluster on llama.cpp
and chooses which tool to call. Python code then does the calculation, so the
model never produces the final number. OpenTelemetry sends a trace of every
`/invoke` request to Jaeger in the same cluster.

There are no API keys. The first deploy downloads the images and a 1.1 GB model
file, pinned to a commit and checked against its SHA-256. One `terraform apply`
creates the kind cluster, loads the image, and waits for every pod to be ready.

## One request, traced

![Jaeger trace of one invoke request. The model call takes almost all of the 3.81 seconds.](docs/trace.png)

This is "I ran 26.2 miles. How many kilometres is that?" on a laptop CPU. The
model call took 3.80 s of the 3.81 s, read 371 tokens and wrote 37. The
calculation itself (`act`) took 0.1 ms.

| Measurement, with the model and Jaeger deployed | Value |
|---|---|
| Ten questions, one at a time | 10 of 10 handled correctly, nine tool calls and one off-topic question with no tool call |
| Latency of those ten requests | median 3.2 s, range 0.8 to 4.8 s |
| First request after a deploy | 9.0 s |
| `terraform apply` on a GitHub-hosted runner, model download included | 84 s |

Ten questions are a check that it works, not an accuracy score. The laptop is the
one described below, with 6 CPUs and 7 GB given to the podman VM. On a slow
connection the first deploy is limited by the download. At about 1 MB/s the model
file alone took 16 minutes.

## Service latency without the model

These numbers come from a real deployment on the machine described below. Each
row lists the command that produced it. They were measured before the model and
Jaeger were added, and they use the rule-based planner.

| Measurement | Value | Command |
|---|---|---|
| Cold deploy, `terraform apply` to first ready pod | **101 s** | `CONTAINER_ENGINE=podman bash scripts/measure-deploy.sh` |
| Request latency through the NodePort Service, p50 | **7.64 ms** | `python3 scripts/bench.py --requests 200 --warmup 20 --concurrency 1` |
| Same run, p95 / p99 | 12.40 ms / 21.10 ms | as above |
| Latency at concurrency 8, p50 | 45.44 ms | `python3 scripts/bench.py --requests 400 --warmup 40 --concurrency 8` |
| Same run, p95 / p99 | 142.35 ms / 188.07 ms | as above |

Full benchmark output, 200 requests, 0 errors:

```json
{"url":"http://localhost:30080/invoke","count":200,"concurrency":1,
 "p50_ms":7.64,"p95_ms":12.4,"p99_ms":21.1,"min_ms":4.79,"max_ms":85.66,
 "mean_ms":8.52,"errors":0}
```

### What the 101 seconds covers

The cold deploy timer starts at `terraform apply` and stops when Terraform
returns. The deployment sets `wait_for_rollout = true`, so apply only returns
after a pod passes its readiness probe. The span covers kind cluster creation,
the container image build, the image load into the node, and the rollout.

It does not cover downloading the kind node image or the Python base images.
Those were already in the local image cache. A first-ever run on a clean machine
takes longer, and how much longer depends on the network.

### Test environment

| Item | Value |
|---|---|
| Host | macOS 14.6, 8 CPU, 16 GB RAM |
| Container engine | podman 5.8.5 in a rootful VM, 4 CPU, 6 GB RAM |
| Cluster | kind 0.32.0, single control-plane node, Kubernetes v1.35.0 |
| Terraform | 1.15.8 |
| Replicas | 2 |
| Pod resources | requests 50m CPU / 128Mi, limits 500m CPU / 512Mi |

The p50 of 7.64 ms is the full round trip from the host, through the NodePort,
through kube-proxy, into the pod, through the agent graph, and back. The graph
runs a deterministic planner and a pure Python tool, so the number reflects
network and framework overhead rather than model inference.

## What this repository shows

- A LangGraph `StateGraph` with a conditional edge, wrapped in a FastAPI service.
- Tool calling against a self-hosted model, with every model reply validated
  before any tool runs.
- A visible fallback. If the model is down, slow, or returns an invalid call, the
  rule-based planner takes over and `steps` says why.
- OpenTelemetry spans for each graph node and model call, with token counts. The
  question text is not recorded in spans.
- An MCP-style JSON-RPC 2.0 endpoint that lists and calls tools.
- Liveness and readiness probes that mean something. Readiness only passes after
  the graph compiles.
- Structured single-line JSON logs with a request ID and a duration per request.
- A multi-stage Dockerfile that runs as a non-root user, uid 10001.
  Both image stages use Python 3.12 because the runtime copies the builder's
  virtual environment.
- Terraform that owns the whole stack, from the cluster to the Service.
- A CI workflow that deploys to a real cluster and always tears it down.
- One script, `scripts/ci-local.sh`, that runs the identical steps on a laptop.
- A localhost-only host port and bounded API request inputs.

## Architecture

```mermaid
flowchart LR
    C[Client] -->|NodePort 30080| S[Service agentsvc]
    S --> P1[Pod 1]
    S --> P2[Pod 2]
    subgraph Pod
      A[FastAPI] --> G[LangGraph]
      G --> N1[plan] --> N2[act] --> N3[respond]
      N2 --> T[tools]
    end
    N1 -->|tool choice| M[llama.cpp, Qwen2.5 1.5B]
    A -->|OTLP| J[Jaeger]
```

The `plan` node asks the model to pick a tool and its arguments. When it picks
none, the graph skips `act` and goes straight to `respond`. Every node appends a
line to `steps`, so a caller can read the path in the response.

Send `"planner": "rules"` to use the original rule-based planner for one request.
The latency benchmark does this, so it measures the service and not the model.

To see the traces, forward the Jaeger port and open http://localhost:16686:

```bash
kubectl port-forward -n agentsvc service/jaeger 16686:16686
```

## Quick start

Requirements: Docker or podman, kind, Terraform 1.6 or later, kubectl, uv.

```bash
# 1. Run the tests
uv sync --frozen
uv run pytest -q

# 2. Create the cluster and deploy
terraform -chdir=infra init
terraform -chdir=infra apply -auto-approve

# 3. Check it
bash scripts/smoke.sh
python3 scripts/bench.py --requests 100

# 4. Tear it down
terraform -chdir=infra destroy -auto-approve
```

Terraform builds and loads the image itself through `scripts/load-image.sh`, so
no registry and no credentials are involved.

On a host with podman instead of Docker, set the engine explicitly:

```bash
export CONTAINER_ENGINE=podman
export KIND_EXPERIMENTAL_PROVIDER=podman
```

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/healthz` | Liveness. Always 200 while the process runs. |
| GET | `/readyz` | Readiness. 200 after the graph compiles, else 503. |
| POST | `/invoke` | Run the agent graph. Returns the answer, the steps, the planner used, the trace ID, and latency. |
| POST | `/mcp` | JSON-RPC 2.0. Supports `tools/list` and `tools/call`. |

```bash
curl -s localhost:30080/invoke \
  -H 'content-type: application/json' \
  -d '{"question":"How far is 5 kilometres in miles?"}'

curl -s localhost:30080/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

The JSON-RPC endpoint returns `-32601` for an unknown method and `-32602` for
invalid params. The test suite covers both paths.

## Repository layout

| Path | Contents |
|---|---|
| `src/agentsvc/` | Graph, tools, FastAPI app, JSON logging |
| `tests/` | 34 pytest tests over tools, model replies, fallbacks, spans, and every endpoint |
| `Dockerfile` | Two stages, uv for the build, non-root runtime |
| `infra/` | Terraform: kind cluster, agent service, model server, Jaeger |
| `scripts/load-image.sh` | Builds the image and loads it into the kind node |
| `scripts/smoke.sh` | Endpoint assertions against a running deployment |
| `scripts/bench.py` | Latency benchmark, standard library only |
| `scripts/measure-deploy.sh` | Times a cold deploy and prints JSON |
| `scripts/ci-local.sh` | Runs the CI steps locally |
| `.github/workflows/ci.yml` | Lint and test, then deploy and smoke-test on kind |

## Notes and limitations

- The model is small and runs on CPU. It only chooses between two tools, and no
  accuracy evaluation has been run. The smoke test checks one question that the
  rules cannot parse.
- The model file and the traces are stored in the pods. A pod restart downloads
  the model again and clears the traces.
- The image reference is fully qualified as
  `docker.io/library/langgraph-agentsvc:dev` on purpose. podman prefixes
  unqualified tags with `localhost/`, while containerd expands them to
  `docker.io/library/`. The two must agree or `imagePullPolicy: IfNotPresent`
  never finds the preloaded image.
- Terraform holds cluster credentials in local state. This is fine for a
  throwaway local cluster and wrong for anything shared.
- The host port binds to `127.0.0.1`. The API has no user authentication and
  must stay local unless a separate authentication layer is added.
- HTTP request bodies have a 16 KiB limit. Questions have a 4,096 character limit.
- One node and one namespace. No ingress, no TLS, no autoscaling, no registry.

## Licence

MIT. See `LICENSE`.
