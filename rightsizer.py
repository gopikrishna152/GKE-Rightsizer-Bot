#!/usr/bin/env python3
"""
GKE Autopilot Right-Sizing Bot
==============================
Runs as a CronJob. For each deployment in target namespaces that has been
running >= 7 days and hasn't been audited recently:
  1. Fetches 7-day peak CPU/memory from GCP Cloud Monitoring (Managed Prometheus)
  2. Calculates optimal requests/limits applying Autopilot constraints
  3. Compares against current requests; if waste > threshold, sends Teams alert
  4. Marks the deployment as audited (annotation) to avoid duplicate alerts

Environment variables:
  GCP_PROJECT_ID         - your GCP project id (required)
  NAMESPACES             - comma-separated, default "production"
  TEAMS_WEBHOOK_URL      - Microsoft Teams incoming webhook URL (required)
  HEADROOM_MULTIPLIER    - CPU/mem headroom factor, default "3.0"
  WASTE_THRESHOLD_PCT    - notify if pod is over-provisioned by this %, default "50"
  AUDIT_COOLDOWN_DAYS    - skip re-alert if audited within this many days, default "14"
  DRY_RUN                - if "true", only logs, no Teams messages, default "false"
"""

import os
import sys
import math
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from kubernetes import client, config
from google.auth import default as google_default_auth
from google.auth.transport.requests import Request as GoogleAuthRequest

# ---------- Config ----------
PROJECT_ID = os.environ["GCP_PROJECT_ID"]
NAMESPACES = [ns.strip() for ns in os.environ.get("NAMESPACES", "production").split(",")]
TEAMS_WEBHOOK = os.environ["TEAMS_WEBHOOK_URL"]
HEADROOM = float(os.environ.get("HEADROOM_MULTIPLIER", "3.0"))
WASTE_PCT = float(os.environ.get("WASTE_THRESHOLD_PCT", "50"))
COOLDOWN_DAYS = int(os.environ.get("AUDIT_COOLDOWN_DAYS", "14"))
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"
MIN_AGE_DAYS = 7
AUDIT_ANNOTATION = "rightsizer.steerhealth.io/last-audited"
SKIP_ANNOTATION = "rightsizer.steerhealth.io/skip"

# Autopilot constraints (General Purpose compute class)
AP_MIN_CPU_MILLI = 50
AP_MIN_MEM_MIB = 52
AP_MIN_RATIO = 1.0   # GiB per vCPU
AP_MAX_RATIO = 6.5   # GiB per vCPU

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("rightsizer")


# ---------- Parsing helpers ----------
def parse_cpu_to_milli(v: Optional[str]) -> int:
    """Convert k8s CPU string to millicores. Accepts '100m', '1', '1.5', None."""
    if v is None:
        return 0
    v = str(v).strip()
    if v.endswith("m"):
        return int(v[:-1])
    return int(float(v) * 1000)


def parse_mem_to_mib(v: Optional[str]) -> int:
    """Convert k8s memory string to MiB. Accepts '512Mi', '1Gi', '107374183', None."""
    if v is None:
        return 0
    v = str(v).strip()
    multipliers = {
        "Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024 * 1024,
        "K": 1 / 1024 * 0.976, "M": 0.953, "G": 953.7, "T": 976562.5,
    }
    for suffix, mult in multipliers.items():
        if v.endswith(suffix):
            return int(float(v[: -len(suffix)]) * mult)
    return int(int(v) / 1024 / 1024)


def format_cpu(milli: int) -> str:
    if milli >= 1000 and milli % 1000 == 0:
        return str(milli // 1000)
    return f"{milli}m"


def format_mem(mib: int) -> str:
    if mib >= 1024 and mib % 1024 == 0:
        return f"{mib // 1024}Gi"
    return f"{mib}Mi"


# ---------- Right-sizing logic (the same rules you used manually) ----------
def round_cpu_milli(m: int) -> int:
    for s in [50, 100, 150, 200, 250, 300, 400, 500, 750, 1000, 1500, 2000, 3000]:
        if m <= s:
            return s
    return math.ceil(m / 1000) * 1000


def round_mem_mib(mi: int) -> int:
    for s in [128, 256, 512, 768, 1024, 1536, 2048, 3072, 4096, 6144, 8192]:
        if mi <= s:
            return s
    return math.ceil(mi / 1024) * 1024


def recommend(peak_cpu_milli: int, peak_mem_mib: int) -> tuple[int, int]:
    """
    Given observed 7-day peak usage per pod, return (cpu_milli, mem_mib)
    that satisfy: HEADROOM × peak, Autopilot minimums, and the 1:1 — 1:6.5 ratio.
    """
    cpu = max(int(peak_cpu_milli * HEADROOM), AP_MIN_CPU_MILLI)
    mem = max(int(peak_mem_mib * HEADROOM), AP_MIN_MEM_MIB)
    cpu = round_cpu_milli(cpu)
    mem = round_mem_mib(mem)

    # Enforce ratio
    while True:
        ratio = (mem / 1024) / (cpu / 1000)  # GiB per vCPU
        if ratio > AP_MAX_RATIO:
            # too much memory per CPU → bump CPU
            needed_cpu = math.ceil(((mem / 1024) / AP_MAX_RATIO) * 1000)
            cpu = round_cpu_milli(needed_cpu)
        elif ratio < AP_MIN_RATIO:
            # too much CPU per memory → bump memory
            needed_mem = math.ceil((cpu / 1000) * 1024)
            mem = round_mem_mib(needed_mem)
        else:
            break
    return cpu, mem


# ---------- GCP Cloud Monitoring (PromQL) ----------
def get_gcp_token() -> str:
    creds, _ = google_default_auth(
        scopes=["https://www.googleapis.com/auth/monitoring.read"]
    )
    creds.refresh(GoogleAuthRequest())
    return creds.token


def query_promql(query: str) -> dict:
    """Query GCP Managed Prometheus."""
    url = (
        f"https://monitoring.googleapis.com/v1/projects/{PROJECT_ID}"
        f"/location/global/prometheus/api/v1/query"
    )
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {get_gcp_token()}"},
        data={"query": query},
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json()


def fetch_7day_peak(namespace: str, workload_label_value: str) -> tuple[int, int]:
    """
    Returns (peak_cpu_milli_per_pod, peak_mem_mib_per_pod) over the last 7 days.

    Uses sum-then-divide-by-replicas? No — uses max-of-individual-pods, which is
    what you actually need to size a single pod's request.
    """
    cpu_query = (
        'max_over_time('
        '  max by (pod) ('
        '    rate(kubernetes_io:container_cpu_core_usage_time{'
        f'      namespace_name="{namespace}",'
        f'      pod_name=~"{workload_label_value}-.*"'
        '    }[5m])'
        '  )[7d:5m]'
        ') * 1000'
    )
    mem_query = (
        'max_over_time('
        '  max by (pod) ('
        '    kubernetes_io:container_memory_used_bytes{'
        f'      namespace_name="{namespace}",'
        f'      pod_name=~"{workload_label_value}-.*"'
        '    }'
        '  )[7d:5m]'
        ') / 1024 / 1024'
    )

    cpu_resp = query_promql(cpu_query)
    mem_resp = query_promql(mem_query)

    def take_max(resp):
        results = resp.get("data", {}).get("result", [])
        if not results:
            return 0
        return max(float(r["value"][1]) for r in results)

    return int(take_max(cpu_resp)), int(take_max(mem_resp))


# ---------- Kubernetes interaction ----------
def load_k8s():
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


def list_eligible_deployments():
    """Yield (deployment, namespace, age_days, container, requests) for each candidate."""
    apps = client.AppsV1Api()
    now = datetime.now(timezone.utc)
    cooldown_cutoff = now - timedelta(days=COOLDOWN_DAYS)
    age_cutoff = now - timedelta(days=MIN_AGE_DAYS)

    for ns in NAMESPACES:
        deployments = apps.list_namespaced_deployment(namespace=ns).items
        for d in deployments:
            anns = d.metadata.annotations or {}
            if anns.get(SKIP_ANNOTATION, "").lower() == "true":
                continue
            last_audit = anns.get(AUDIT_ANNOTATION)
            if last_audit:
                try:
                    if datetime.fromisoformat(last_audit) > cooldown_cutoff:
                        continue
                except ValueError:
                    pass
            created = d.metadata.creation_timestamp
            if created > age_cutoff:
                continue  # too young, not enough data
            containers = d.spec.template.spec.containers
            if not containers:
                continue
            # We only audit the first container; multi-container is uncommon for prod apps.
            c = containers[0]
            yield d, ns, (now - created).days, c


def annotate_audited(deployment_name: str, namespace: str):
    apps = client.AppsV1Api()
    patch = {
        "metadata": {
            "annotations": {
                AUDIT_ANNOTATION: datetime.now(timezone.utc).isoformat()
            }
        }
    }
    apps.patch_namespaced_deployment(deployment_name, namespace, patch)


# ---------- Teams notification ----------
def send_teams_card(title: str, sections: list, action_url: Optional[str] = None):
    if DRY_RUN:
        log.info("DRY_RUN: would send Teams card: %s", title)
        return
    card = {
        "@type": "MessageCard",
        "@context": "https://schema.org/extensions",
        "themeColor": "F2A93B",
        "summary": title,
        "title": title,
        "sections": sections,
    }
    if action_url:
        card["potentialAction"] = [{
            "@type": "OpenUri",
            "name": "View in GCP Console",
            "targets": [{"os": "default", "uri": action_url}],
        }]
    r = requests.post(TEAMS_WEBHOOK, json=card, timeout=20)
    r.raise_for_status()


def build_teams_message(
    ns: str, deployment: str, replicas: int, age_days: int,
    cpu_used: int, mem_used: int,
    cpu_req: int, mem_req: int,
    cpu_lim: int, mem_lim: int,
    cpu_rec: int, mem_rec: int,
    cpu_waste_pct: float, mem_waste_pct: float,
    monthly_savings: float,
):
    yaml_patch = (
        "resources:\n"
        "  requests:\n"
        f"    cpu: \"{format_cpu(cpu_rec)}\"\n"
        f"    memory: \"{format_mem(mem_rec)}\"\n"
        "  limits:\n"
        f"    cpu: \"{format_cpu(cpu_rec * 2 if cpu_rec < 500 else cpu_rec * 2)}\"\n"
        f"    memory: \"{format_mem(mem_rec)}\""
    )
    kubectl_cmd = (
        f"kubectl set resources deployment/{deployment} -n {ns} "
        f"--requests=cpu={format_cpu(cpu_rec)},memory={format_mem(mem_rec)} "
        f"--limits=cpu={format_cpu(max(cpu_rec * 2, 500))},memory={format_mem(mem_rec)}"
    )

    sections = [
        {
            "activityTitle": f"`{deployment}` in `{ns}`",
            "activitySubtitle": f"{replicas} replicas · {age_days}d old · ${monthly_savings:.0f}/mo potential savings",
            "facts": [
                {"name": "7-day peak usage (per pod)", "value": f"CPU `{format_cpu(cpu_used)}` · Memory `{format_mem(mem_used)}`"},
                {"name": "Current requests", "value": f"CPU `{format_cpu(cpu_req)}` · Memory `{format_mem(mem_req)}`"},
                {"name": "Current limits", "value": f"CPU `{format_cpu(cpu_lim)}` · Memory `{format_mem(mem_lim)}`"},
                {"name": "Over-provisioning", "value": f"CPU `{cpu_waste_pct:.0f}%` · Memory `{mem_waste_pct:.0f}%`"},
                {"name": "Recommended requests", "value": f"CPU `{format_cpu(cpu_rec)}` · Memory `{format_mem(mem_rec)}`"},
            ],
            "markdown": True,
        },
        {
            "title": "Apply with kubectl",
            "text": f"```\n{kubectl_cmd}\n```",
            "markdown": True,
        },
        {
            "title": "YAML patch",
            "text": f"```yaml\n{yaml_patch}\n```",
            "markdown": True,
        },
    ]

    title = f"💰 Right-sizing opportunity: {deployment}"
    console_url = (
        f"https://console.cloud.google.com/kubernetes/deployment/global/"
        f"prod-autopilot-cluster-1/{ns}/{deployment}/overview?project={PROJECT_ID}"
    )
    send_teams_card(title, sections, action_url=console_url)


# ---------- Cost estimation (rough, Autopilot Balanced) ----------
CPU_PER_MO = 0.0573 * 730
MEM_PER_MO = 0.00715 * 730


def cost(cpu_milli: int, mem_mib: int, replicas: int) -> float:
    return (cpu_milli / 1000) * replicas * CPU_PER_MO + (mem_mib / 1024) * replicas * MEM_PER_MO


# ---------- Main ----------
def main():
    load_k8s()
    log.info("Starting right-sizer (project=%s, namespaces=%s, dry_run=%s)",
             PROJECT_ID, NAMESPACES, DRY_RUN)
    audited = 0
    flagged = 0
    for deployment, ns, age, container in list_eligible_deployments():
        name = deployment.metadata.name
        replicas = deployment.spec.replicas or 1

        # Current requests/limits
        req = (container.resources.requests or {}) if container.resources else {}
        lim = (container.resources.limits or {}) if container.resources else {}
        cpu_req = parse_cpu_to_milli(req.get("cpu"))
        mem_req = parse_mem_to_mib(req.get("memory"))
        cpu_lim = parse_cpu_to_milli(lim.get("cpu"))
        mem_lim = parse_mem_to_mib(lim.get("memory"))

        if cpu_req == 0 or mem_req == 0:
            log.info("Skipping %s/%s — no resource requests set", ns, name)
            continue

        # Fetch 7-day peak
        try:
            cpu_used, mem_used = fetch_7day_peak(ns, name)
        except Exception as e:
            log.warning("Metrics fetch failed for %s/%s: %s", ns, name, e)
            continue

        if cpu_used == 0 and mem_used == 0:
            log.info("%s/%s has no usage data, skipping", ns, name)
            continue

        # Compute recommendation
        cpu_rec, mem_rec = recommend(cpu_used, mem_used)

        # Over-provisioning %: (req - rec) / req
        cpu_waste = max(0, (cpu_req - cpu_rec) / cpu_req * 100)
        mem_waste = max(0, (mem_req - mem_rec) / mem_req * 100)

        log.info(
            "%s/%s: peak=(%dm, %dMi) curReq=(%dm, %dMi) rec=(%dm, %dMi) waste=(%d%%, %d%%)",
            ns, name, cpu_used, mem_used, cpu_req, mem_req, cpu_rec, mem_rec,
            cpu_waste, mem_waste
        )
        audited += 1

        # Only alert if savings are meaningful
        if cpu_waste < WASTE_PCT and mem_waste < WASTE_PCT:
            log.info("%s/%s within tolerance, marking audited", ns, name)
            if not DRY_RUN:
                annotate_audited(name, ns)
            continue

        current_cost = cost(cpu_req, mem_req, replicas)
        new_cost = cost(cpu_rec, mem_rec, replicas)
        savings = current_cost - new_cost

        # Only alert if savings > $5/mo (filter noise)
        if savings < 5:
            log.info("%s/%s savings too small ($%.2f), skipping alert", ns, name, savings)
            if not DRY_RUN:
                annotate_audited(name, ns)
            continue

        flagged += 1
        build_teams_message(
            ns, name, replicas, age,
            cpu_used, mem_used,
            cpu_req, mem_req,
            cpu_lim, mem_lim,
            cpu_rec, mem_rec,
            cpu_waste, mem_waste,
            savings,
        )
        if not DRY_RUN:
            annotate_audited(name, ns)

    log.info("Run complete. Audited=%d, flagged=%d", audited, flagged)


if __name__ == "__main__":
    main()