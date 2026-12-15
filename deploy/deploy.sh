#!/usr/bin/env bash
# Deploy the finance app as a private, Tailscale-only server on Google Cloud.
# Same shape as logseq-sync-gcp: a small VM with no public IP, Tailscale Serve as the only
# way in, a separate data disk with daily snapshots. On top of that: the app's own
# database backups go to a bucket the server can add to but not delete from.
#
# Run it yourself, from a machine with an authenticated gcloud (Cloud Shell works), in a
# checkout of this repository:
#
#   PROJECT_ID=my-project ALLOWED_LOGINS=you@example.com ./deploy/deploy.sh
#
# Safe to re-run: existing resources are left as they are, the image is rebuilt and the
# VM picks it up. Read deploy/README.md first; it lists what to set up in Tailscale.
set -euo pipefail
cd "$(dirname "$0")/.."

: "${PROJECT_ID:?Set PROJECT_ID, e.g. PROJECT_ID=my-project ./deploy/deploy.sh}"
REGION="${REGION:-us-central1}"
ZONE="${ZONE:-${REGION}-a}"
NAME="${NAME:-finance}"                    # VM name AND Tailscale hostname
MACHINE_TYPE="${MACHINE_TYPE:-e2-micro}"   # 1 GB RAM is enough for one household
DISK_TYPE="${DISK_TYPE:-pd-standard}"
DATA_DISK_GB="${DATA_DISK_GB:-10}"
IMAGE_FAMILY="${IMAGE_FAMILY:-debian-12}"
SNAPSHOT_DAYS="${SNAPSHOT_DAYS:-14}"
BACKUP_BUCKET="${BACKUP_BUCKET:-${PROJECT_ID}-finance-backups}"
BACKUP_PREFIX="${BACKUP_PREFIX:-finance-backups/}"
BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-30}"  # scheduled backups older than this are removed by the bucket
# Comma-separated Tailscale logins allowed to open the app; empty = anyone the tailnet lets in.
# Left unset on a re-deploy, the VM keeps the list it has. Set it (even to "") to change it.
ALLOWED_LOGINS_GIVEN="${ALLOWED_LOGINS+yes}"
ALLOWED_LOGINS="${ALLOWED_LOGINS:-}"
AI_HOME_RUNNER="${AI_HOME_RUNNER:-1}"       # let a home computer collect AI work (home_runner.py)

# To share an existing private network and its Cloud NAT in the same project instead of paying
# for a second NAT, set all four, e.g. NET=logseq-net SUBNET=logseq-subnet ROUTER=logseq-router NAT=logseq-nat.
NET="${NET:-finance-net}"; SUBNET="${SUBNET:-finance-subnet}"; SUBNET_RANGE="${SUBNET_RANGE:-10.81.0.0/24}"
ROUTER="${ROUTER:-finance-router}"; NAT="${NAT:-finance-nat}"
SA_NAME=finance-vm; SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
SECRET=finance-ts-authkey
DATA_DISK="${NAME}-data"; POLICY=finance-daily-snapshots
REPO=finance; IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/app:latest"

say()    { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
exists() { "$@" >/dev/null 2>&1; }
# One gcloud call that gives up after a minute (where `timeout` exists; macOS lacks it), so a
# hung connection can't stop the script the way gcloud's own long wait can.
short()  { if command -v timeout >/dev/null; then timeout 60 "$@"; else "$@"; fi; }
vm_status() { short gcloud compute instances describe "$NAME" --zone "$ZONE" --format 'value(status)' 2>/dev/null | tr -d '\r' || true; }
# wait_vm STATUS SECONDS: poll until the VM reports STATUS; fails after SECONDS.
wait_vm() {
  local want="$1" limit="$2" waited=0 now
  while :; do
    now="$(vm_status)"
    printf '\r  VM: %-14s' "${now:-unknown}"
    [[ "$now" == "$want" ]] && { echo; return 0; }
    (( waited >= limit )) && { echo; return 1; }
    sleep 5; waited=$((waited + 5))
  done
}
# guest KEY: what the VM's startup script reported under finance/KEY ("" if nothing yet).
guest() { short gcloud compute instances get-guest-attributes "$NAME" --zone "$ZONE" \
            --query-path "finance/$1" --format 'value(value)' 2>/dev/null | tr -d '\r' || true; }

[[ -s static/build/tailwind.css ]] || {
  echo "static/build/tailwind.css is missing. Run: python scripts/build_css.py" >&2; exit 1; }

# For this run only: the default project of whoever runs the script is left alone.
# Never stop to ask (a hidden "enable this API?" question would hang the script).
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
export CLOUDSDK_CORE_PROJECT="$PROJECT_ID"
VM_EXISTS=0; exists gcloud compute instances describe "$NAME" --zone "$ZONE" && VM_EXISTS=1

if [[ "$VM_EXISTS" == 1 && -z "$ALLOWED_LOGINS_GIVEN" ]]; then
  # A re-deploy must not quietly open the app to the whole tailnet: keep the list the VM has.
  ALLOWED_LOGINS="$(gcloud compute instances describe "$NAME" --zone "$ZONE"     --format 'value(metadata.items.allowed-logins)' 2>/dev/null | tr -d '\r' | tr ';' ',')"
fi
if [[ -n "$ALLOWED_LOGINS" ]]; then
  echo "Allowed logins: $(tr ',' '
' <<<"$ALLOWED_LOGINS" | grep -c .) (only they can open the app)"
else
  echo "Allowed logins: none set, so anyone the tailnet policy lets reach tag:finance can open the app"
fi

if [[ "$VM_EXISTS" == 0 ]]; then
  if [[ -z "${TS_AUTHKEY:-}" ]]; then
    echo "Paste a Tailscale auth key (one-off, pre-approved, tagged tag:finance):"
    read -rs TS_AUTHKEY; echo
  fi
  TS_AUTHKEY="${TS_AUTHKEY//$'\r'/}"; TS_AUTHKEY="${TS_AUTHKEY// /}"   # strip CR/spaces from Windows pastes
  [[ "$TS_AUTHKEY" == tskey-* ]] || { echo "That doesn't look like a Tailscale auth key." >&2; exit 1; }
fi

say "Enabling APIs"
gcloud services enable compute.googleapis.com secretmanager.googleapis.com iap.googleapis.com \
  artifactregistry.googleapis.com cloudbuild.googleapis.com storage.googleapis.com

say "Network: private VPC, no public IP, egress via Cloud NAT"
exists gcloud compute networks describe "$NET" || \
  gcloud compute networks create "$NET" --subnet-mode=custom
exists gcloud compute networks subnets describe "$SUBNET" --region "$REGION" || \
  gcloud compute networks subnets create "$SUBNET" --network "$NET" --region "$REGION" \
    --range "$SUBNET_RANGE" --enable-private-ip-google-access
# New VPCs deny all ingress by default. The ONLY inbound rule: SSH from Google's IAP proxy.
exists gcloud compute firewall-rules describe "${NET}-allow-iap-ssh-${NAME}" || \
  gcloud compute firewall-rules create "${NET}-allow-iap-ssh-${NAME}" --network "$NET" \
    --direction INGRESS --action ALLOW --rules tcp:22 \
    --source-ranges 35.235.240.0/20 --target-tags "$NAME"
exists gcloud compute routers describe "$ROUTER" --region "$REGION" ||   gcloud compute routers create "$ROUTER" --network "$NET" --region "$REGION"
exists gcloud compute routers nats describe "$NAT" --router "$ROUTER" --region "$REGION" ||   gcloud compute routers nats create "$NAT" --router "$ROUTER" --region "$REGION"     --auto-allocate-nat-external-ips --nat-all-subnet-ip-ranges

say "Least-privilege service account"
exists gcloud iam service-accounts describe "$SA_EMAIL" || {
  gcloud iam service-accounts create "$SA_NAME" --display-name "Finance app VM"
  sleep 10   # IAM propagation
}
for role in roles/logging.logWriter roles/monitoring.metricWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$SA_EMAIL" \
    --role "$role" --condition=None >/dev/null
done

say "Backup bucket: private, the server can add and read but never delete"
exists gcloud storage buckets describe "gs://$BACKUP_BUCKET" || \
  gcloud storage buckets create "gs://$BACKUP_BUCKET" --location "$REGION" \
    --uniform-bucket-level-access --public-access-prevention --soft-delete-duration=30d
LIFECYCLE="$(mktemp)"
cat > "$LIFECYCLE" <<EOF
{"rule": [{"action": {"type": "Delete"},
           "condition": {"age": ${BACKUP_KEEP_DAYS}, "matchesPrefix": ["${BACKUP_PREFIX}"], "matchesSuffix": ["_scheduled.db"]}}]}
EOF
gcloud storage buckets update "gs://$BACKUP_BUCKET" --lifecycle-file "$LIFECYCLE" >/dev/null
rm -f "$LIFECYCLE"
# objectCreator can add new objects but not overwrite or delete; objectViewer can list and read.
for role in roles/storage.objectCreator roles/storage.objectViewer; do
  gcloud storage buckets add-iam-policy-binding "gs://$BACKUP_BUCKET" \
    --member "serviceAccount:$SA_EMAIL" --role "$role" >/dev/null
done

say "Building the app image"
exists gcloud artifacts repositories describe "$REPO" --location "$REGION" || \
  gcloud artifacts repositories create "$REPO" --repository-format docker --location "$REGION" \
    --description "Finance app images"
gcloud artifacts repositories add-iam-policy-binding "$REPO" --location "$REGION" \
  --member "serviceAccount:$SA_EMAIL" --role roles/artifactregistry.reader >/dev/null
gcloud builds submit --tag "$IMAGE" .

say "Data disk + daily snapshots (kept ${SNAPSHOT_DAYS} days)"
exists gcloud compute disks describe "$DATA_DISK" --zone "$ZONE" || \
  gcloud compute disks create "$DATA_DISK" --zone "$ZONE" --size "${DATA_DISK_GB}GB" --type "$DISK_TYPE"
exists gcloud compute resource-policies describe "$POLICY" --region "$REGION" || \
  gcloud compute resource-policies create snapshot-schedule "$POLICY" --region "$REGION" \
    --daily-schedule --start-time 09:00 --max-retention-days "$SNAPSHOT_DAYS" \
    --on-source-disk-delete keep-auto-snapshots
gcloud compute disks add-resource-policies "$DATA_DISK" --zone "$ZONE" \
  --resource-policies "$POLICY" >/dev/null 2>&1 || true

# Each run gets its own id. The VM reports it back once it is up, so a "ready" left over from an
# earlier boot is never taken for this one.
DEPLOY_ID="$(date -u +%Y%m%dT%H%M%SZ)"
METADATA="deploy-id=${DEPLOY_ID},ts-hostname=${NAME},ts-authkey-secret=${SECRET},app-image=${IMAGE},registry-host=${REGION}-docker.pkg.dev"
METADATA+=",backup-bucket=${BACKUP_BUCKET},backup-prefix=${BACKUP_PREFIX},ai-home-runner=${AI_HOME_RUNNER}"
# Logins contain commas between them; metadata values are comma-separated, so store them with ';'.
METADATA+=",allowed-logins=${ALLOWED_LOGINS//,/;}"

if [[ "$VM_EXISTS" == 0 ]]; then
  say "Storing the Tailscale auth key in Secret Manager (deleted after the VM joins)"
  if exists gcloud secrets describe "$SECRET"; then
    printf %s "$TS_AUTHKEY" | gcloud secrets versions add "$SECRET" --data-file=- >/dev/null
  else
    printf %s "$TS_AUTHKEY" | gcloud secrets create "$SECRET" --replication-policy automatic --data-file=- >/dev/null
  fi
  unset TS_AUTHKEY
  gcloud secrets add-iam-policy-binding "$SECRET" --member "serviceAccount:$SA_EMAIL" \
    --role roles/secretmanager.secretAccessor >/dev/null

  say "VM: Shielded, OS Login, no external IP"
  gcloud compute instances create "$NAME" --zone "$ZONE" \
    --machine-type "$MACHINE_TYPE" \
    --subnet "$SUBNET" --no-address \
    --image-family "$IMAGE_FAMILY" --image-project debian-cloud \
    --boot-disk-size 10GB --boot-disk-type "$DISK_TYPE" \
    --disk "name=${DATA_DISK},device-name=finance-data,mode=rw,boot=no,auto-delete=no" \
    --service-account "$SA_EMAIL" --scopes cloud-platform \
    --shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring \
    --tags "$NAME" \
    --metadata "enable-oslogin=TRUE,block-project-ssh-keys=TRUE,enable-guest-attributes=TRUE,serial-port-enable=FALSE,${METADATA}" \
    --metadata-from-file startup-script=deploy/startup.sh \
    --deletion-protection
else
  # A VM that runs the deploy watcher (finance-deploy-watch, set up by startup.sh) swaps in the
  # new image by itself when deploy-id changes: seconds offline, and no VM stop and start.
  # Older VMs, and stopped ones, get a clean stop and start instead.
  IN_PLACE=0
  [[ "$(vm_status)" == RUNNING && "$(guest watcher)" == 1 ]] && IN_PLACE=1
  if [[ "$IN_PLACE" == 1 ]]; then
    say "VM exists: updating its settings; it swaps in the new image itself (a few seconds offline)"
  else
    say "VM exists: updating its settings, then restarting it on the new image (about 3 minutes offline)"
  fi
  gcloud compute instances add-metadata "$NAME" --zone "$ZONE" \
    --metadata-from-file startup-script=deploy/startup.sh --metadata "$METADATA"
  if [[ "$IN_PLACE" == 1 ]]; then
    picked_up=0
    for _ in $(seq 1 18); do   # the watcher reacts within seconds; give it 3 minutes
      [[ "$(guest deploy-id)" == "$DEPLOY_ID" ]] && { picked_up=1; break; }
      sleep 10
    done
    if [[ "$picked_up" != 1 ]]; then
      echo "  the VM did not pick up the new version by itself; restarting it instead"
      IN_PLACE=0
    fi
  fi
  if [[ "$IN_PLACE" != 1 ]]; then
    # A clean shutdown and boot, not SSH: no SSH key is created on your account, and the startup
    # script (which runs on every boot) pulls the new image. The data disk is untouched.
    # Each step is sent without waiting (--async), then the VM's status is polled: gcloud's own
    # wait can hang until it times out after the stop has finished, which used to end the script
    # with the VM stopped and the app offline.
    START_BY_HAND="gcloud compute instances start $NAME --zone $ZONE --project $PROJECT_ID"
    echo "  stopping (a clean shutdown; usually under 3 minutes)"
    short gcloud compute instances stop "$NAME" --zone "$ZONE" --async >/dev/null 2>&1 || true
    if ! wait_vm TERMINATED 600; then
      echo "The VM did not stop within 10 minutes (it reports: $(vm_status)). Nothing was lost; run" >&2
      echo "this script again, or check the VM in the Cloud Console." >&2
      exit 1
    fi
    echo "  starting on the new image"
    started=0
    for attempt in 1 2 3; do
      short gcloud compute instances start "$NAME" --zone "$ZONE" --async >/dev/null 2>&1 || true
      if wait_vm RUNNING 180; then started=1; break; fi
      echo "  the VM has not started yet (attempt $attempt of 3); asking again"
    done
    if [[ "$started" != 1 ]]; then
      echo "The VM is STOPPED and the app is offline: it would not start (Google may be short of" >&2
      echo "$MACHINE_TYPE machines in $ZONE). Start it by hand; it boots the new image by itself:" >&2
      echo "  $START_BY_HAND" >&2
      exit 1
    fi
  fi
fi

say "Waiting for the server to come up (first boot takes 3-6 minutes, a restart about 2, an in-place update about 1)"
status=""
for _ in $(seq 1 90); do
  booted="$(gcloud compute instances get-guest-attributes "$NAME" --zone "$ZONE" \
    --query-path finance/deploy-id --format 'value(value)' 2>/dev/null | tr -d '\r' || true)"
  status=""
  if [[ "$booted" == "$DEPLOY_ID" ]]; then
    status="$(gcloud compute instances get-guest-attributes "$NAME" --zone "$ZONE" \
      --query-path finance/status --format 'value(value)' 2>/dev/null | tr -d '\r' || true)"
  fi
  printf '\r  status: %-40s' "${status:-booting}"
  [[ "$status" == ready || "$status" == error* ]] && break
  sleep 10
done
echo
if [[ "$status" != ready ]]; then
  echo "Bootstrap did not finish (status: ${status:-unknown}). Inspect logs with:" >&2
  echo "  gcloud compute ssh $NAME --zone $ZONE --tunnel-through-iap -- sudo journalctl -u google-startup-scripts -n 200" >&2
  exit 1
fi
URL="$(gcloud compute instances get-guest-attributes "$NAME" --zone "$ZONE" \
  --query-path finance/url --format 'value(value)' | tr -d '\r')"

if exists gcloud secrets describe "$SECRET"; then
  say "Removing the auth key from Secret Manager (Tailscale's state now lives on the VM)"
  gcloud secrets delete "$SECRET" --quiet
fi

cat <<EOF

  The finance app is up and reachable ONLY from your tailnet:

      $URL

  Backups:       gs://$BACKUP_BUCKET/$BACKUP_PREFIX  (daily; the server cannot delete them)
  Disk snapshots: daily, kept $SNAPSHOT_DAYS days
  Service account (give it run.invoker on a private AI service): $SA_EMAIL

  Admin shell (via IAP, no public SSH):
      gcloud compute ssh $NAME --zone $ZONE --tunnel-through-iap
  Restore drill, any time:
      gcloud compute ssh $NAME --zone $ZONE --tunnel-through-iap -- sudo docker exec finance flask --app app:create_app backups verify

  Next: deploy/README.md, "After the first deploy".
EOF
