# Host IP Swapper
A bounded, stateful one-shot command and function entrypoint that checks a Lightsail instance's health and public addresses, replaces unreachable addresses, and reconciles Route53 or Cloudflare DNS.

## Installing the command

Use Python 3.10 or newer. From this repository, install into a dedicated virtual environment:

```bash
python3 -m venv /opt/host-ip-swapper/venv
/opt/host-ip-swapper/venv/bin/python -m pip install --require-hashes -r requirements.txt
/opt/host-ip-swapper/venv/bin/python -m pip install --no-deps .
/opt/host-ip-swapper/venv/bin/host-ip-swapper --help
```

Set the environment variables below, then run `host-ip-swapper` using its full path above. Each invocation performs one instance-wide check/recovery round and exits. A completed round prints JSON with `dns`, `addresses`, `status`, `attempts`, `consecutive_failures`, and `paused`, including failed rounds. Exit status is `0` on success, `1` on failed/blocked/paused recovery or configuration failure, and `2` for invalid CLI arguments.

`setup.py` declares the direct runtime dependencies; `requirements.txt` locks their complete dependency graph with hashes for deployments and ZIP builds. To refresh it after updating the direct pins, use `uv pip compile --python-version 3.10 --no-header --no-annotate --generate-hashes setup.py -o requirements.txt`, then audit the resolved dependencies and run the regression checks. Version 1.2 upgrades boto3 to 1.44.3 and Cloudflare to 5.10.0, and removes unused dnspython and the old Cloudflare SDK's dependency graph.

### Cron

Cron does not inherit the shell environment, so variables exported in `~/.bashrc` or a profile are unavailable: the command reads configuration and credentials only from the environment it is started with. Provide every variable in the crontab itself, or source a root-only environment file as shown below.

```cron
*/5 * * * * set -a; . /etc/host-ip-swapper/environment; set +a; /usr/bin/flock -n /opt/host-ip-swapper/run.lock /opt/host-ip-swapper/venv/bin/host-ip-swapper
```

An equivalent crontab that declares the variables directly looks like this, and must also repeat any notification variables such as `SERVERCHAN_ENABLED` and `SERVERCHAN_SENDKEY`, otherwise notifications are silently disabled:

```cron
AWS_REGION=us-west-2
DNS_PROVIDER=ROUTE53
DNS_ZONE_ID=YOUR_ZONE_ID
DNS_NAME=host.example.com
IP_MODE=dualstack
OPEN_PORT=443
HOST_INSTANCE_NAME=YOUR_INSTANCE_NAME
*/5 * * * * /usr/bin/flock -n /opt/host-ip-swapper/run.lock /opt/host-ip-swapper/venv/bin/host-ip-swapper
```

A wrapper script that `exec`s the command works too, but it must not rely on an inherited environment either. Missing configuration fails fast with a message such as `OPEN_PORT must be an integer between 1 and 65535` and exit status `1`.

The executing user must be able to read and execute the virtual environment, read its AWS profile, and create private state under `HOST_IP_SWAPPER_STATE_DIR`; a virtual environment installed under `umask 077` is root-only. The program locks persisted state by AWS region and instance name. Every invocation for that instance must use the **same durable POSIX state directory**, including manual commands and function invocations. The optional external `flock` above also needs a writable lock path. A systemd oneshot service with a five-minute timer is another option; its `EnvironmentFile` entries are loaded without shell involvement. Do not concurrently schedule another host/function unless it shares the same durable filesystem and locking semantics.

## Generating the output ZIP file
Use Python 3.10 or newer. Build with the same Python version, Linux platform and architecture as the function runtime because dependencies can include native extensions.

1. Run the build script:
```bash
./build_zip.sh
```
2. Wait the script to finish and the generated artifact will be under `./output`.

## Configuration
The command and cloud function use the same environment variables. The cloud entrypoint remains `index.main_handler`.

| Env variable name         | Value                                                                 |
|---------------------------|-----------------------------------------------------------------------|
| DNS_NAME                  | Host name to check                                                    |
| IP_MODE                   | `v4-only`, `v6-only`, or `dualstack` (default)                       |
| OPEN_PORT                 | Port to check                                                         |
| HEALTH_CHECK_TIMEOUT      | Health check timeout in seconds; default `5`                          |
| DNS_PROVIDER              | `ROUTE53` / `CLOUDFLARE`                                              |
| DNS_ZONE_ID               | DNS zone provided by the DNS provider                                 |
| AWS_CREDENTIAL_PUBLIC_KEY | Optional legacy AWS IAM access key; set together with its secret      |
| AWS_CREDENTIAL_SECRET_KEY | Optional legacy AWS IAM secret key; set together with its access key  |
| AWS_REGION                | AWS region the host lives in.                                         |
| CLOUDFLARE_EMAIL          | Account email when using a global API key; leave unset for API tokens |
| CLOUDFLARE_API_KEY        | Cloudflare global API key (with email), or DNS read/edit API token (without email) |
| HOST_INSTANCE_NAME        | Required Lightsail instance name; also identifies the durable budget |
| HEALTH_CHECK_MAX_RETRY    | TCP attempts per IP; default `3`                                      |
| HOST_IP_SWAPPER_STATE_DIR | Durable writable POSIX directory; default `/var/lib/host-ip-swapper` |
| SERVERCHAN_ENABLED       | Set to `true` to enable ServerChan Turbo notifications; default off   |
| SERVERCHAN_SENDKEY       | ServerChan Turbo SendKey; required for notifications                  |

## Address modes and forced replacement

- `v4-only` checks the A address, `v6-only` checks the AAAA address, and `dualstack` probes both before attempting recovery. On routine checks, each family first resolves via the machine's OS DNS and probes that address; when reachable and matching the Lightsail instance address, the DNS provider API is skipped. If OS DNS fails, is unreachable, or disagrees with the instance, the DNS provider API is queried (Cloudflare retries transient network/5xx errors up to 2 times) to confirm consistency and probe the authoritative address before deciding whether to swap or repair DNS. A failed IPv6 check does not skip IPv4 observation. Both families share the same round budget and circuit.
- Every selected family needs exactly one simple single-address record. Set `HOST_INSTANCE_NAME` so recovery works even if a DNS update fails.
- By default, an address is replaced only when its port is unreachable and AWS health permits recovery. `force_swap` in the function event can request `v4`, `v6`, or `both`; the force mode must be compatible with `IP_MODE`. Forced replacement cannot bypass the cloud health gate, the two-change budget, or an open circuit.
- CLI usage: `host-ip-swapper --force-swap {off,v4,v6,both}`. The default is `off`.
- Events accept a JSON object, JSON string, or JSON bytes. For example: `{"force_swap": "both"}`.
- Lightsail address changes and static-IP attachment retry the specific “Another request is in progress” error once per second for up to 120 seconds. Attachment retries reuse the same allocation; other errors fail immediately. This wait is separate from the IP replacement attempt limit.
- Credentials need DNS record read/write permissions plus existing Lightsail read/address-management permissions. Add **`lightsail:GetInstanceMetricData`** for the health gate. Existing `lightsail:GetInstance` supplies the instance's running state; `GetInstanceState` is not required. Standard boto3 credential sources are supported.

## Health gate and durable circuit

- Before each new IP change, `GetInstance` must report `running` and the latest `StatusCheckFailed` metric must be `0`. The metric uses 60-second periods, `Count`, and `Maximum`; data older than 180 seconds, over 30 seconds in the future, missing/invalid data, and read errors all block changes. Metrics can lag an actual outage, so they do not replace the bounded recovery budget.
- Each instance-wide round may attempt **at most two new IPs total**, including both address families: the initial replacement plus one retry. Checking existing IPs does not consume an attempt. Repeated requests for the same busy AWS operation do not allocate another IP or reset the budget. An ambiguous mutation error ends further replacements for that round.
- **Three consecutive unsuccessful rounds open the circuit.** With a five-minute timer these are three scheduled rounds, not an exact fifteen-minute timeout. Successful whole-instance recovery clears the count; changing DNS name or address mode does not create a fresh instance budget.
- Paused rounds continue observing both addresses but never change IPs, DNS, or release addresses. Once all selected addresses are reachable and AWS health passes, the circuit clears and a recovery notification is attempted. That invocation remains read-only, even with `--force-swap`; any ordinary DNS repair occurs on the next healthy round.
- The private state directory contains instance-keyed JSON and lock files. State is atomically replaced and fsynced; a round is reserved before observation and each attempt before mutation. Interrupted rounds count as failures, including a killed third round. Corrupt state fails closed, never silently resets. Normal cleanup still reconciles an already-started IP change and releases detached allocations even when a later check fails.
- The function entrypoint also requires a durable shared POSIX volume. An ephemeral serverless `/tmp` directory is **not** a supported persistence fallback across cold starts.

To manually clear a circuit without checking or changing IPs, run the command with the same environment and state directory:

```bash
/opt/host-ip-swapper/venv/bin/host-ip-swapper --reset-circuit
```

The equivalent function event is `{"reset_circuit": true}`. It cannot be combined with a non-off forced replacement. The next scheduled round applies the normal health checks and budget. The former `HOST_IP_SWAP_MAX_RETRY` setting is no longer used; the two-attempt and three-round safety ceilings are fixed.

## ServerChan notifications

Notifications require both `SERVERCHAN_ENABLED=true` and a nonempty `SERVERCHAN_SENDKEY`. Notification titles stay within ServerChan Turbo's 32-character limit (`[<label>] IP swap: swapped N/2`, `recovered`, `failed N/3`, `blocked N/3`, or `circuit paused`, where `<label>` is the leading DNS label) and summarize the **whole round** rather than individual IP replacements. The card contains `Domain`, `Summary` (result, consecutive failures, and attempt count), sanitized `Detail` (what failed, was blocked, or recovered), and UTC `Time`; neither title nor card includes IP addresses or instance names. The third failed round reports `circuit paused` in that same notification. Subsequent paused checks are silent; natural recovery sends one recovery notice. Healthy checks and successful DNS-only repairs without a previous failure remain silent.
Delivery uses the [ServerChan Turbo API](https://sct.ftqq.com/) with a ten-second timeout and no retries. Delivery failures emit a warning without exposing the SendKey and do not interrupt IP recovery or DNS updates. Store the SendKey in your runtime's secret configuration, never in the repository.

## Regression checks

```bash
python -m unittest discover -s tests -v
```