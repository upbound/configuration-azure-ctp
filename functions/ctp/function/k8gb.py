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
  needed (unlike AWS EKS). A pinned Standard PublicIP keeps the NS glue
  stable across LB recreates. It lives in the AKS node resource group, where
  the cluster identity already has rights, so nothing has to be granted
  first; a grant elsewhere took up to 25+ minutes to take effect. The IP
  shares the cluster's lifetime. The Release waits for the IP's address, so
  the LB is created with it. rollbackLimit retries a failed install
  (provider-helm leaves a failed release alone otherwise).
  The observe Object below reads the resulting LB endpoint back.
- The Helm release name is pinned to `k8gb` (external-name) so its CoreDNS
  Service is `k8gb-coredns` in namespace `k8gb`, the name k8gb expects.
"""

from crossplane.function import resource


def add_k8gb_resources(rsp, id_val, k8gb_param, geo_tag, ext_geo_tags,
                       k8gb_deployed, location, provider_config,
                       node_resource_group, observed_lb_annotations, config,
                       release_allowed=True):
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

    # The node resource group (MC_...) exists once the cluster does, and the
    # cluster identity has Contributor there, so attaching the IP needs no
    # role assignment: https://learn.microsoft.com/en-us/azure/aks/static-ip
    if node_resource_group:
        public_ip_mr = {
            "apiVersion": "network.azure.m.upbound.io/v1beta1",
            "kind": "PublicIP",
            "metadata": {
                "name": f"{id_val}-k8gb-nrg-ip",
                "namespace": config["namespace"],
                "annotations": {
                    "crossplane.io/composition-resource-name": "k8gb-nrg-ip"
                }
            },
            "spec": {
                "forProvider": {
                    "location": location,
                    "sku": "Standard",
                    "allocationMethod": "Static",
                    "resourceGroupName": node_resource_group
                },
                "providerConfigRef": {
                    "name": provider_config,
                    "kind": "ProviderConfig"
                }
            }
        }
        resource.update(rsp.desired.resources["k8gb-nrg-ip"], public_ip_mr)

        # The RG is set explicitly: the docs don't say which RG the cloud
        # provider searches without it.
        values["coredns"]["service"] = {
            "annotations": {
                "service.beta.kubernetes.io/azure-pip-name": f"{id_val}-k8gb-nrg-ip",
                "service.beta.kubernetes.io/azure-load-balancer-resource-group": node_resource_group
            }
        }
    elif observed_lb_annotations:
        # Upgrade from the <id>-rg IP before the AKS XR reports its node RG:
        # keep the existing Release's binding rather than uninstall k8gb.
        values["coredns"]["service"] = {"annotations": observed_lb_annotations}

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
                # Covers the LB attaching the IP and CoreDNS becoming ready.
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
