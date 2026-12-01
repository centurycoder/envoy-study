# Lab configuration sources

Save the Envoy configurations you write here. The lab setup creates the directories as needed; it does not generate your answers. Each Compose command is run from the repository root.

| Lab | Author and keep in Git |
|---|---|
| 1–5 | `configs/lab1/envoy.yaml` through `configs/lab5/envoy.yaml` |
| 6 | `configs/lab6/sidecar-a.yaml`, `sidecar-b.yaml`, `sidecar-c.yaml` |
| 7 | `configs/lab7/sidecar-a.yaml`, `egress.yaml` |
| 8–11 | `configs/lab8/envoy.yaml` through `configs/lab11/envoy.yaml`; save Lab 11 incident variants in `configs/lab11/` |
| 12 | `configs/lab12/` for bootstraps, discovery resources, and snapshot sources |
| Capstone | `configs/capstone/` for proxy bootstraps and ADS snapshot sources |

Use a new file for an experiment you want to compare later. Add a short note next to it: what you changed, what you expected, and the request, admin output, or counter that proved the result. If you have an older draft under `.state/`, copy it to the correct lab directory before editing it. The generic `.state/work/envoy.yaml` is only the last applied primary config; check which lab it came from before copying it.

Validate and run a single-proxy config with `sh lab.sh check configs/lab1/envoy.yaml` and `sh lab.sh run configs/lab1/envoy.yaml`. Use `sh lab.sh proxy SERVICE FILE` for sidecars and egress. Edit the tracked input, not the applied copy. Keep private keys, live container or Pod IPs, generated DiscoveryResponses and publisher state in `.state/`; commit portable sources instead. See the [architecture and runner workflow](../README.md#lab-architecture).

## Reference archive — after the exercise

[`reference/`](reference/) contains the pre-existing Lab 1, Lab 2 and filesystem xDS examples. They are preserved for comparison, not used by setup commands or linked as answers in the exercises. The xDS examples reflect the earlier resource workflow, so use the current Lab 12 instructions for your own files.
