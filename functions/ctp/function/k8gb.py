"""04b-k8gb — k8gb operator + CoreDNS producer (docs/ctp-addons-implementation-plan.md).

Installs the k8gb operator and its CoreDNS on the child cluster, exposing
CoreDNS via an Azure Standard LoadBalancer serving UDP and TCP :53, and
observes that Service so the XR can surface the k8gb status contract (coreDNSEndpoint +
nsName + glueAddresses + delegationRecord) for the FleetGslb aggregator to consume.

- Chart pinned to v0.20.0. `installLegacyCrds: true` (set explicitly below) keeps
  the `k8gb.absa.oss/v1beta1` `Gslb` CRD group installed alongside the new
  `k8gb.io/v1beta1`, so configuration-resilient-ctp's consumer contract holds and
  does not depend on the chart default.
- `extdns.enabled: false`: this package is a producer only; the parent-side
  FleetGslb writes the NS delegation, not per-child external-dns.
- CoreDNS is exposed by a plain `type: LoadBalancer` Service; AKS provisions an
  Azure Standard LB that supports UDP natively, so no LB-controller add-on is
  needed (unlike AWS EKS). A pinned Standard PublicIP MR keeps the NS glue
  stable across LB recreates. The Release (with the azure-pip-name annotation)
  is emitted only once the RoleAssignment that lets the cluster attach the
  Public IP is Ready: a CoreDNS Service created before it makes the Azure cloud
  provider fail and back off for minutes, CoreDNS crash-loops until k8gb sees
  the LB IP, and the Helm wait times out. rollbackLimit retries a failed
  install anyway (provider-helm leaves a failed release alone without it).
  The observe Object below reads the resulting LB endpoint back.
- The Helm release name is pinned to `k8gb` (external-name) so its CoreDNS
  Service is `k8gb-coredns` in namespace `k8gb`, the name k8gb expects.
"""

from crossplane.function import resource


def add_k8gb_resources(rsp, id_val, k8gb_param, geo_tag, ext_geo_tags,
                       k8gb_deployed, location, provider_config, public_ip_id,
                       cluster_principal_id, config, release_allowed=True):
    dns_zone = k8gb_param.get("dnsZone", "")
    parent_zone = k8gb_param.get("parentZone", "")

    values = {
        "k8gb": {
            "deployCrds": True,
            "deployRbac": True,
            # Explicit (not relying on the chart default): keeps the legacy
            # k8gb.absa.oss/v1beta1 Gslb CRD for the resilient-ctp consumer.
            "installLegacyCrds": True,
            "clusterGeoTag": geo_tag,
            "extGslbClustersGeoTags": ext_geo_tags,
            "dnsZones": [
                {
                    "loadBalancedZone": dns_zone,
                    "parentZone": parent_zone
                }
            ],
            "edgeDNSServers": ["1.1.1.1"]
        },
        # Producer only — the parent (FleetGslb) writes the NS delegation.
        "extdns": {"enabled": False},
        # AKS provisions an Azure Standard LB with native UDP support; a plain
        # LoadBalancer Service is enough (no cloud LB-controller annotations).
        # k8gb needs CoreDNS on UDP and TCP :53; use_tcp adds TCP 53 to the
        # Service (the chart default, kept explicit). Mixed-protocol
        # LoadBalancer Services are GA since Kubernetes 1.26, and the Azure
        # cloud provider builds one LB rule per port and protocol.
        "coredns": {
            "serviceType": "LoadBalancer",
            "servers": [
                {
                    "zones": [{"zone": ".", "use_tcp": True}],
                    "port": 5353,
                    "servicePort": 53,
                    "plugins": [
                        {"name": "prometheus", "parameters": "0.0.0.0:9153"}
                    ]
                }
            ]
        }
    }

    # Pinned Standard Public IP so the CoreDNS NS glue is stable across LB
    # recreates. Lives in the cluster's network RG (network-id label selector,
    # same as workload_identity.py). Read back via extract_k8gb_public_ip.
    public_ip_mr = {
        "apiVersion": "network.azure.m.upbound.io/v1beta1",
        "kind": "PublicIP",
        "metadata": {
            "name": f"{id_val}-k8gb-ip",
            "namespace": config["namespace"],
            "annotations": {
                "crossplane.io/composition-resource-name": "k8gb-ip"
            }
        },
        "spec": {
            "forProvider": {
                "location": location,
                "sku": "Standard",
                "allocationMethod": "Static",
                "resourceGroupNameSelector": {
                    "matchLabels": {
                        "azure.platform.upbound.io/network-id": id_val
                    }
                }
            },
            "providerConfigRef": {
                "name": provider_config,
                "kind": "ProviderConfig"
            }
        }
    }
    resource.update(rsp.desired.resources["k8gb-ip"], public_ip_mr)

    # Network Contributor on the Public IP's resource group so the AKS
    # SystemAssigned cluster identity can attach it to the CoreDNS
    # LoadBalancer. The Azure cloud provider lists Public IPs at resource-group
    # scope (not per-resource), so the grant is scoped to the RG rather than
    # just the IP; `{id}-rg` holds only this cluster's network resources. The
    # v2 namespaced RoleAssignment has no principalIdRef/scopeRef resolvers, so
    # both are literal and the emit waits until the principalId and the Public
    # IP resource ID are observed.
    if public_ip_id and cluster_principal_id:
        role_assignment = {
            "apiVersion": "authorization.azure.m.upbound.io/v1beta1",
            "kind": "RoleAssignment",
            "metadata": {
                "name": f"{id_val}-k8gb-ip-role",
                "namespace": config["namespace"],
                "annotations": {
                    "crossplane.io/composition-resource-name": "k8gb-ip-role"
                }
            },
            "spec": {
                "forProvider": {
                    "principalId": cluster_principal_id,
                    "principalType": "ServicePrincipal",
                    "skipServicePrincipalAadCheck": True,
                    "roleDefinitionName": "Network Contributor",
                    "scope": public_ip_id.split("/providers/")[0]
                },
                "providerConfigRef": {
                    "name": provider_config,
                    "kind": "ProviderConfig"
                }
            }
        }
        resource.update(rsp.desired.resources["k8gb-ip-role"], role_assignment)

    # Bind the reserved IP to the CoreDNS LoadBalancer Service unconditionally
    # (this only derives from id_val).
    values["coredns"]["service"] = {
        "annotations": {
            "service.beta.kubernetes.io/azure-pip-name": f"{id_val}-k8gb-ip",
            "service.beta.kubernetes.io/azure-load-balancer-resource-group": f"{id_val}-rg"
        }
    }

    release_annotations = {
        "crossplane.io/composition-resource-name": "k8gb-release",
        # Pin the Helm release name so CoreDNS is `k8gb-coredns` in ns `k8gb`.
        "crossplane.io/external-name": "k8gb"
    }
    if k8gb_deployed:
        release_annotations["crossplane.io/ready"] = "True"

    release = {
        "apiVersion": "helm.m.crossplane.io/v1beta1",
        "kind": "Release",
        "metadata": {
            "name": f"{id_val}-k8gb",
            "namespace": config["namespace"],
            "annotations": release_annotations
        },
        "spec": {
            "forProvider": {
                "chart": {
                    "name": "k8gb",
                    "repository": "https://www.k8gb.io",
                    # renovate: datasource=helm depName=k8gb registryUrl=https://www.k8gb.io
                    # Pinned: Gslb CRD group is the producer/consumer contract; legacy CRDs stay on.
                    "version": "v0.20.0"
                },
                "namespace": "k8gb",
                "skipCreateNamespace": False,
                "wait": True,
                # Covers the transient wait for the Public IP to allocate and
                # the RoleAssignment to propagate before the LB attaches it.
                # Kept below provider-helm's default reconcile timeout (~10m)
                # so the wait completes within the reconcile budget.
                "waitTimeout": "8m",
                "values": values
            },
            # A failed install (e.g. the wait timed out) is uninstalled and
            # retried instead of staying failed.
            "rollbackLimit": 3,
            "providerConfigRef": {
                "name": id_val,
                "kind": "ProviderConfig"
            }
        }
    }
    if release_allowed:
        resource.update(rsp.desired.resources["k8gb-release"], release)

    # Observe-only Object on the child CoreDNS Service to read its LB endpoint.
    coredns_observe = {
        "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
        "kind": "Object",
        "metadata": {
            "name": f"{id_val}-k8gb-coredns",
            "namespace": config["namespace"],
            "annotations": {
                "crossplane.io/composition-resource-name": "k8gb-coredns-observe"
            }
        },
        "spec": {
            "managementPolicies": ["Observe"],
            "forProvider": {
                "manifest": {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "metadata": {
                        "name": "k8gb-coredns",
                        "namespace": "k8gb"
                    }
                }
            },
            "providerConfigRef": {
                "name": id_val,
                "kind": "ProviderConfig"
            }
        }
    }
    resource.update(rsp.desired.resources["k8gb-coredns-observe"], coredns_observe)
