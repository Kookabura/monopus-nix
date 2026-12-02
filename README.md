# monopus-nix
monOpus.io Linux client written on bash

## Install
curl -fsSL https://raw.githubusercontent.com/Kookabura/monopus-nix/develop/inst_wrapper.sh -o inst_wrapper.sh
bash inst_wrapper.sh

## Manual installation steps
1. Download latest zip package from https://github.com/Kookabura/monopus-nix/releases/latest
2. Unzip it somewhere
3. Run ./install.sh -k api_key
4. Check whether monopus service is running: systemctl status monopus
5. The client is installed in /opt/monopus/
6. Config file is located in /etc/monopus.cfg

You should get new server on monOpus.io panel with common checks.

## Docker monitoring

`check_docker` runs on the Linux agent, in `check_scripts/check_docker`.
It checks that every selected container is running and scans its stdout/stderr logs.

```sh
/opt/monopus/check_scripts/check_docker --containers monopus-worker-1 monopus-worker-2 --logs-since 300
```

- `--containers` accepts one or more full-name regular expressions, as before. Omit it to check all containers. A missing requested name/pattern or an empty container list produces CRITICAL.
- `--logs-since` sets the lookback window as a positive integer in seconds, without a suffix. Default: `300` (5 minutes); examples: `900` (15 minutes), `3600` (1 hour). Set it at least as long as the check interval to avoid gaps. Overlapping windows can report the same entry in consecutive checks; counts are per window, not cumulative.
- Running containers with no matching log lines return one `OK: all containers running; no error or warning log entries` message.
- A non-running container, an error log line or a warning log line produces CRITICAL. Output lists only problems, with container names, actual states and log counts.
- An inspection/log access failure (including an unsupported logging driver) produces UNKNOWN, without inventing zero log counts. A confirmed CRITICAL takes priority over UNKNOWN from another operation.
- Default detection uses declared text/JSON log severity, not arbitrary words in the message. Recognized prefixes include `INFO:root:...`, `ERROR:root:...`, `[WARNING] ...` and timestamp/module prefixes such as `2026-12-02 18:25:43 [check_worker] ERROR: ...`. JSON severity fields include `level`, `severity`, `levelname`, `severity_text`, `log.level` and nested `log.level`. ERROR/FATAL/CRITICAL/PANIC/EXCEPTION/TRACEBACK count as errors; WARN/WARNING count as warnings. INFO/DEBUG/TRACE/NOTICE and lines without a recognized severity are ignored, including bare JSON job parameters named `warning` or `critical`. Each matching line counts once; ANSI color codes are ignored. Use `--log-error-pattern` and `--log-warning-pattern` to override severity detection with case-insensitive regexes matching the full log line for other application formats. In regex mode an error match takes priority over a warning match on the same line.
- The obsolete `--status RUNNING` is accepted for existing configurations and can be removed. Other expected states are no longer supported.
- System warning/critical thresholds are unnecessary for this check: any matching error or warning is CRITICAL. Existing optional resource threshold arguments keep their own behavior.
- Two performance metrics are emitted for each container: `uptime_<name>` in seconds since the latest start (zero while stopped) and `log_events_<name>`, the sum of error and warning lines for the selected log window. The status message still shows error and warning counts separately. `--no-ok` keeps metrics enabled; only `--no-performance` suppresses them.

The companion `monopus` UI change supplies Russian/English metric labels and two lines per container on one shared Y axis: uptime and log-event counts. Deploy the agent script and UI changes together for the complete display.
