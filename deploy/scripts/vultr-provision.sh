#!/usr/bin/env bash
#
# Provision the Vultr side of the deployment from the WORKSTATION (not the
# VPS) with vultr-cli. It automates the console steps of
# docs/deploy/RUNBOOK.md: step 2 (SSH key), step 3 (firewall group), step 6
# (instance and data volume), and the region/plan pre-checks of section 3.
#
#   deploy/scripts/vultr-provision.sh plan      --region ID [--user-data FILE] [--ssh-pubkey FILE]
#   deploy/scripts/vultr-provision.sh apply     --region ID --user-data FILE --ssh-pubkey FILE
#                                               [--yes] [--allow-existing-instance]
#   deploy/scripts/vultr-provision.sh verify    [--region ID] [--user-data FILE]
#   deploy/scripts/vultr-provision.sh inventory
#
#   plan       Read-only. Checks the region, the plan, NVMe Block Storage and the
#              AlmaLinux 10 image, and lists msj* resources that already exist.
#   apply      Creates or reuses the SSH key and the firewall group, then creates
#              the instance and the data volume, then runs `verify`. Asks y/N
#              before each billable create (--yes skips the question).
#   verify     Read-only. Checks the deployed state against the runbook.
#   inventory  Read-only. Lists every instance, volume, snapshot, backup and
#              reserved IP on the account, so no billed resource is orphaned.
#
# This script never destroys anything. Deleting an instance or a volume is a
# manual decision: `vultr-cli instance delete` / `vultr-cli block-storage delete`,
# or the web console.
#
# Authentication: VULTR_API_KEY must be in the environment. vultr-cli reads it
# from there, so it never appears on a command line. Load it per shell with a
# leading space so the line stays out of shell history, e.g.
#   read -rs VULTR_API_KEY && export VULTR_API_KEY
#
# Residual exposure of the user-data (it carries a NetBird setup key):
#   - vultr-cli's `instance create` takes the user-data as the VALUE of
#     --userdata, not as a file path, so for the length of that one call the
#     text is in this process tree's argv and any local user can read it with
#     `ps`. Run this on a workstation you alone use.
#   - The key stays visible in the Vultr account and, from inside the box, at
#     the metadata service for the life of the instance. The runbook makes it
#     single-use, one-day and revoked after first boot.
#
# Requires: vultr-cli (tested with v3.8.0), jq.
# jq programs use $name variables inside single quotes on purpose.
# shellcheck disable=SC2016
set -Eeuo pipefail
set +x
PS4=''

# ---- Constants (nothing secret) ------------------------------------------
readonly PLAN_ID=vhp-2c-4gb-amd
readonly OS_NAME='AlmaLinux 10 x64'
readonly HOST_LABEL=msj-host
readonly FW_GROUP=msj
readonly VOL_LABEL=msj-data
readonly VOL_GB=20
readonly VOL_BLOCK_TYPE=high_perf             # Vultr's name for NVMe Block Storage
readonly NVME_REGION_OPTION=block_storage_high_perf
readonly SSH_KEY_NAME=msj-operator
# The one inert firewall rule: accept TCP 9 from TEST-NET-1 (RFC 5737), a
# documentation range that is never routed. A group with no rules filters
# nothing, so this rule is what turns the default drop on.
readonly RULE_IP_TYPE=v4
readonly RULE_PROTOCOL=tcp
readonly RULE_PORT=9
readonly RULE_SUBNET=192.0.2.1
readonly RULE_SIZE=32
readonly RULE_ACTION=accept
readonly PLACEHOLDER=REPLACE_WITH_ONE_OFF_SETUP_KEY
readonly WAIT_INSTANCE_S=600
readonly WAIT_VOLUME_S=300
readonly POLL_S=10
readonly MAX_USERDATA_BYTES=65536

# ---- Messages and plumbing -----------------------------------------------
die() { printf 'vultr-provision: %s\n' "$*" >&2; exit 1; }
usage_die() { printf 'vultr-provision: %s\nRun with --help for usage.\n' "$*" >&2; exit 64; }
log() { printf '%s\n' "$*"; }
warn() { printf 'vultr-provision: warning: %s\n' "$*" >&2; }
# Internal invariants: conditions this script controls, not user or API input.
assert() { "$@" || die "internal error: assertion failed: $*"; }

errfile=$(mktemp "${TMPDIR:-/tmp}/vultr-provision.XXXXXX")
trap 'rm -f -- "$errfile"' EXIT
trap 'printf "vultr-provision: unexpected failure at line %s (status %s)\n" "$LINENO" "$?" >&2' ERR

usage() { awk 'NR >= 3 { if (/^#/) { sub(/^# ?/, ""); print } else exit }' "${BASH_SOURCE[0]}"; }

# vultr-cli's stderr, printable, redacted of the API key, bounded.
safe_err() {
  local s
  s=$(head -c 2000 "$errfile" | tr -d '\000-\010\013-\037')
  if [[ -n ${VULTR_API_KEY:-} ]]; then s=${s//"$VULTR_API_KEY"/'[redacted]'}; fi
  printf '%s' "${s:0:700}"
}

VOUT=""   # stdout of the last vultr-cli call
VERR=""   # failure description of the last failed vultr-cli call

# vcli_try <what> <vultr-cli args...>: JSON output in VOUT; status 1 and VERR
# set on failure. <what> names the operation; the arguments are never printed
# because one call carries the user-data.
vcli_try() {
  local what=$1 rc=0
  shift
  VOUT=$(vultr-cli --output json "$@" 2>"$errfile") || rc=$?
  if (( rc != 0 )); then
    VERR="$what: vultr-cli exited with status $rc. vultr-cli said: \"$(safe_err)\""
    VOUT=""
    return 1
  fi
  if ! printf '%s' "$VOUT" | jq -e . >/dev/null 2>&1; then
    VERR="$what: vultr-cli exited 0 but its output is not JSON (first 200 characters: \"${VOUT:0:200}\"). The vultr-cli output format may differ from what this script expects."
    VOUT=""
    return 1
  fi
}

# vcli <what> <args...>: as vcli_try, but a failure ends the script.
vcli() {
  vcli_try "$@" || die "$VERR
  Next: check VULTR_API_KEY is valid and that its Access Control allows this PC's current public IP (Vultr console > Account > API), then rerun."
}

# J <json> <jq args...>: run jq over a string, raw output.
J() { local json=$1; shift; printf '%s' "$json" | jq -r "$@"; }

# fetch_list <what> <key> <vultr-cli args...>: the array under <key> in LIST.
# Dies when the list is paged beyond one page of 500.
fetch_list() {
  local what=$1 key=$2 next
  shift 2
  vcli "$what" "$@"
  LIST=$(printf '%s' "$VOUT" | jq -ce --arg k "$key" \
    'if type=="object" and ((.[$k] // []) | type)=="array" then (.[$k] // []) else error("no array") end' 2>/dev/null) \
    || die "$what: the JSON has no \"$key\" array (top-level keys: $(J "$VOUT" 'if type=="object" then keys|join(",") else type end')). The vultr-cli output format may differ from what this script expects."
  next=$(J "$VOUT" '.meta.links.next // ""')
  [[ -z $next ]] || die "$what: more than 500 entries, which this script does not page through. Use the web console for this account."
  assert jq -e 'type=="array"' <<<"$LIST" >/dev/null
}

# find_one <what> <jq select filter taking $v> <value>: id of the single match
# in LIST into FOUND (empty when none); dies on more than one.
find_one() {
  local what=$1 filter=$2 value=$3 n
  n=$(J "$LIST" --arg v "$value" "[.[] | select($filter)] | length")
  case $n in
    0) FOUND="" ;;
    1) FOUND=$(J "$LIST" --arg v "$value" "[.[] | select($filter)][0].id") ;;
    *) die "$n ${what}s match \"$value\" ($(J "$LIST" --arg v "$value" "[.[] | select($filter) | .id] | join(\", \")")). The script will not guess which one is meant; delete the extras in the web console, then rerun." ;;
  esac
}

confirm() {
  if (( ASSUME_YES )); then log "  (--yes) $1"; return 0; fi
  [[ -t 0 ]] || die "a confirmation is needed for: $1. stdin is not a terminal; rerun interactively or pass --yes."
  local answer
  read -r -p "$1 [y/N] " answer
  [[ $answer == y || $answer == Y ]] || die "declined at: $1. Resources created so far are kept; list them with: $0 inventory"
}

# ---- Input validation ----------------------------------------------------
check_tools() {
  command -v vultr-cli >/dev/null || die "vultr-cli is not on PATH. Install it (https://github.com/vultr/vultr-cli/releases) and rerun."
  command -v jq >/dev/null || die "jq is not on PATH. Install it with your package manager and rerun."
  [[ -n ${VULTR_API_KEY:-} ]] || die "VULTR_API_KEY is not set. Create an API key in the Vultr console (Account > API), restricted by Access Control to this PC's IP, then in this shell run:  read -rs VULTR_API_KEY && export VULTR_API_KEY   (start the line with a space to keep it out of history)."
  [[ $VULTR_API_KEY != *[[:space:]]* ]] || die "VULTR_API_KEY contains whitespace; paste only the key itself."
  export VULTR_API_KEY
}

# The user-data holds a setup key. Refuse files that are unsafe to use.
validate_userdata() {
  local f=$1 real dir mode first
  [[ -f $f && -r $f ]] || die "user-data file $f does not exist or is not readable. Make a filled-in copy of deploy/cloud-init.yaml outside the repository (RUNBOOK step 5)."
  real=$(realpath -e -- "$f")
  dir=$(dirname -- "$real")
  if command -v git >/dev/null && git -C "$dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    die "user-data file $real is inside a git work tree. It holds a setup key and must never be committable; move it to a directory outside any repository (for example under ~/.cache) and rerun."
  fi
  mode=$(stat -c %a -- "$real")
  (( (8#$mode & 8#077) == 0 )) || die "user-data file $real has mode $mode: group or other can read it. Run: chmod 600 $real"
  [[ $(stat -c %u -- "$real") == "$EUID" ]] || die "user-data file $real is not owned by you; copy it to a file you own with mode 600."
  (( $(stat -c %s -- "$real") <= MAX_USERDATA_BYTES )) || die "user-data file $real is larger than $MAX_USERDATA_BYTES bytes, far beyond what cloud-init needs here; check you pointed at the right file."
  [[ -s $real ]] || die "user-data file $real is empty."
  if grep -q -- "$PLACEHOLDER" "$real"; then
    die "user-data file $real still contains $PLACEHOLDER. Create the NetBird setup key (RUNBOOK step 5) and paste it in place of the placeholder."
  fi
  IFS= read -r first <"$real" || true
  [[ $first == '#cloud-config' ]] || die "user-data file $real does not start with the line #cloud-config, so cloud-init would ignore it. Copy deploy/cloud-init.yaml and edit that."
  USERDATA_PATH=$real
}

validate_pubkey() {
  local f=$1 line
  [[ -f $f && -r $f ]] || die "SSH public key file $f does not exist or is not readable. Generate one with: ssh-keygen -t ed25519"
  [[ $(wc -l <"$f") -le 1 ]] || die "$f has more than one line; pass a single public key file (not authorized_keys)."
  line=$(<"$f")
  [[ $line != *PRIVATE* ]] || die "$f looks like a PRIVATE key. Pass the .pub file."
  [[ $line =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)\ [A-Za-z0-9+/=]+(\ .*)?$ ]] \
    || die "$f is not a single OpenSSH public key line (expected \"ssh-ed25519 AAAA... comment\")."
  PUBKEY_LINE=$line
  PUBKEY_MATERIAL=${line%% *}' '$(printf '%s' "$line" | cut -d' ' -f2)
}

# ---- Preflight (region, plan, NVMe, OS) ----------------------------------
FAILS=0
pf() {
  case $1 in
    ok)   printf '  ok    %s\n' "$2" ;;
    info) printf '  info  %s\n' "$2" ;;
    fail) printf '  FAIL  %s\n' "$2"; FAILS=$((FAILS + 1)) ;;
    *) die "internal error: pf kind $1" ;;
  esac
}

PLAN_PRICE=""
OS_ID=""
preflight() {
  local region plan avail n nvme

  log "Checks for region $REGION:"
  fetch_list "list regions" regions regions list --per-page 500
  region=$(J "$LIST" --arg r "$REGION" '[.[] | select(.id==$r)] | .[0] // empty')
  if [[ -z $region ]]; then
    pf fail "region \"$REGION\" does not exist. Available: $(J "$LIST" '[.[].id] | sort | join(" ")')"
  else
    pf ok "region $REGION exists ($(J "$region" '[.city, .country] | map(select(. != null)) | join(", ")'))"
    nvme=$(J "$region" 'if (.options|type)=="array" then (if any(.options[]; . == $o) then "yes" else "no" end) else "unknown" end' --arg o "$NVME_REGION_OPTION")
    case $nvme in
      yes) pf ok "NVMe Block Storage is offered in $REGION" ;;
      no) pf fail "NVMe Block Storage is not offered in $REGION (region options: $(J "$region" '.options | join(",")')). The encrypted data volume needs it; choose another region." ;;
      *) pf fail "the region list has no options field, so NVMe Block Storage cannot be confirmed for $REGION. Check the region on the Vultr pricing page or console." ;;
    esac
  fi

  fetch_list "list plans" plans plans list --per-page 500
  plan=$(J "$LIST" --arg p "$PLAN_ID" '[.[] | select(.id==$p)] | .[0] // empty')
  if [[ -z $plan ]]; then
    pf fail "plan $PLAN_ID is not in the Vultr plan list. The runbook's plan was renamed or retired; see RUNBOOK section 3."
  else
    PLAN_PRICE=$(J "$plan" '.monthly_cost // "unknown"')
    pf ok "plan $PLAN_ID: $(J "$plan" '"\(.vcpu_count) vCPU, \(.ram) MB RAM, \(.disk) GB disk"'), \$$PLAN_PRICE/month"
  fi

  if [[ -n $region && -n $plan ]]; then
    vcli "list plan availability in $REGION" regions availability "$REGION"
    avail=$(J "$VOUT" '[(.available_plans // .plans // [])[] | if type=="string" then . else .id end] | join(" ")')
    n=$(J "$plan" --arg r "$REGION" '[(.locations // [])[] | select(. == $r)] | length')
    if [[ " $avail " == *" $PLAN_ID "* ]]; then
      pf ok "plan $PLAN_ID is available in $REGION (regional availability list)"
    elif [[ -z $avail && $n -gt 0 ]]; then
      pf ok "plan $PLAN_ID lists $REGION among its locations (the regional availability list was empty)"
    else
      pf fail "plan $PLAN_ID is not available in $REGION right now. Try another region or check again later."
    fi
  fi

  fetch_list "list operating systems" os os list --per-page 500
  n=$(J "$LIST" --arg n "$OS_NAME" '[.[] | select(.name==$n)] | length')
  if [[ $n == 1 ]]; then
    OS_ID=$(J "$LIST" --arg n "$OS_NAME" '[.[] | select(.name==$n)][0].id')
    pf ok "image \"$OS_NAME\" resolves to os id $OS_ID"
  else
    pf fail "$n images are named exactly \"$OS_NAME\". Close matches: $(J "$LIST" '[.[] | select(.name | test("alma"; "i")) | "\(.id)=\(.name)"] | join("; ")')"
  fi
}

# Print existing msj* resources. Sets the globals the apply flow reuses.
report_existing() {
  log "Existing msj resources:"
  fetch_list "list SSH keys" ssh_keys ssh-key list --per-page 500
  J "$LIST" '.[] | select((.name // "") | startswith("msj")) | "  ssh key       \(.id)  \(.name)"'
  fetch_list "list firewall groups" firewall_groups firewall group list --per-page 500
  J "$LIST" '.[] | select((.description // "") | startswith("msj")) | "  firewall grp  \(.id)  \(.description)  rules=\(.rule_count // "?")  instances=\(.instance_count // "?")"'
  fetch_list "list instances" instances instance list --per-page 500
  J "$LIST" '.[] | select((.label // "") | startswith("msj")) | "  instance      \(.id)  \(.label)  \(.region)  \(.plan)  \(.status)  \(.main_ip)"'
  fetch_list "list block storage" blocks block-storage list --per-page 500
  J "$LIST" '.[] | select((.label // "") | startswith("msj")) | "  block storage \(.id)  \(.label)  \(.region)  \(.size_gb) GB  attached_to=\(.attached_to_instance // "none")"'
}

# ---- Resource steps ------------------------------------------------------
KEY_ID=""
ensure_ssh_key() {
  local same by_name
  fetch_list "list SSH keys" ssh_keys ssh-key list --per-page 500
  same=$(J "$LIST" --arg m "$PUBKEY_MATERIAL" '[.[] | select((.ssh_key // "" | split(" ") | .[0:2] | join(" ")) == $m)] | .[0] // empty')
  if [[ -n $same ]]; then
    KEY_ID=$(J "$same" '.id')
    log "SSH key: reusing existing key \"$(J "$same" '.name')\" ($KEY_ID); same key material."
    return
  fi
  by_name=$(J "$LIST" --arg n "$SSH_KEY_NAME" '[.[] | select(.name==$n)] | length')
  [[ $by_name == 0 ]] || die "an SSH key named $SSH_KEY_NAME already exists with DIFFERENT key material than $PUBKEY_FILE. Rename or delete it in the console (Account > SSH Keys), or pass the matching .pub file."
  vcli "create SSH key $SSH_KEY_NAME" ssh-key create --name "$SSH_KEY_NAME" --key "$PUBKEY_LINE"
  KEY_ID=$(J "$VOUT" -e '.ssh_key.id') || die "create SSH key: the response has no .ssh_key.id; check the account's SSH keys in the console before rerunning."
  log "SSH key: created $SSH_KEY_NAME ($KEY_ID)."
}

# rules_match <rules array JSON>: exactly the one expected rule.
rules_match() {
  printf '%s' "$1" | jq -e \
    --arg ipt "$RULE_IP_TYPE" --arg proto "$RULE_PROTOCOL" --arg port "$RULE_PORT" \
    --arg sub "$RULE_SUBNET" --argjson size "$RULE_SIZE" --arg act "$RULE_ACTION" \
    'length == 1 and (.[0] | (.ip_type == $ipt) and ((.protocol | ascii_downcase) == $proto) and ((.port | tostring) == $port) and (.subnet == $sub) and (.subnet_size == $size) and ((.action // $act) == $act))' >/dev/null
}

FW_ID=""
ensure_firewall_group() {
  fetch_list "list firewall groups" firewall_groups firewall group list --per-page 500
  find_one "firewall group" '.description==$v' "$FW_GROUP"
  if [[ -z $FOUND ]]; then
    vcli "create firewall group $FW_GROUP" firewall group create --description "$FW_GROUP"
    FW_ID=$(J "$VOUT" -e '.firewall_group.id') || die "create firewall group: the response has no .firewall_group.id; check Network > Firewall in the console before rerunning."
    log "Firewall group: created $FW_GROUP ($FW_ID)."
  else
    FW_ID=$FOUND
    log "Firewall group: reusing existing $FW_GROUP ($FW_ID)."
  fi
  fetch_list "list rules of firewall group $FW_ID" firewall_rules firewall rule list "$FW_ID" --per-page 500
  if rules_match "$LIST"; then
    log "Firewall group: it has exactly the expected inert rule."
    return
  fi
  [[ $(J "$LIST" 'length') == 0 ]] \
    || die "firewall group $FW_GROUP ($FW_ID) has rules other than the single expected one. This script never edits or deletes rules. Fix it in the console (Network > Firewall) or delete the group, then rerun. Rules found: $(J "$LIST" '[.[] | "\(.protocol)/\(.port) from \(.subnet)/\(.subnet_size)"] | join("; ")')"
  vcli "add the inert rule to firewall group $FW_ID" firewall rule create "$FW_ID" \
    --ip-type "$RULE_IP_TYPE" --protocol "$RULE_PROTOCOL" --port "$RULE_PORT" \
    --subnet "$RULE_SUBNET" --size "$RULE_SIZE" --notes "inert rule: TEST-NET-1 (RFC 5737), turns the default drop on"
  fetch_list "re-list rules of firewall group $FW_ID" firewall_rules firewall rule list "$FW_ID" --per-page 500
  rules_match "$LIST" || die "after adding the rule, firewall group $FW_ID does not show exactly the expected rule (found: $(J "$LIST" '[.[] | "\(.protocol)/\(.port) from \(.subnet)/\(.subnet_size)"] | join("; ")')). Inspect it in the console before using it."
  log "Firewall group: added the inert rule (accept $RULE_PROTOCOL $RULE_PORT from $RULE_SUBNET/$RULE_SIZE)."
}

INSTANCE_ID=""
instance_ready() {
  vcli "poll instance $INSTANCE_ID" instance get "$INSTANCE_ID"
  printf '%s' "$VOUT" | jq -e '.instance | (.status=="active") and (.power_status=="running") and ((.main_ip // "0.0.0.0") != "0.0.0.0")' >/dev/null
}

wait_for() {
  local what=$1 timeout=$2 waited=0
  shift 2
  until "$@"; do
    (( waited < timeout )) || die "timed out after ${timeout}s waiting for $what. The resource may still become ready: check it in the console or with '$0 inventory', then rerun apply (with --allow-existing-instance if the instance exists)."
    sleep "$POLL_S"
    waited=$((waited + POLL_S))
  done
}

ensure_instance() {
  fetch_list "list instances" instances instance list --per-page 500
  find_one "instance" '.label==$v' "$HOST_LABEL"
  if [[ -n $FOUND ]]; then
    (( ALLOW_EXISTING )) || die "an instance labelled $HOST_LABEL already exists ($FOUND). Creating another would double the bill and split the NetBird peer name. To continue the provisioning of THAT instance (volume, verification), rerun with --allow-existing-instance; to start over, delete it yourself first (this script never deletes)."
    INSTANCE_ID=$FOUND
    log "Instance: adopting existing $HOST_LABEL ($INSTANCE_ID); not creating one."
    wait_for "instance $INSTANCE_ID to be active" "$WAIT_INSTANCE_S" instance_ready
    return
  fi
  confirm "Create instance $HOST_LABEL: $PLAN_ID in $REGION, $OS_NAME, \$$PLAN_PRICE/month (billed until the instance is destroyed, even when stopped)?"
  local userdata
  userdata=$(<"$USERDATA_PATH")
  assert test -n "$userdata"
  vcli "create instance $HOST_LABEL" instance create \
    --region "$REGION" --plan "$PLAN_ID" --os "$OS_ID" \
    --host "$HOST_LABEL" --label "$HOST_LABEL" \
    --auto-backup=false --ipv6=false --vpc-enable=false --ddos=false \
    --ssh-keys "$KEY_ID" --firewall-group "$FW_ID" \
    --userdata "$userdata"
  userdata=""
  # The create response carries the generated root password; only the id is read.
  INSTANCE_ID=$(J "$VOUT" -e '.instance.id') || die "create instance: the response has no .instance.id. The instance may exist; run '$0 inventory' and delete a stray one before retrying."
  VOUT=""
  log "Instance: created $HOST_LABEL ($INSTANCE_ID); waiting for it to run (up to ${WAIT_INSTANCE_S}s)."
  wait_for "instance $INSTANCE_ID to be active" "$WAIT_INSTANCE_S" instance_ready
}

VOLUME_ID=""
volume_active() {
  vcli "poll volume $VOLUME_ID" block-storage get "$VOLUME_ID"
  printf '%s' "$VOUT" | jq -e '.block.status=="active"' >/dev/null
}
volume_attached() {
  vcli "poll volume $VOLUME_ID" block-storage get "$VOLUME_ID"
  printf '%s' "$VOUT" | jq -e --arg i "$INSTANCE_ID" '.block.attached_to_instance==$i' >/dev/null
}

ensure_volume() {
  local vol_region vol_size vol_attached
  assert test -n "$INSTANCE_ID"
  fetch_list "list block storage" blocks block-storage list --per-page 500
  find_one "block storage volume" '.label==$v' "$VOL_LABEL"
  if [[ -z $FOUND ]]; then
    confirm "Create NVMe block storage $VOL_LABEL: $VOL_GB GB in $REGION (about \$2/month at \$0.10/GB; billed until deleted, and it survives instance deletion)?"
    vcli "create block storage $VOL_LABEL" block-storage create \
      --region "$REGION" --size "$VOL_GB" --label "$VOL_LABEL" --block-type "$VOL_BLOCK_TYPE"
    VOLUME_ID=$(J "$VOUT" -e '.block.id') || die "create block storage: the response has no .block.id. The volume may exist; run '$0 inventory' and check before retrying."
    log "Volume: created $VOL_LABEL ($VOLUME_ID)."
  else
    VOLUME_ID=$FOUND
    vcli "get volume $VOLUME_ID" block-storage get "$VOLUME_ID"
    vol_region=$(J "$VOUT" '.block.region')
    vol_size=$(J "$VOUT" '.block.size_gb')
    vol_attached=$(J "$VOUT" '.block.attached_to_instance // ""')
    [[ $vol_region == "$REGION" ]] || die "volume $VOL_LABEL ($VOLUME_ID) is in region $vol_region, not $REGION; a volume attaches only within its region. Delete or choose the matching region."
    [[ -z $vol_attached || $vol_attached == "$INSTANCE_ID" ]] || die "volume $VOL_LABEL ($VOLUME_ID) is attached to a different instance ($vol_attached); detach it in the console first."
    (( vol_size == VOL_GB )) || warn "volume $VOL_LABEL is $vol_size GB, not the runbook's $VOL_GB GB."
    log "Volume: reusing existing $VOL_LABEL ($VOLUME_ID)."
  fi
  wait_for "volume $VOLUME_ID to be active" "$WAIT_VOLUME_S" volume_active
  vcli "get volume $VOLUME_ID" block-storage get "$VOLUME_ID"
  if [[ $(J "$VOUT" '.block.attached_to_instance // ""') == "$INSTANCE_ID" ]]; then
    log "Volume: already attached to $HOST_LABEL."
    return
  fi
  vcli "attach volume $VOLUME_ID live to instance $INSTANCE_ID" block-storage attach "$VOLUME_ID" --instance "$INSTANCE_ID" --live
  wait_for "volume $VOLUME_ID to show as attached" "$WAIT_VOLUME_S" volume_attached
  log "Volume: attached live to $HOST_LABEL."
}

# ---- verify --------------------------------------------------------------
VFAILS=0
vk() {
  case $1 in
    ok)   printf '  ok    %s\n' "$2" ;;
    info) printf '  info  %s\n' "$2" ;;
    fail) printf '  FAIL  %s\n' "$2"; VFAILS=$((VFAILS + 1)) ;;
    *) die "internal error: vk kind $1" ;;
  esac
}

verify_state() {
  local inst vol fw_id region ip b64 first got want
  VFAILS=0
  log "Verifying the deployed state:"

  fetch_list "list firewall groups" firewall_groups firewall group list --per-page 500
  find_one "firewall group" '.description==$v' "$FW_GROUP"
  fw_id=$FOUND
  if [[ -z $fw_id ]]; then
    vk fail "no firewall group named $FW_GROUP. Run apply."
  else
    fetch_list "list rules of firewall group $fw_id" firewall_rules firewall rule list "$fw_id" --per-page 500
    if rules_match "$LIST"; then
      vk ok "firewall group $FW_GROUP has exactly one rule: accept $RULE_PROTOCOL $RULE_PORT from $RULE_SUBNET/$RULE_SIZE"
    else
      vk fail "firewall group $FW_GROUP does not have exactly the one inert rule (found: $(J "$LIST" '[.[] | "\(.protocol)/\(.port) from \(.subnet)/\(.subnet_size)"] | join("; ")')). An empty group filters nothing and extra rules may open ports; fix it in the console."
    fi
  fi

  fetch_list "list instances" instances instance list --per-page 500
  find_one "instance" '.label==$v' "$HOST_LABEL"
  if [[ -z $FOUND ]]; then
    vk fail "no instance labelled $HOST_LABEL. Run apply."
    return
  fi
  INSTANCE_ID=$FOUND
  vcli "get instance $INSTANCE_ID" instance get "$INSTANCE_ID"
  inst=$(J "$VOUT" -c '.instance')
  VOUT=""
  vk info "instance $HOST_LABEL id $INSTANCE_ID, status $(J "$inst" '"\(.status)/\(.power_status)"')"

  region=$(J "$inst" '.region')
  if [[ -n $REGION && $region != "$REGION" ]]; then vk fail "instance is in region $region, not $REGION"; else vk ok "region $region"; fi
  if [[ $(J "$inst" '.plan') == "$PLAN_ID" ]]; then vk ok "plan $PLAN_ID"; else vk fail "plan is $(J "$inst" '.plan'), expected $PLAN_ID"; fi
  if [[ $(J "$inst" '(.os // "") | test("AlmaLinux 10"; "i")') == true ]]; then vk ok "image $(J "$inst" '.os')"; else vk fail "image is \"$(J "$inst" '.os // "unknown"')\", expected $OS_NAME"; fi

  if [[ -n $fw_id && $(J "$inst" '.firewall_group_id // ""') == "$fw_id" ]]; then
    vk ok "instance is attached to firewall group $FW_GROUP ($fw_id)"
  else
    vk fail "instance is not attached to firewall group $FW_GROUP (attached to: \"$(J "$inst" '.firewall_group_id // ""')\"). It is exposed to the default Vultr network policy; fix with: vultr-cli instance update-firewall-group $INSTANCE_ID --firewall-group-id <group id>"
  fi

  if [[ $(J "$inst" '(.features | type)') != array ]]; then
    vk fail "the instance record has no features list, so auto backups cannot be confirmed off. Check the instance's Backups tab in the console."
  elif [[ $(J "$inst" 'if any(.features[]; . == "auto_backups") then "on" else "off" end') == off ]]; then
    vk ok "auto backups are off"
  else
    vk fail "auto backups are ON. Disable them in the console (instance > Backups); they cost 20% of the plan and image only the boot disk."
  fi

  ip=$(J "$inst" '.v6_main_ip // ""')
  if [[ -z $ip ]]; then vk ok "no IPv6 address"; else vk fail "the instance has IPv6 address $ip; the runbook has IPv6 off (instance > Settings > IPv6)."; fi
  vk info "VPC attachment is not readable through vultr-cli; confirm in the console that the instance's VPC list is empty."

  fetch_list "list block storage" blocks block-storage list --per-page 500
  find_one "block storage volume" '.label==$v' "$VOL_LABEL"
  if [[ -z $FOUND ]]; then
    vk fail "no block storage volume labelled $VOL_LABEL."
  else
    vol=$(J "$LIST" --arg v "$FOUND" -c '[.[] | select(.id==$v)][0]')
    if [[ $(J "$vol" '.attached_to_instance // ""') == "$INSTANCE_ID" ]]; then
      vk ok "volume $VOL_LABEL is attached to $HOST_LABEL"
    else
      vk fail "volume $VOL_LABEL is attached to \"$(J "$vol" '.attached_to_instance // ""')\", not to $INSTANCE_ID. Attach it: vultr-cli block-storage attach $FOUND --instance $INSTANCE_ID --live"
    fi
    if [[ $(J "$vol" '.region') != "$region" ]]; then vk fail "volume is in region $(J "$vol" '.region'), the instance in $region"; fi
    vk info "volume $(J "$vol" '"\(.size_gb) GB, type \(.block_type // "unknown")"')"
  fi

  # User-data: only the first line and a digest are examined; the content
  # (it holds the setup key) is never printed.
  if vcli_try "read user-data of instance $INSTANCE_ID" instance user-data get "$INSTANCE_ID"; then
    got=$(J "$VOUT" '[.. | strings] | max_by(length) // ""')
    VOUT=""
    first=${got%%$'\n'*}
    if [[ $first != '#cloud-config' ]]; then
      b64=$(printf '%s' "$got" | base64 -d 2>/dev/null || true)
      if [[ ${b64%%$'\n'*} == '#cloud-config' ]]; then got=$b64; first='#cloud-config'; fi
    fi
    if [[ $first != '#cloud-config' ]]; then
      vk fail "the instance's user-data does not start with #cloud-config, so cloud-init did not or will not run it. Check with: vultr-cli instance user-data get $INSTANCE_ID (it prints the setup key; do not share the output)."
    else
      vk ok "user-data starts with #cloud-config"
      if [[ -n ${USERDATA_PATH:-} ]]; then
        want=$(sha256sum <"$USERDATA_PATH")
        got=$(printf '%s' "$got" | sha256sum)
        if [[ ${want%% *} == "${got%% *}" ]]; then
          vk ok "user-data matches $USERDATA_PATH"
        else
          # The file is sent without its trailing newlines; compare likewise.
          want=$(printf '%s' "$(<"$USERDATA_PATH")" | sha256sum)
          if [[ ${want%% *} == "${got%% *}" ]]; then
            vk ok "user-data matches $USERDATA_PATH (ignoring trailing newlines)"
          else
            vk fail "the instance's user-data differs from $USERDATA_PATH."
          fi
        fi
      fi
    fi
  else
    vk fail "$VERR"
  fi

  ip=$(J "$inst" '.main_ip // ""')
  if [[ -n $ip && $ip != 0.0.0.0 ]]; then
    vk info "public IPv4: $ip   (use it only for the closed-port probes in RUNBOOK step 7)"
  else
    vk fail "the instance has no public IPv4 yet."
  fi

  if (( VFAILS > 0 )); then
    die "$VFAILS verification check(s) failed (see FAIL lines above). Fix each, then rerun: $0 verify"
  fi
  log "All verification checks passed."
}

# ---- inventory -----------------------------------------------------------
INV_FAILS=0
inv_section() { # inv_section <title> <key> <jq row filter> <vultr-cli args...>
  local title=$1 key=$2 row=$3 count
  shift 3
  printf '\n%s\n' "$title"
  if ! vcli_try "list $title" "$@"; then
    printf '  FAILED: %s\n' "$VERR"
    INV_FAILS=$((INV_FAILS + 1))
    return
  fi
  count=$(J "$VOUT" --arg k "$key" '(.[$k] // []) | length')
  printf '  %s found\n' "$count"
  J "$VOUT" --arg k "$key" "(.[\$k] // [])[] | $row" | sed 's/^/  /'
  [[ -z $(J "$VOUT" '.meta.links.next // ""') ]] || { printf '  FAILED: more than one page; open the console to see the rest\n'; INV_FAILS=$((INV_FAILS + 1)); }
}

do_inventory() {
  log "Everything below is on the account, whether or not this script made it."
  log "BILLED until destroyed: instances (even stopped), block storage, snapshots, backups, reserved IPs."
  inv_section "Instances" instances '"\(.id)  \(.label // "-")  \(.region)  \(.plan)  \(.status)/\(.power_status)  \(.main_ip)  created \(.date_created // "?")"' instance list --per-page 500
  inv_section "Block storage" blocks '"\(.id)  \(.label // "-")  \(.region)  \(.size_gb) GB  \(.block_type // "?")  attached_to=\(.attached_to_instance // "none")  \(.status)"' block-storage list --per-page 500
  inv_section "Snapshots" snapshots '"\(.id)  \(.description // "-")  \(.size // "?") bytes  \(.status)  \(.date_created // "?")"' snapshot list
  inv_section "Backups" backups '"\(.id)  \(.description // "-")  \(.size // "?") bytes  \(.status)  \(.date_created // "?")"' backups list --per-page 500
  inv_section "Reserved IPs" reserved_ips '"\(.id)  \(.label // "-")  \(.region)  \(.subnet // "?")  instance=\(.instance_id // "none")"' reserved-ip list --per-page 500
  printf '\nNot billed:\n'
  inv_section "Firewall groups" firewall_groups '"\(.id)  \(.description // "-")  rules=\(.rule_count // "?")  instances=\(.instance_count // "?")"' firewall group list --per-page 500
  inv_section "SSH keys" ssh_keys '"\(.id)  \(.name)"' ssh-key list --per-page 500
  if (( INV_FAILS > 0 )); then
    die "$INV_FAILS inventory section(s) failed (see FAILED lines above), so the audit is incomplete. Resolve the cause shown, then rerun: $0 inventory"
  fi
  printf '\nTo remove an orphan: vultr-cli instance delete <id>, vultr-cli block-storage delete <id> (run by you, deliberately).\n'
}

# ---- Argument parsing ----------------------------------------------------
CMD=${1:-}
case $CMD in
  -h|--help|help) usage; exit 0 ;;
  plan|apply|verify|inventory) shift ;;
  '') usage_die "a subcommand is required: plan, apply, verify or inventory" ;;
  *) usage_die "unknown subcommand \"$CMD\"" ;;
esac

REGION=""
USERDATA_FILE=""
PUBKEY_FILE=""
ASSUME_YES=0
ALLOW_EXISTING=0
USERDATA_PATH=""
PUBKEY_LINE=""
PUBKEY_MATERIAL=""
while (( $# > 0 )); do
  case $1 in
    --region) (( $# >= 2 )) || usage_die "--region needs a value"; REGION=$2; shift 2 ;;
    --user-data) (( $# >= 2 )) || usage_die "--user-data needs a file path"; USERDATA_FILE=$2; shift 2 ;;
    --ssh-pubkey) (( $# >= 2 )) || usage_die "--ssh-pubkey needs a file path"; PUBKEY_FILE=$2; shift 2 ;;
    --yes) ASSUME_YES=1; shift ;;
    --allow-existing-instance) ALLOW_EXISTING=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage_die "unknown option \"$1\"" ;;
  esac
done

[[ -z $REGION || $REGION =~ ^[a-z]{3}$ ]] || usage_die "--region must be a Vultr region id such as ewr or lax (see: vultr-cli regions list), not \"$REGION\""
case $CMD in
  plan|apply) [[ -n $REGION ]] || usage_die "$CMD needs --region" ;;
esac
if [[ $CMD == apply ]]; then
  [[ -n $USERDATA_FILE ]] || usage_die "apply needs --user-data FILE (RUNBOOK step 5)"
  [[ -n $PUBKEY_FILE ]] || usage_die "apply needs --ssh-pubkey FILE, e.g. ~/.ssh/id_ed25519.pub"
fi
if [[ $CMD != apply ]] && (( ASSUME_YES || ALLOW_EXISTING )); then
  usage_die "--yes and --allow-existing-instance apply only to the apply subcommand"
fi

check_tools
[[ -z $USERDATA_FILE ]] || validate_userdata "$USERDATA_FILE"
[[ -z $PUBKEY_FILE ]] || validate_pubkey "$PUBKEY_FILE"

case $CMD in
  plan)
    preflight
    echo
    report_existing
    echo
    if (( FAILS > 0 )); then die "$FAILS pre-check(s) failed (see FAIL lines above); apply would refuse to run. Choose a different --region or see RUNBOOK section 3."; fi
    log "All pre-checks passed. Nothing was created. Next: $0 apply --region $REGION --user-data FILE --ssh-pubkey FILE"
    ;;
  apply)
    preflight
    echo
    if (( FAILS > 0 )); then die "$FAILS pre-check(s) failed (see FAIL lines above); nothing was created. Choose a different --region or see RUNBOOK section 3."; fi
    assert test -n "$OS_ID"
    report_existing
    echo
    ensure_ssh_key
    ensure_firewall_group
    ensure_instance
    ensure_volume
    echo
    verify_state
    log
    log "Next (RUNBOOK step 6 onward): the root password is not printed here; read it on the instance's Overview page in the console if you need the web console. Watch the NetBird Peers page for msj-host, then step 7."
    ;;
  verify)
    verify_state
    ;;
  inventory)
    do_inventory
    ;;
  *) die "internal error: unhandled subcommand $CMD" ;;
esac
