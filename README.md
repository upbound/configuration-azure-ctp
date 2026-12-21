# configuration-azure-ctp

Azure analog of `configuration-aws-ctp`. Provisions an Azure AKS cluster
configured as an Upbound control plane, installs UXP, and optionally wires
backup (Azure Blob), enterprise license, provider VPA, and Knative.

Translation of AWS → Azure concepts:

| AWS                                    | Azure                                                       |
| -------------------------------------- | ----------------------------------------------------------- |
| EKS cluster + NodeGroup                | AKS KubernetesCluster + KubernetesClusterNodePool           |
| VPC + Subnets                          | ResourceGroup + VirtualNetwork + Subnet                     |
| `region`                               | `location`                                                  |
| `instanceType` (t3.medium)             | `vmSize` (Standard_D2s_v3)                                  |
| IRSA (OIDC + IAM Role + Policy + SA)   | Workload Identity (UserAssignedIdentity + FederatedIdentityCredential + RoleAssignment) |
| S3 Bucket                              | StorageAccount + Container (Blob)                           |
| `eks.amazonaws.com/role-arn` SA anno   | `azure.workload.identity/client-id` SA annotation           |
| `arn:aws:s3:::name`                    | Storage account resource ID + container name                |

## Installation

```bash
# Build the package
up project build

# Install onto an existing UXP control plane via the produced .uppkg
up xpkg push <your-org>/configuration-azure-ctp:<version> -f _output/configuration-azure-ctp.uppkg
# then on the target control plane:
# kubectl apply -f - <<EOF
# apiVersion: pkg.crossplane.io/v1
# kind: Configuration
# metadata:
#   name: configuration-azure-ctp
# spec:
#   package: xpkg.upbound.io/<your-org>/configuration-azure-ctp:<version>
# EOF
```

For local development against a KIND-based dev control plane:

```bash
up project run --local        # spins up a KIND cluster and installs the package
```

### The ControlPlane is namespaced

The `ControlPlane` XR is namespaced (`apis/ctp/definition.yaml` `scope:
Namespaced`), and everything it touches co-locates in that same namespace:
the credentials Secret, the Azure `ProviderConfig`, all composed managed
resources, and the AKS kubeconfig connection secret (written by the AKS
sub-XR into the XR's namespace).

Choose an RBAC-restricted namespace to keep cluster-admin kubeconfigs and
cloud credentials out of `default`. This repo's examples use `platform` -
create it first:

```bash
kubectl apply -f examples/install/namespace.yaml
```

A `ControlPlane` applied with no `metadata.namespace` falls back to
`default`.

In-cluster add-on namespaces (`crossplane-system`, `cert-manager`, `k8gb`,
`argocd`, etc.) are unaffected - those are fixed namespaces inside the
downstream AKS cluster, not the XR's namespace on the management cluster.

**Breaking change:** `scope` is an immutable XRD field. Any already-deployed
cluster-scoped `ControlPlane` (from before this change) cannot be migrated
in place - delete and recreate it in the chosen namespace.

### Upper (management) cluster: configure the Azure provider

The management cluster running this package needs an Azure `ProviderConfig`
(namespaced) so the providers can authenticate. It must live in the **same
namespace as the `ControlPlane` XR** (`platform` in this repo's examples) -
a namespaced `ProviderConfig` only resolves resources from its own
namespace. See `examples/install/` for three flavors:

* `azure-providerconfig-secret.yaml` — service principal in a Secret (use this on
  local KIND / any cluster without a trusted OIDC issuer).
* `azure-providerconfig-upbound.yaml` — Upbound's federated OIDC broker
  (use this when the management plane runs on Upbound Cloud Spaces).
* `azure-providerconfig-oidc.yaml` — generic `OIDCTokenFile` (use this when the
  management plane is self-hosted UXP on AKS/EKS/GKE with Workload Identity
  already wired).

Gather the values you'll need for any of the three:

```bash
# Subscription + tenant — needed by every flavor
az account show --query '{subscriptionId:id, tenantId:tenantId, name:name}' -o table

# Service principal for the Secret flavor (long-lived credentials, dev-only)
SUB_ID=$(az account show --query id -o tsv)
az ad sp create-for-rbac --sdk-auth \
  --name upbound-azure-ctp-dev \
  --role Contributor \
  --scopes /subscriptions/$SUB_ID > sp.json
# Paste sp.json into examples/install/azure-credentials.yaml (under stringData.credentials).
# NOTE: Contributor alone is NOT sufficient when backup is enabled — see
# "Required Azure permissions" below.

# UserAssignedIdentity clientID for the Upbound / OIDCTokenFile flavors
az identity create \
  --name upbound-crossplane \
  --resource-group <rg> \
  --location <loc>
az identity show \
  --name upbound-crossplane \
  --resource-group <rg> \
  --query '{clientId:clientId, principalId:principalId}' -o table
```

Apply the chosen ProviderConfig (and the credentials secret if you used the
Secret flavor) once, then proceed to applying `ControlPlane` XRs.

### Required Azure permissions

This package creates resources that span multiple Azure RBAC boundaries.
The principal that authenticates the providers (service principal in the
Secret flavor, UserAssignedIdentity in the OIDC flavors) needs more than
the default `Contributor` role:

| Operation | Resource | Role required |
| --- | --- | --- |
| Create ResourceGroup, VNet, Subnet, AKS, StorageAccount, Container, UserAssignedIdentity, FederatedIdentityCredential | most things | `Contributor` |
| Create **RoleAssignment** (needed by `backup.enabled: yes` to grant the backup identity blob-data access) | `Microsoft.Authorization/roleAssignments` | `Contributor` does **NOT** include this. Need `User Access Administrator` or `Owner`. |
| Register Azure AD applications, if you also create the federated app yourself | Azure AD | Microsoft Graph permissions (separate from subscription RBAC) |

**Symptom if RBAC is insufficient:** the `RoleAssignment` MR sits at
`Synced=False` with a Kubernetes Warning event like:

```text
async create failed: ... 403 Forbidden ... AuthorizationFailed:
The client '<sp-client-id>' does not have authorization to perform
action 'Microsoft.Authorization/roleAssignments/write' over scope ...
```

**Two fixes**, pick whichever fits your security posture:

```bash
# Look up the SP's client ID (same value as appId / clientId from sp.json)
SP_CLIENT_ID=<your-sp-client-id>
SUB_ID=$(az account show --query id -o tsv)

# Option A — least-privilege: grant User Access Administrator on just the
# resource group the ControlPlane XR creates. The RG name equals the XR's
# spec.parameters.id (e.g. "prod-control-plane"), so you may want to grant
# this at the subscription level if you provision multiple control planes.
az role assignment create \
  --assignee $SP_CLIENT_ID \
  --role "User Access Administrator" \
  --scope /subscriptions/$SUB_ID/resourceGroups/<ctp-id>

# Option B — broader, simpler: grant Owner on the whole subscription.
# Owner = Contributor + role-assignment authority.
az role assignment create \
  --assignee $SP_CLIENT_ID \
  --role Owner \
  --scope /subscriptions/$SUB_ID
```

Azure RBAC propagation takes 10–30 seconds. After it lands, Crossplane's
next reconcile of the `RoleAssignment` MR will succeed — no manual XR
action required.

**You can skip this entirely** if `spec.parameters.backup.enabled` is left
at the default `"no"`: the RoleAssignment is gated on backup being on, so
`Contributor` alone is sufficient for the rest of the composition (network,
AKS, UXP, license, VPA, Knative).

### UXP enterprise license: apply ONLY as a Secret on the management cluster

When `spec.parameters.license.secretRef` is set on a `ControlPlane` XR, the
composition copies the license payload from a Secret on the management
(upper) cluster into a Secret on the newly-created downstream (inner) AKS
cluster, then creates a `License` CR there. The downstream cluster's UXP
license-controller validates the signature against the downstream cluster's
node count / cluster type.

**Apply the license JSON ONLY as a Kubernetes Secret on the management
cluster.**

**Use a separate license key for every downstream control plane.** The
[UXP license management docs](https://docs.upbound.io/manuals/uxp/howtos/license-management/#add-a-license)
state: "You may not re-use licenses across multiple Upbound Crossplane
clusters." Each `ControlPlane` XR creates its own downstream UXP cluster, so
do not point two `ControlPlane` XRs at the same license Secret, and do not
re-use the management cluster's own license. Store one Secret per downstream
control plane on the management cluster, each holding a distinct license:

```bash
kubectl create secret generic uxp-license-<controlplane-name> \
  --from-file=license.json=./license-<controlplane-name>.json \
  -n crossplane-system \
  --dry-run=client -o yaml | kubectl apply -f -
```

Then each `ControlPlane` XR references its own Secret:

```yaml
spec:
  parameters:
    license:
      secretRef:
        name: uxp-license-<controlplane-name>
        namespace: crossplane-system
```

A `ControlPlane` whose license Secret another `ControlPlane` owns reports a
`LicenseConflict` condition and gets no license. A license it already has installed is kept,
from the Secret it was installed from, until the conflict is resolved.

- The condition is in `status.controlplane.conditions`, not `status.conditions`. Its
  message names the owner as `namespace/name`.
- The owner is the `ControlPlane` holding the license, recorded in
  `status.controlplane.license`. Among several holders, or with none, the oldest by
  `metadata.creationTimestamp` owns it, with `namespace/name` breaking ties. A `ControlPlane`
  being deleted holds no claim.
- Two `ControlPlane`s reconciled at the same moment can both install the license before
  either records its claim. The one that does not own the Secret then reports
  `LicenseConflict` and keeps its license.
- To resolve it, point the `ControlPlane` reporting the conflict at its own Secret.
- Only references to the same Secret are detected: two Secrets holding the same license
  JSON are not, and neither are AWS or GCP `ControlPlane`s on the same management
  cluster, since only `azure.platform.upbound.io` `ControlPlane`s are compared.
- `ControlPlane`s are compared across all namespaces, so the message can name one in
  another namespace, and k8gb peers on the same `dnsZone` get each other's geo tags
  across namespaces. This assumes a single-tenant management cluster.

**Upgrading with `ControlPlane`s that share a Secret:** earlier releases never ran this
check. After the upgrade every sharer but the oldest reports `LicenseConflict` and keeps
its installed license; give each its own Secret and license to clear it.

**Do NOT run `up uxp license apply <license.json>` on the management cluster**
when the license is intended for a downstream control plane. That command
creates **both** a Secret (which is what we need) AND a `License` CR on the
management cluster itself. The License CR on the management cluster is
useless to the composition — the composition only reads the Secret — but
the management cluster's UXP license-controller will still validate the CR
against its own node count / cluster type, and you'll see a (cosmetic)
`LicenseInvalid` status on the management cluster that doesn't reflect what
will happen on the downstream cluster.

If you've already run `up uxp license apply` on the management cluster, you
can safely delete the management-side License CR without breaking anything:

```bash
kubectl delete license.licensing.upbound.io/uxp
```

The composition continues to read the Secret as the source of truth.

#### License-validity gating

The license's embedded `restrictions.clusterType` (e.g. `SingleNodeKind` for
dev licenses) is checked on the **downstream cluster** during validation. A
dev license restricted to single-node Kind clusters will fail validation on
a multi-node AKS regardless of `nodes.count`, because the cluster-type check
is "is this a Kind cluster" — not just "is it single-node". To run the full
backup / VPA / Knative enterprise features on an AKS-backed `ControlPlane`,
you need a license whose embedded claims do not include a Kind-only
restriction. Inspect the embedded claims with:

```bash
kubectl get secret -n crossplane-system uxp-license-<controlplane-name> \
  -o jsonpath='{.data.license\.json}' | base64 -d | python3 -m json.tool
```

Look for `restrictions.clusterType` in the output.

## Inner (AKS) cluster: what you get out of the box

When this composition provisions an AKS cluster, the cluster is configured with:

* `oidcIssuerEnabled: true` — AKS publishes an OIDC issuer URL at
  `status.atProvider.oidcIssuerUrl` that Azure AD trusts natively. Use it
  as the `Issuer` field on any Federated Credential you create on a
  UserAssignedIdentity.
* `workloadIdentityEnabled: true` — the Workload Identity mutating webhook
  is installed, so any pod labelled `azure.workload.identity/use: "true"`
  receives a projected SA token automatically.
* UXP installed in `crossplane-system`. UXP's backup controller already uses
  Workload Identity (wired by `functions/ctp/function/workload_identity.py`) when
  `spec.parameters.backup.enabled: "yes"`.

This composition deliberately does **not** install Azure providers or a
generic Azure `ProviderConfig` inside the inner cluster: a control plane
created with this package may be used to manage resources in Azure, AWS,
GCP, on-prem, or any mix. Choosing and configuring the right providers is
the user's call. Everything they need is already on the cluster — issuer,
webhook, identity primitives — so wiring Workload Identity for any future
provider is a `kubectl apply` away.

To grab the AKS cluster's OIDC issuer for follow-on Federated Credential
setup:

```bash
ISSUER=$(kubectl get kubernetescluster.containerservice.azure.m.upbound.io \
  <ctp-id> -n default -o jsonpath='{.status.atProvider.oidcIssuerUrl}')
echo "$ISSUER"
```

Then create your federated credential, e.g. for a provider running under
`upbound-system/upbound-provider-<name>` on the inner UXP:

```bash
az identity federated-credential create \
  --identity-name <your-identity> \
  --resource-group <rg> \
  --name <some-name> \
  --issuer "$ISSUER" \
  --subject 'system:serviceaccount:upbound-system:<provider-sa>' \
  --audiences api://AzureADTokenExchange
```

## Add-ons

Optional platform add-ons layered on top of UXP. **cert-manager** is installed
unconditionally on every control plane (a free dependency of Knative/k8gb/
ArgoCD Gateway TLS). The **Envoy Gateway** (Kubernetes Gateway API) data plane
is installed only when `k8gb` or `argocd` is enabled; unlike the retired
community ingress-nginx (archived 2026-03-24) it provisions no Azure load
balancer until a `Gateway` exists, so plain control planes pay nothing.

### k8gb (global failover)

When `k8gb.enabled: "yes"`, the control plane becomes a **producer** in the fleet
GSLB architecture (see `docs/ctp-addons-implementation-plan.md`): it installs the
k8gb operator and CoreDNS exposed through an Azure Standard Load Balancer serving
`:53`, and surfaces `status.controlplane.k8gb.coreDNSEndpoint`, `nsName`,
`glueAddresses`, and `delegationRecord` for the parent-side FleetGslb aggregator to
consume. `coreDNSEndpoint` is informational (the observed LB IP); `nsName` is the
k8gb NS name for this cluster; `glueAddresses` are the pinned static IP(s) backing
the NS glue; `delegationRecord` is a ready-to-use multi-line NS + A record
delegation (one NS line plus one A line per glue address) for FleetGslb to write
to the parent zone. Parameters: `dnsZone` (load-balanced zone), `parentZone`,
`clusterGeoTag` (defaults to `azure-<location>-<id>`), and `strategy`
(`failover`/`roundRobin`/`geoip`). See `examples/controlplane/with-k8gb.yaml`.
Unlike AWS EKS, AKS's native cloud provider gives the CoreDNS Service a
UDP-capable Standard LB, so no load-balancer-controller add-on is needed. GSLB is
not yet functional end-to-end - nothing writes the NS delegation until FleetGslb
exists.

**CoreDNS is pinned to a static Public IP.** `glueAddresses` must stay stable
across LB recreates (chart upgrades, node pool changes, etc.), so the
composition reserves a static Azure Standard `PublicIP` (`<id>-k8gb-ip`) in the
cluster's network resource group before installing k8gb. The k8gb Helm
`Release` is emitted unconditionally, and the CoreDNS Service always carries
the `service.beta.kubernetes.io/azure-pip-name` and
`service.beta.kubernetes.io/azure-load-balancer-resource-group` annotations
(the latter hardcodes `<id>-rg`); the Azure cloud provider binds the named
reserved IP to the LB once it is allocated and the RoleAssignment below has
propagated. `glueAddresses` and `delegationRecord` are populated straight from
the pinned `PublicIP`'s `status.atProvider.ipAddress`, not from the observed
Service endpoint.

The CoreDNS Service serves **UDP and TCP :53** (`use_tcp: true` on the k8gb
chart's CoreDNS zone), as k8gb requires. Mixed-protocol LoadBalancer Services
are GA since Kubernetes 1.26; the Azure cloud provider creates one LB rule per
port and protocol on the pinned Public IP.

**Upgrading control planes with k8gb enabled:** earlier releases created the
CoreDNS Service UDP-only, and the Helm upgrade cannot add TCP 53 to it: Service
ports merge on `port`, so the TCP entry merges into the UDP one
([kubernetes/kubernetes#105610](https://github.com/kubernetes/kubernetes/issues/105610)).
Run once per existing child cluster after the upgrade:

```bash
kubectl -n k8gb patch svc k8gb-coredns --type=json \
  -p '[{"op":"add","path":"/spec/ports/-","value":{"name":"tcp-5353","port":53,"protocol":"TCP","targetPort":5353}}]'
```

Later Helm upgrades then leave both ports in place.

Attaching a reserved Public IP to a LoadBalancer Service is itself an Azure
RBAC-guarded operation. The composition grants the AKS cluster's SystemAssigned
identity **Network Contributor** on the Public IP's resource group (not just
the IP itself) via a namespaced `RoleAssignment` (`<id>-k8gb-ip-role`), using
the principal ID read from the composed AKS XR's
`status.aks.identityPrincipalId`. The grant is scoped to the resource group
because the Azure cloud provider lists Public IPs at resource-group scope, not
per-resource; `<id>-rg` holds only this cluster's network resources. This
requires `configuration-azure-aks >= v2.0.3`: on older sub-configurations the
AKS XR does not surface `status.aks.identityPrincipalId`, so the
`RoleAssignment` (and its teardown `Usage`) are never created, the CoreDNS
LoadBalancer cannot attach the reserved Public IP, and k8gb will not become
ready. On teardown, a `Usage` defers releasing the Public IP until the k8gb
`Release` (and the LB referencing the IP) is fully gone.

### ArgoCD

When `argocd.enabled: "yes"`, ArgoCD is installed with a UI exposed via an
Envoy Gateway `Gateway`/`HTTPRoute` (`argocd.hostname`, TLS terminated with a
self-signed cert-manager Certificate) and a root app-of-apps `Application`
pointing at the public git repo `argocd.url`. See
`examples/controlplane/with-argocd.yaml`.

## Examples

See `examples/controlplane/`:

* `basic.yaml` — minimal AKS control plane with UXP (defaults: AKS K8s
  v1.34, 3× `Standard_D2s_v3` nodes, `eastus`).
* `with-backup.yaml` — full feature set: backup chain with Workload
  Identity, scheduled backups, enterprise license, ProviderVPA, Knative
  function runtime.
* `with-k8gb.yaml` — k8gb global-failover producer (operator + CoreDNS via an
  Azure Standard LB + the `status.controlplane.k8gb` contract).
* `with-argocd.yaml` — ArgoCD add-on (UI Gateway/HTTPRoute + root app-of-apps).
* `uxp-ctp-1.yaml` — opinionated production-style example (5 nodes,
  `Standard_D4s_v3`, 15-min backup schedule).

The XR's `spec.parameters.version` is constrained to AKS standard-support
Kubernetes versions: `1.32`, `1.33`, `1.34` (default), `1.35`. Earlier
versions (e.g. `1.31`) require AKS Long-Term Support / Premium tier and are
not enumerated. Verify availability in your target region with
`az aks get-versions --location <loc> -o table`.

## Testing

* Composition tests: `up test run tests/test-controlplane` - 32 tests
  covering basic dispatch, backup, license, schedule, VPA, Knative,
  install-from restore, RBAC, namespace targeting, managementMode, and the
  k8gb/ArgoCD add-ons.
* E2E (real Azure): `up test run tests/e2etest-controlplane --e2e` — a single
  comprehensive test (`controlplane`) that provisions a real AKS cluster and
  exercises the full stack: UXP + Workload-Identity backup + the k8gb producer +
  ArgoCD (behind the `run-e2e-tests` CI label). Auth uses `source: Upbound`
  federation, which requires one federated identity credential matching the
  subject `mcp:solutions/configuration-azure-ctp-uptest-controlplane:provider:provider-azure`
  on the shared `dare-oidc-provider` app — see the test file header.

The E2E test requires:
- A working Azure `ProviderConfig` named `default`, namespaced into
  `platform` (see `examples/install/` for the three flavors).
- An Azure principal with `User Access Administrator` (or `Owner`) when
  `backup.enabled: yes` (see "Required Azure permissions" above).
- Sufficient regional vCPU quota (≥ 20 in the chosen VM family).

## Dynamic provisioning

Beyond the throwaway correctness test above, the same `up test run --e2e`
machinery doubles as a provisioning pipeline for *persistent* control planes.
Two layers are involved: a disposable local KIND control plane that
`up test run --e2e --local` creates automatically (the bootstrap that runs this
package - no Upbound) and the AKS+UXP control plane it provisions (the product
that stays running). The bootstrap solves Crossplane's chicken-and-egg problem: a throwaway
control plane whose only job is to birth, then re-adopt, the real one.

Each control plane's lifecycle is driven by its own
`spec.parameters.managementMode`:

- `Full` (default): the standard Crossplane lifecycle including deletion, and what
  you get if you omit `managementMode`. The provisioning pipeline does not act on
  it - a plain control plane behaves like any other managed resource.
- `Provision`: create + adopt + update, never delete - opt in for a persistent
  control plane. With the deterministic `id`, a run create-or-adopts every resource
  by name, reconciles it to the XR, and orphans it all on teardown. State lives in
  the persistent Azure resources and their naming, not in the bootstrap, so the
  next run re-adopts by `id` and applies any changes.
- `ObserveOnly`: adopt and watch without changing anything (safe take-over), also
  orphaned on teardown.
- `Deprovision`: the pipeline's explicit decommission signal - adopt and delete
  (`Create`/`Observe`/`Delete`, no `Update`, so a drifted cluster is torn down
  rather than reconciled first). `up test`'s teardown returns
  before the ~15-min Azure cascade finishes, so the pipeline keeps KIND alive
  (`--skip-control-plane-cleanup`) and polls until it drains; `az group delete -n
  <id>-rg` is the blunt alternative.

Declare one control plane per file under `controlplanes/<name>.yaml` (just the
`ControlPlane` XR, with its `managementMode`). Two Python E2E tests load this
folder and split it by explicit mode: `tests/provision/reconcile` takes the
`Provision`/`ObserveOnly` control planes (provision/adopt/orphan) and
`tests/provision/decommission` takes the `Deprovision` ones (adopt then delete). A file
without an explicit `managementMode` is ignored by both passes, so a stray file
can't trigger an accidental decommission. Each builds a `source: Secret`
ProviderConfig plus the `azure-creds` Secret from `UP_CLOUD_CREDENTIALS` (which
`up test` injects into the test container) - no template, no `tests/_run` staging.
`.github/workflows/provision.yaml` is a single manual job that classifies the
files and runs the reconcile and/or decommission pass accordingly. See
`controlplanes/README.md` to add or run one. Immutable AKS fields
(`nodes.vmSize`, `nodes.availabilityZones`) reprovision via the backup +
`installFrom` path, not in place.

## Validation

Validated end-to-end on a fresh `up project run --local` dev control plane
plus a real AKS cluster in Azure `eastus`:

| Capability | Status |
| --- | --- |
| `up project build` | ✓ |
| `up test run tests/test-controlplane` (14 tests) | ✓ pass |
| Provisioning: ResourceGroup → VNet/Subnet → AKS → Helm/Kubernetes ProviderConfigs → UXP installed → backup chain + Workload Identity wired | ✓ XR reaches `Ready=True` in ~12 min on a 3-node `Standard_D2s_v3` cluster |
| Enterprise license activated on inner cluster (`LicenseValid=True, plan: enterprise`) with a non-restricted license | ✓ |
| Scheduled `BackupSchedule` fires and writes blobs to the configured Storage Account container | ✓ (`*/5 * * * *` cadence used during validation) |
| `status.controlplane.backup.lastBackupTime` populates from `BackupSchedule.status.lastBackup` | ✓ |
| Workload Identity end-to-end (AKS OIDC issuer → FederatedIdentityCredential → projected SA token → Azure AD token → blob write) | ✓ |
| Clean teardown: XR delete cascades through MR deletion (deletion-order Usages enforced) and the underlying Azure resource group is fully drained | ✓ |

Known caveats:

1. **`BackupSchedule` does not run on create** — UXP's controller waits
   for the next cron boundary before its first run. Manual `Backup` CRs
   work immediately but don't update the Schedule's `lastBackup`. See
   `../PORTING_NOTES.md` §4.5.
2. **StorageAccount and Container** follow `managementMode`. Under `Full`
   (`["*"]`) they are deleted with the XR, before the network: they live in the
   network's resource group, which Azure won't delete while it still holds
   them. The other modes never delete them, so backup data survives XR
   deletion (`["Observe", "Create", "Update", "LateInitialize"]` under
   `Provision`, `["Observe", "Create"]` under `Deprovision`, `["Observe"]`
   under `ObserveOnly`). Copy the backups elsewhere first if you need them
   after deleting a `Full` control plane.
3. **Inner-cluster license** must be a non-`SingleNodeKind` license to
   activate enterprise features (backup execution, ProviderVPA,
   FunctionKnativeRuntime).

For a cross-package porting reference (gotchas applicable to AWS, GCP, and
future cloud variants), see `../PORTING_NOTES.md`.

## Production readiness

The package is functionally complete and verified end-to-end on a real
AKS cluster. Production deployment additionally requires:

- Human sign-off after review of the XR shape, generated child resources,
  and Azure-side resource provisioning in the deployer's own subscription.
- A production-tier Azure principal (Owner or scoped User Access
  Administrator at the subscription/resource-group level).
- An enterprise UXP license without dev-only restrictions.
- Production vCPU quota for the chosen instance family and region.
