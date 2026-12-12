# Several instances and sizing

**English** · [Français](../fr/scaling.md)

The server keeps nothing between two requests that another replica would need: no cache of
results, no state of a caller. Several replicas behind one Service, Route or Ingress serve the
same clients, provided the transport keeps no session in a pod. This page says how, how to size
a replica, and how a replica stops without cutting a call or leaving a query in Trino.

## Protocol revisions and sessions

An MCP client speaks one revision of the protocol. The official SDK 2.3 serves them all, two
ways:

| Client revision | What the client sends | Served by |
|---|---|---|
| 2026-07-28 | each request on its own, no handshake, no `Mcp-Session-Id` | any replica, whatever the setting below |
| 2024-11-05 to 2025-11-25 | an `initialize` handshake, then its requests | any replica when `MCP_STATELESS_HTTP=true` (the default); with `false`, only the replica that holds its session |

`MCP_STATELESS_HTTP=true`, the default since 0.9.0, serves each request of streamable HTTP on its
own, without a session. A client of a 2025 revision gets no `Mcp-Session-Id`, and every replica
answers each of its requests. The server sends no request to the client (no sampling, no
elicitation) and no notification outside a call, so a session would carry nothing. The client
loses the stream it may open with `GET` for such notifications: the server answers `405`, as the
MCP specification asks of a server that offers no such stream, and the official client goes on
without it.

A session belongs to the verified caller that opened it, here and with `sse`: a request that names
it with the token of another user, or of another application, gets `404 Session not found`. The same
caller keeps it when its token is renewed.

With `MCP_STATELESS_HTTP=false`, the session lives in the memory of one pod. A client whose next
request reaches another pod gets `404 Session not found`, and the official client does not open
a new session: the host shows the error. Such a deployment needs an affinity that sends every
connection of a client to the same pod:

| Front | Affinity |
|---|---|
| Kubernetes Service (clients in the cluster) | `service.sessionAffinity: ClientIP` in the chart (`sessionAffinityTimeoutSeconds`, 10800 s by default) |
| OpenShift Route | the router's cookie, by default, for hosts that send cookies back; otherwise `haproxy.router.openshift.io/balance: source` and `haproxy.router.openshift.io/disable_cookies: "true"` in `route.annotations` |
| ingress-nginx | `nginx.ingress.kubernetes.io/upstream-hash-by: "$remote_addr"`, or its cookie affinity |

An affinity by client address sends every client behind one NAT or one proxy to the same pod.
And a session is lost with its pod, at an upgrade as at a crash: the SDK keeps no shared store
of sessions. The `sse` transport always keeps its session in one pod, and needs an affinity too.

With more than one replica (`replicaCount`, or `autoscaling.maxReplicas`), the chart's notes
warn when the transport keeps sessions and the Service sets no affinity. They warn rather than
refuse: a deployment whose clients all speak 2026-07-28 works without either.

## Sizing a replica

Indicative figures, official SDK as the client, Trino on one CPU:

| Measure | Value |
|---|---|
| calls that never reach Trino (a write refused), one replica of one CPU | about 375 calls/s, p95 under 130 ms at 32 clients |
| the same, two and three replicas | 450 to 600 calls/s, limited by the single load client |
| memory of a replica | 70 to 135 MiB at rest and under load |
| 32 calls at once on a 768 MiB replica (the chart's limit), Trino 484, Linux | rows of 1 MB: 350 MiB at the peak; small rows (a fact table): 530 MiB; rows of 10 000 integers in an array: 340 MiB; rows of 9 such arrays: OOM-killed |
| 8 calls at once, rows of 8 MB | 265 MiB at the peak |
| calls with a light Trino query | about 10 calls/s, Trino at its one CPU while the server used under 0.2 CPU |

The server is rarely the bottleneck: Trino is. Size the replicas for availability first (two at
least, so that one serves while the other restarts), then for concurrency: a replica runs `MCP_MAX_CONCURRENT_CALLS`
tool calls at once (32 by default) and answers `busy` past them, so keep
`replicas ≥ calls at once at peak / MCP_MAX_CONCURRENT_CALLS`, with a margin. The memory of a
call follows one page of Trino's answer once parsed, several times its size: where agents read
wide arrays or maps side by side, raise the memory limit to 1 GiB or lower
`MCP_MAX_CONCURRENT_CALLS`. The images set `MALLOC_ARENA_MAX=2`; set it too when the server runs
outside them on Linux, or the same calls take about twice the memory.
Then size Trino and its resource groups, which is where the real capacity is set (see
[Operations](operations.md#scaling-and-resource-groups)).

| Use | requests | limits | Replicas |
|---|---|---|---|
| test, demonstration (the chart's defaults) | `100m` / `192Mi` | `1` / `768Mi` | 1, or 2 to try a failover |
| production ([`ci/production-values.yaml`](../../charts/akko-mcp-trino/ci/production-values.yaml)) | `250m` / `384Mi` | `1` / `768Mi` | 2 to 6 by the autoscaler, a disruption budget, spread over nodes and zones |

## A clean stop

Kubernetes stops a pod with SIGTERM, removes it from the Service's endpoints at the same moment,
and kills it once `terminationGracePeriodSeconds` is over. The server then:

1. keeps serving for `MCP_SHUTDOWN_DELAY_SECONDS` (`shutdown.delaySeconds`, 5 s by default),
   each answer closing its connection (`Connection: close`), while the endpoints leave the load
   balancers: each client opens a new connection for its next request, which reaches another
   replica. No connection is closed under a client sending a request on it;
2. stops accepting connections, and ends what carries no call: the idle connections, the event
   streams clients keep open, and the requests whose body is not received whole, answered `503`.
   A client at rest does not hold the pod, and a pod that runs no call stops here. Over `sse`,
   where the answers travel on the event streams, the streams end once no call runs;
3. gives the calls in flight `MCP_SHUTDOWN_TIMEOUT_SECONDS`
   (`shutdown.timeoutSeconds`) to end and answer. Unset, it is the longest a call may run:
   `MCP_CALL_TIMEOUT_SECONDS`, else `TRINO_QUERY_TIMEOUT_SECONDS`, else 120 s;
4. past that, stops the calls still running, cancels their queries in Trino, and exits. No query
   is left to run until Trino's own limit.

The chart computes the grace period from these steps: the delay, the shutdown timeout, one
request to Trino for the cancels (`trino.requestTimeoutSeconds`, 30 s by default) and
`shutdown.marginSeconds`, 165 s with the defaults. A shorter grace set by hand is warned of.

The delay is the server's, not a `preStop` hook that runs `sleep`: it needs no binary in the
image, and the answers it serves close their connections, which a `sleep` cannot do. Without the delay, the load balancer still sends new
connections to the stopping pod for a moment, and clients connecting during the stop are refused;
keep the default of 5 s.

A query still running past the shutdown timeout is cancelled in Trino (`USER_CANCELED`), before
its own budget runs out; a call that fits in the shutdown timeout ends on the stopping pod and its
client gets the answer.

### A stop at once

A second SIGTERM, at any moment of the stop, or a first SIGINT (Ctrl+C), stops at once: the server
cancels the queries of the calls in flight in Trino, answers these calls with an error, and exits,
its `server_stop` audit line written. It takes about a second. A Trino that does not answer holds
it for 5 s at most: the process then ends whatever it still waits for, with the exit code 128 plus
the number of the signal.

Over stdio, a server has one user and stops at once from the first SIGTERM or Ctrl+C: it gives the
cancels 2 s at most, writes its `server_stop` line, closes the context providers, and exits. When
the host closes its stdin, the calls in flight are cancelled in Trino too.

## Upgrades and node drains

The chart's update strategy is `maxUnavailable: 0` and `maxSurge: 1`: a new pod is ready before
an old one stops, then the old one stops cleanly as above. The Deployment keeps 3 old
ReplicaSets for a rollback (`revisionHistoryLimit`), where Kubernetes keeps 10: each counts in a
namespace's quota. With the default stateless transport,
a client keeps working through the upgrade: its call in flight ends on the old pod, and its next
request reaches a new one. With the stateless transport, clients go through a rolling upgrade
without error.

What is still lost:

- a call cut by SIGKILL: a pod deleted with `--grace-period=0 --force`, killed by the kernel for
  memory, or past its grace period. Its client waits for its read timeout;
- a call longer than the shutdown timeout: its client gets an error, and its query is cancelled;
- with `MCP_STATELESS_HTTP=false` or `sse`, every session of the stopping pod: the client of a
  2025 revision gets `404 Session not found` on its next request.

For node drains, set `podDisruptionBudget.enabled: true` with `maxUnavailable: 1`; with more than
one replica, the notes warn while it is off. `podAntiAffinity: soft`, the default, spreads the
replicas over nodes when it can, and `hard` requires one replica per node. Add
`topologySpreadConstraints` to spread them over zones.

## Autoscaling

`autoscaling.enabled: true` adds a HorizontalPodAutoscaler (`autoscaling/v2`) between
`minReplicas` (2) and `maxReplicas` (6), on CPU at `targetCPUUtilizationPercentage` (70) of
`resources.requests.cpu`, which must then be set: the render refuses it otherwise. A memory
target is off by default: a Python process gives little memory back, so it would scale up and
seldom down. The Deployment then leaves the count of replicas to the autoscaler.

Scaling the server adds no capacity to Trino: an autoscaler on the server only helps once Trino
has room for more queries at once.
