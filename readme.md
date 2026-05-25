# GKE Rightsizer

Automated Kubernetes resource right-sizing for GKE workloads.

## Overview

Kubernetes resource overprovisioning is one of the most common sources of unnecessary cloud spend in production clusters.

In many environments, CPU and memory requests are configured conservatively during initial deployment and are rarely revisited afterward. Over time, workloads evolve, traffic patterns change, and resource allocations become disconnected from actual usage.

This becomes particularly expensive in environments such as Google Kubernetes Engine (GKE) Autopilot, where billing is heavily influenced by requested resources rather than real utilization.

Common operational issues include:

- Memory requests significantly higher than actual usage
- CPU requests configured too aggressively
- Legacy workloads retaining outdated sizing
- Teams deploying generic templates without workload-specific tuning
- Increased node scaling caused by inflated requests
- Reduced cluster bin-packing efficiency

GKE Rightsizer addresses this by running scheduled historical resource analysis against Kubernetes Deployments and generating actionable right-sizing recommendations.

The tool:

1. Collects historical CPU and memory utilization data
2. Compares usage against configured requests and limits
3. Applies configurable recommendation thresholds
4. Calculates potential waste reduction
5. Sends operational recommendations to Microsoft Teams

Recommendations are advisory only. No workload modifications are applied automatically.

Historical analysis is critical because instantaneous metrics frequently produce inaccurate sizing recommendations. The tool evaluates utilization over a configurable lookback period to better reflect production workload behavior.

---

## Features

- Automated daily Kubernetes workload analysis
- CPU and memory recommendation engine
- Microsoft Teams Incoming Webhook notifications
- DRY_RUN validation mode
- Namespace include/exclude filtering
- Configurable utilization thresholds
- RBAC-scoped Kubernetes permissions
- Multi-environment deployment support
- GKE Workload Identity authentication
- Artifact Registry image hosting
- Kubernetes-native CronJob execution
- Deployment-level recommendation reporting
- Configurable minimum savings thresholds

---

## Architecture

### Components

| Component | Purpose |
|---|---|
| Kubernetes CronJob | Executes scheduled workload analysis |
| Python Analysis Container | Collects metrics and generates recommendations |
| Metrics API / Prometheus | Source of CPU and memory utilization |
| Kubernetes ServiceAccount | Pod identity inside the cluster |
| GKE Workload Identity | Secure GCP authentication |
| ClusterRole | Read-only Kubernetes permissions |
| ClusterRoleBinding | Binds RBAC permissions |
| Kubernetes Secret | Stores Teams webhook URL |
| Artifact Registry | Stores container image |
| Microsoft Teams Webhook | Receives recommendation notifications |

### Workflow

```text
GKE Cluster
    ↓
Kubernetes CronJob
    ↓
Python Rightsizer Container
    ↓
Metrics Collection
    ↓
Recommendation Engine
    ↓
Microsoft Teams Webhook
```

## Prerequisites

- Existing GKE cluster
- Configured kubectl access
- Installed gcloud CLI
- Artifact Registry API enabled
- Microsoft Teams Incoming Webhook URL
- Kubernetes Metrics Server or Prometheus metrics source

## Configuration

| Environment Variable | Description |
|---|---|
| `DRY_RUN` | Enables validation mode without sending production recommendations |
| `TEAMS_WEBHOOK_URL` | Microsoft Teams Incoming Webhook URL |
| `CPU_UTILIZATION_THRESHOLD` | CPU utilization threshold for recommendations |
| `MEMORY_UTILIZATION_THRESHOLD` | Memory utilization threshold for recommendations |
| `LOOKBACK_DAYS` | Number of days to analyze historical usage |
| `INCLUDED_NAMESPACES` | Comma-separated namespaces to include |
| `EXCLUDED_NAMESPACES` | Comma-separated namespaces to exclude |
| `MINIMUM_SAVINGS_PERCENT` | Minimum estimated savings before reporting |
| `LOG_LEVEL` | Application logging level |

## Installation

### Create Artifact Registry Repository

```bash
gcloud artifacts repositories create gke-rightsizer \
  --repository-format=docker \
  --location=us-central1
```

### Build and Push Container Image

```bash
gcloud builds submit \
  --tag us-central1-docker.pkg.dev/PROJECT_ID/gke-rightsizer/rightsizer:latest
```

### Deploy Kubernetes Resources

```bash
kubectl apply -f k8s/
```

## Example Recommendation Output

```text
GKE Rightsizer Recommendation

Cluster: production-gke
Namespace: payments
Deployment: payment-worker

Current Requests
----------------
CPU:    1000m
Memory: 2048Mi

Observed Peak Usage (7d)
------------------------
CPU:    180m
Memory: 620Mi

Suggested Requests
------------------
CPU:    300m
Memory: 768Mi

Estimated Reduction
-------------------
CPU Waste Reduction:     70%
Memory Waste Reduction:  62%
```

## Project Structure

```text
.
├── app/
├── k8s/
├── Dockerfile
├── requirements.txt
├── README.md
```

## Security Considerations

- Use least-privilege RBAC permissions
- Avoid cluster-admin bindings
- Store webhook URLs in Kubernetes Secrets
- Use Workload Identity instead of static credentials
- Enable DRY_RUN before production rollout

## Future Improvements

- Slack notification support
- Native Prometheus integration
- Multi-cluster aggregation
- Historical utilization dashboards

## License

This project is licensed under the MIT License.
# GKE-Rightsizer-Bot
