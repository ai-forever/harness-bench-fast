# FreeHand on HBF

The `scripts/hb-freehand` adapter runs one headless session of the pinned FreeHand
v4 pack per HBF task. Stage the Linux x86_64 pack and a copy of the adapter
outside the HBF checkout. Medium includes trusted-service tasks, and bubblewrap
rejects runtime mounts that expose the benchmark source or answer data.

Extract the pinned v4 archive into a fresh staging directory, run its
`bin/conda-unpack`, and copy `scripts/hb-freehand` to `bin/hb-freehand` there.
Point `HBF_FREEHAND_PACK_DIR` to that directory. The sandbox manifest must
allowlist only the staged runtime, for example:

```json
{"runtime_paths": ["/absolute/path/to/staged-freehand-v4"]}
```

Keep the provider credential in a host-side proxy. Set `HBF_FREEHAND_API_BASE`
to that proxy's per-run API base, `OPENAI_API_KEY` to a temporary proxy token,
and `HBF_FREEHAND_MODEL` to the privately recorded model ID. FreeHand's
configured shell environment policy filters the token from model-run commands.
Do not pass the provider credential into bubblewrap or save it in the checkout.
The host proxy (`scripts/hbf_freehand_proxy.py`) requires OpenAI Python SDK
`2.54.0` in its host Python environment; the task sandbox does not need it.
The proxy allows five in-flight SDK retries for transient errors such as HTTP
429, preserving earlier successful FreeHand turns when a later request is
throttled. HBF retries the task only if those request retries are exhausted.
For AI Studio's [25 requests/minute/user limit](https://t.me/s/gigadev_channel?before=81),
start the host proxy with
`--requests-per-minute 20`; the shared gate spaces upstream starts by at least
three seconds across all task threads. Leave this option unset for the Cloud
route. In paced mode the SDK's own retries are disabled and the proxy retries
HTTP 429 up to five times through the same gate, using a bounded `Retry-After`
when supplied. Sustained throttling still calls for lower task concurrency or
more service capacity.

On Linux hosts whose upstream route needs a specific network interface, pass
`--outbound-interface <interface>` to the host proxy. It binds only the
proxy's outbound TCP sockets before connecting and leaves host routes alone.
This option requires HTTPX `0.28.1`, HTTPcore `1.0.9`, and permission to bind
to the interface. Record the selected interface in the private run manifest.
If the primary route can fail, add
`--fallback-outbound-interface <second-interface>`. A failed TCP connection
tries the second interface, with each TCP connect capped at five seconds;
the response read timeout stays at the configured value. The fallback does
not replay an HTTP request or handle failures after a connection is established.
This mode disables upstream keepalive so each new request checks the available
routes, while the shared request-rate gate remains in effect. Record both
interfaces in the private run manifest.

With `HBF_FREEHAND_MANIFEST` pointing to the manifest above, run one attempt
per task and request pass@1 explicitly:

```bash
uv run python -m harness_bench run-cli \
  --suite light --isolation bwrap --attempts 1 --pass@ 1 \
  --cli-command "$HBF_FREEHAND_PACK_DIR/bin/hb-freehand" \
  --sandbox-manifest "$HBF_FREEHAND_MANIFEST" \
  --json-output jobs/freehand-light.json \
  --artifacts-dir jobs/freehand-light-artifacts --allow-task-failures

uv run python -m harness_bench run-cli \
  --suite medium --isolation bwrap --attempts 1 --pass@ 1 \
  --cli-command "$HBF_FREEHAND_PACK_DIR/bin/hb-freehand" \
  --sandbox-manifest "$HBF_FREEHAND_MANIFEST" \
  --json-output jobs/freehand-medium.json \
  --artifacts-dir jobs/freehand-medium-artifacts --allow-task-failures
```

For task-set membership v0.21.3, Light has **391** tasks (IDs 1–391) and
Medium has **90** tasks (IDs 392–471 plus ten selected wave 21 tasks). Each
completed suite is a separate pass@1 measurement; do not combine it with the
older 80-task Medium scope.

The adapter sends Chat Completions with `max_tokens=2500`, `temperature=0.5`,
`top_p=0.95`, `presence_penalty=0`, and `provider.sort=price`. Reasoning level
is `default` because none is set. To select a model reasoning level, set
`HBF_FREEHAND_REASONING_EFFORT` to `low`, `medium`, or `high` for a separate
run. The adapter sends that value on every model request and records it in
the task receipt. Keep different reasoning levels in separate result JSONs.
Its private run artifacts retain the exact
requested model and response model versions, native trace, status and usage.
Transient provider failures require a replacement attempt before reporting a
suite score. Refusals, context exhaustion and cost stops count as task failures;
a normal max-turn stop is scored by the verifier.
