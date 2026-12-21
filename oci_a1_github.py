"""
Oracle Cloud Always Free A1.Flex auto-creator for GitHub Actions.
- Reads credentials from GitHub Secrets (environment variables).
- Creates a free VCN + public subnet if you don't have one.
- Retries launching VM.Standard.A1.Flex until Oracle has capacity.
- Never creates a second instance; never goes above Always Free limits.
"""
import os
import sys
import time
from datetime import datetime

import oci

# ===================== SETTINGS =====================
OCPUS = 2                  # Always Free total max = 4
MEMORY_GB = 12             # Always Free total max = 24
DISPLAY_NAME = "my-free-a1"
RETRY_SECONDS = 60
RUN_MINUTES = int(os.environ.get("RUN_MINUTES", "28"))  # per GitHub run
# ====================================================

SHAPE = "VM.Standard.A1.Flex"
if OCPUS > 4 or MEMORY_GB > 24:
    sys.exit("STOP: stay inside Always Free (max 4 OCPU / 24 GB).")


def log(msg):
    print(f"[{datetime.utcnow():%Y-%m-%d %H:%M:%S} UTC] {msg}", flush=True)


def summary(msg):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(msg + "\n")


def set_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


# ---------- credentials from GitHub Secrets ----------
need = ["OCI_USER_OCID", "OCI_TENANCY_OCID", "OCI_FINGERPRINT",
        "OCI_REGION", "OCI_PRIVATE_KEY", "SSH_PUBLIC_KEY"]
missing = [n for n in need if not os.environ.get(n)]
if missing:
    sys.exit(f"Missing GitHub Secrets: {', '.join(missing)}")

config = {
    "user": os.environ["OCI_USER_OCID"].strip(),
    "tenancy": os.environ["OCI_TENANCY_OCID"].strip(),
    "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
    "region": os.environ["OCI_REGION"].strip(),
    "key_content": os.environ["OCI_PRIVATE_KEY"].strip() + "\n",
}
oci.config.validate_config(config)
ssh_public_key = os.environ["SSH_PUBLIC_KEY"].strip()
compartment_id = config["tenancy"]

identity = oci.identity.IdentityClient(config)
compute = oci.core.ComputeClient(config)
network = oci.core.VirtualNetworkClient(config)


# ---------- 1. Already done? ----------
def live_instances():
    return [i for i in compute.list_instances(compartment_id, display_name=DISPLAY_NAME).data
            if i.lifecycle_state in ("PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED")]


if live_instances():
    log(f"'{DISPLAY_NAME}' already exists. Nothing to do. You can disable this workflow.")
    summary(f"✅ `{DISPLAY_NAME}` already exists - nothing to do.")
    set_output("stop", "true")
    sys.exit(0)


# ---------- 2. Public subnet (create a free one if missing) ----------
def get_public_subnet():
    for s in network.list_subnets(compartment_id).data:
        if s.lifecycle_state == "AVAILABLE" and not s.prohibit_public_ip_on_vnic:
            return s
    return None


subnet = get_public_subnet()
if subnet is None:
    log("No public subnet found -> creating a free VCN + internet gateway + public subnet")
    M = oci.core.models
    vcn = network.create_vcn(M.CreateVcnDetails(
        compartment_id=compartment_id, cidr_blocks=["10.0.0.0/16"],
        display_name="free-vcn", dns_label="freevcn")).data
    oci.wait_until(network, network.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")

    igw = network.create_internet_gateway(M.CreateInternetGatewayDetails(
        compartment_id=compartment_id, vcn_id=vcn.id,
        is_enabled=True, display_name="free-igw")).data
    oci.wait_until(network, network.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE")

    network.update_route_table(vcn.default_route_table_id, M.UpdateRouteTableDetails(
        route_rules=[M.RouteRule(network_entity_id=igw.id, destination="0.0.0.0/0",
                                 destination_type="CIDR_BLOCK")]))

    sn = network.create_subnet(M.CreateSubnetDetails(
        compartment_id=compartment_id, vcn_id=vcn.id, cidr_block="10.0.0.0/24",
        display_name="free-public-subnet", dns_label="public",
        prohibit_public_ip_on_vnic=False)).data
    oci.wait_until(network, network.get_subnet(sn.id), "lifecycle_state", "AVAILABLE")
    subnet = network.get_subnet(sn.id).data
log(f"Subnet: {subnet.display_name}")

# ---------- 3. AD + Ubuntu 24.04 ARM image ----------
ads = [a.name for a in identity.list_availability_domains(compartment_id).data]
images = [i for i in compute.list_images(
    compartment_id, operating_system="Canonical Ubuntu", operating_system_version="24.04",
    shape=SHAPE, sort_by="TIMECREATED", sort_order="DESC").data
    if "Minimal" not in i.display_name]
if not images:
    sys.exit("No Ubuntu 24.04 image for A1.Flex found.")
log(f"ADs: {ads} | Image: {images[0].display_name}")


def make_details(ad):
    return oci.core.models.LaunchInstanceDetails(
        availability_domain=ad, compartment_id=compartment_id,
        display_name=DISPLAY_NAME, shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=float(OCPUS), memory_in_gbs=float(MEMORY_GB)),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=images[0].id),      # default ~47 GB boot volume (free up to 200 GB)
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet.id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": ssh_public_key},
    )

# ---------- 4. Retry loop (until RUN_MINUTES is used up) ----------
deadline = time.time() + RUN_MINUTES * 60
attempt = 0
while time.time() < deadline:
    attempt += 1
    try:
        if live_instances():
            log("Instance appeared. Done.")
            break
        for ad in ads:               # try every Availability Domain each round
            try:
                r = compute.launch_instance(make_details(ad)).data
                log(f"🎉 SUCCESS on attempt {attempt} in {ad}! OCID: {r.id}")
                ip = "check Oracle Console"
                try:
                    oci.wait_until(compute, compute.get_instance(r.id), "lifecycle_state",
                                   "RUNNING", max_wait_seconds=300)
                    att = compute.list_vnic_attachments(compartment_id, instance_id=r.id).data[0]
                    ip = network.get_vnic(att.vnic_id).data.public_ip or ip
                except Exception as e:      # the VM exists; never fail because of this
                    log(f"Could not read the public IP yet: {e}")
                log(f"Public IP: {ip}")
                summary(f"🎉 **SUCCESS** - `{DISPLAY_NAME}` created in {ad} "
                        f"({OCPUS} OCPU / {MEMORY_GB} GB). Public IP: `{ip}`")
                set_output("created", "true")
                set_output("stop", "true")
                set_output("ip", ip)
                sys.exit(0)
            except oci.exceptions.ServiceError as e:
                text = (e.message or "").lower()
                if "capacity" in text or e.status in (429, 500, 502, 503):
                    log(f"Attempt {attempt} [{ad}]: no capacity yet ({e.status}).")
                else:
                    raise
    except oci.exceptions.ServiceError as e:
        log(f"STOPPED - error {e.status} {e.code}: {e.message}")
        summary(f"❌ Error {e.status} {e.code}: {e.message}")
        sys.exit(1)
    except Exception as e:
        log(f"Attempt {attempt}: connection problem: {e}")
    time.sleep(RETRY_SECONDS)

log(f"No capacity in this run ({attempt} attempts). Next scheduled run will continue.")
summary(f"⏳ No capacity yet ({attempt} attempts). Will retry on next run.")
