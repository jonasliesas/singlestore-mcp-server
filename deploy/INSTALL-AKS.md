# Installing SAS SpeedyStore Studio on AKS: the runbook

This is the short path for one customer install on Azure Kubernetes Service, next to the customer's SAS Viya and SAS
SpeedyStore (SingleStore). It takes about an hour once the values in step 0 are known. The background for each step
(why, what it secures, every option) is in [ADMIN-GUIDE.md](ADMIN-GUIDE.md); every setting is in
[README.md](README.md#settings-environment).

**What gets installed:** one namespace `speedystore-studio` and one pod, the *hub*. Users open
`https://studio.<domain>`, sign in with their SAS user on the customer's SAS Logon, and each gets their own Studio
process in that pod, with their own folder on a volume. Studio reaches SingleStore with each user's own database user
and SAS Viya with the user's own token.

Nothing changes in the Viya namespace except one OAuth client in SAS Logon (step 3). If the customer doesn't want that
client, use the paste fallback instead.

**Recommended for the first day:** the hub only, with notebooks off. The Studio repository (step 7) is optional. The
kernel gateway for notebooks is a later step ([ADMIN-GUIDE §9](ADMIN-GUIDE.md#9-notebooks-on-the-kernel-gateway-studio_notebooksgateway-step-2a)).

## 0. Collect before the meeting

| Value | Example / how to find it | Used in |
|---|---|---|
| Image version | the latest release, see [Releases](https://github.com/jonasliesas/singlestore-mcp-server/releases) | 40 |
| Registry the AKS pulls from | ACR `<acr>.azurecr.io`; `az aks check-acr -g <rg> -n <aks> --acr <acr>.azurecr.io` | 40 |
| Studio host name + TLS certificate | `studio.<customer-domain>`; cert-manager issuer (`kubectl get clusterissuer`) or a cert + key | 10, 60 |
| Ingress class and its namespace | `kubectl get ingressclass`; Viya's ingress-nginx is usually class `nginx` in `ingress-nginx` | 60, 70 |
| Storage class (RWO) | `kubectl get storageclass`; on AKS `managed-csi` (Azure Disk) | 30 |
| Viya URL | `https://<viya-host>`, the same one users' browsers open | 10 |
| SingleStore address | in the same AKS: `kubectl -n <viya-ns> get svc \| grep -i singlestore`, port 3306 | 10, 70 |
| Network policy engine | `az aks show -g <rg> -n <aks> --query networkProfile.networkPolicy -o tsv` (`azure`, `calico`, `cilium` or `none`) | 70 |
| Studio admins | SAS user ids, comma-separated | 10 |
| SAS groups | created in SAS Environment Manager: `SpeedyStoreStudioUsers` (and later `...Notebooks`, `...Monitor`) | 10 |
| SingleStore users | each Studio user needs their own database user with the grants they should have | - |

## 1. Get the files and the image

Run this on the admin's workstation or the jump host that holds `kubectl` for this AKS.

```bash
git clone --branch v<version> https://github.com/jonasliesas/singlestore-mcp-server.git
cp -r singlestore-mcp-server/deploy/k8s ./studio-<customer>        # fill in this copy; never commit it
```

The image is public at `ghcr.io/jonasliesas/speedystore-studio:<version>`. Copy it into the customer's ACR. The copy
runs server-side in Azure, so nothing passes through the workstation:

```bash
az acr import --name <acr> --source ghcr.io/jonasliesas/speedystore-studio:<version> --image speedystore-studio:<version>
```

If the AKS has outbound access to ghcr.io, it can also pull the image from there directly. If the AKS isn't attached to
the ACR, use an `imagePullSecrets` entry in `40-deployment.yaml`.

## 2. Namespace

```bash
kubectl apply -f studio-<customer>/00-namespace.yaml     # Pod Security "restricted"; the pod meets it
```

## 3. Sign-in client in SAS Logon (Viya admin)

Register the confidential client `speedystore-studio` with the redirect URI `https://studio.<domain>/oauth/callback`.
It must be exactly `STUDIO_PUBLIC_URL` + `/oauth/callback`. The commands are in [ADMIN-GUIDE §2](ADMIN-GUIDE.md#2-oauth-client-in-sas-logon-preferred-sign-in).

Keep the client secret for step 5. Without a client, set `STUDIO_OAUTH_MODE: "paste"` and an empty
`STUDIO_OAUTH_CLIENT_ID`. Users then paste a code from SAS Logon once per sign-in.

## 4. Fill in the files

Search the copy for `<`: every placeholder is in angle brackets.

```bash
grep -n '<' studio-<customer>/*.yaml | grep -v '^\s*#'
```

- **`10-configmap.yaml`:**
  - `STUDIO_PUBLIC_URL`, `STUDIO_VIYA_URL` and `STUDIO_VIYA_NAME`.
  - `STUDIO_ADMINS` and the group names.
  - `STUDIO_DEFAULT_S2_HOST` (for example `svc-...-ddl.<viya-ns>.svc.cluster.local`) and `STUDIO_DEFAULT_S2_DATABASE`.
  - Leave `STUDIO_NOTEBOOKS: "off"` for the first day.
- **`30-pvc.yaml`:** `storageClassName: managed-csi`, or the class you found in step 0.
- **`40-deployment.yaml`:**
  - `image: <acr>.azurecr.io/speedystore-studio:<version>`.
  - Uncomment the `SSL_CERT_FILE` / `studio-ca` lines only if Viya's certificate comes from a private CA (step 6).
- **`60-ingress.yaml`:** the host twice, `ingressClassName`, and the cert-manager annotation (or the `studio-tls`
  Secret in step 5).
- **`70-networkpolicy.yaml`:** see step 6. On AKS, when SingleStore and the Viya ingress are in the same cluster, use the
  namespace rules (commented in the file) instead of the IP rules.

## 5. Secrets

```bash
kubectl -n speedystore-studio create secret generic studio-secrets \
  --from-literal=STUDIO_MASTER_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" \
  --from-literal=STUDIO_OAUTH_CLIENT_SECRET="$CLIENT_SECRET"
#   add --from-literal=STUDIO_COLLECTOR_PASSWORD=... only with the Studio repository (step 7)
kubectl -n speedystore-studio create secret tls studio-tls --cert=<cert.pem> --key=<key.pem>   # unless cert-manager issues it
```

Keep `STUDIO_MASTER_KEY` in the customer's vault, outside the volume backups. If it is lost, users must enter their
saved SingleStore passwords again. Nothing else is lost.

## 6. Network and certificates: check before you apply

- **NetworkPolicy needs an engine.**
  - If step 0 said `none`, the policies are accepted but do nothing. Studio still works.
  - Tell the customer, or enable Azure NPM, Calico or Cilium.
- **Ingress controller (in):** set `<ingress-controller-namespace>` to the namespace of the controller that serves
  `ingressClassName`.
- **SingleStore (out), in the same AKS:** use the `namespaceSelector` rule for the Viya / SingleStore namespace on 3306.
  An `ipBlock` with a Service IP doesn't match pod traffic.
- **Viya (out):**
  - Studio calls `STUDIO_VIYA_URL`. When that host name resolves to the load balancer of an ingress controller in the
    same AKS, the traffic is routed in-cluster to the controller's pods, so an `ipBlock` with the LB address doesn't match.
  - Allow that controller's namespace on 443 instead (the commented rule).
  - If Viya is on another cluster, use the IP rule.
- **The other direction:** if the Viya namespace has its own NetworkPolicies, the Viya / SingleStore side must allow
  namespace `speedystore-studio` in on 3306 and through the ingress. That change belongs to the team that owns Viya.
- **Viya's certificate:** with a public CA (the usual case for SAS Cloud host names), nothing is needed. With a private
  CA, build the CA bundle as in [ADMIN-GUIDE §3](ADMIN-GUIDE.md#3-dns-tls-ingress): the image's public CAs plus the
  customer's, in the ConfigMap `studio-ca`. Without it every sign-in fails with `CERTIFICATE_VERIFY_FAILED`.

## 7. Studio repository (optional, can come later)

The Studio repository keeps the shared query history, plan cache and monitor history in a database `SSSTUDIO`, so they
survive a new pod and every user sees the same history.

A DBA creates the database and the service account with the SQL in
[ADMIN-GUIDE §7b](ADMIN-GUIDE.md#7b-studio-repository-ssstudio). Then add `STUDIO_COLLECTOR_PASSWORD` to `studio-secrets`.

Without it, each user's Studio keeps its own history on the volume.

## 8. Apply

```bash
cd studio-<customer>
kubectl apply -f 10-configmap.yaml -f 30-pvc.yaml -f 40-deployment.yaml -f 50-service.yaml -f 60-ingress.yaml -f 70-networkpolicy.yaml
kubectl -n speedystore-studio rollout status deploy/studio-hub
kubectl -n speedystore-studio logs deploy/studio-hub | grep hub_start
```

Then create a DNS record so that `studio.<domain>` points at the ingress controller's external IP
(`kubectl -n <ingress-ns> get svc`).

## 9. Check it

```bash
# From the pod: Viya (TLS trust + egress) and SingleStore (egress)
kubectl -n speedystore-studio exec deploy/studio-hub -- python -c "import urllib.request as u; print(u.urlopen('https://<viya-host>/SASLogon/', timeout=10).status)"
kubectl -n speedystore-studio exec deploy/studio-hub -- python -c "import socket; socket.create_connection(('<singlestore-host>', 3306), 10); print('3306 ok')"
curl -s https://studio.<domain>/healthz            # {"ok": true, ...}
```

Then sign in as an admin:

1. Open `https://studio.<domain>`, click **Sign in with SAS**, and sign in on SAS Logon.
2. Studio opens on Connections. Fill in your SingleStore user and password, click **Test**, then **Save**.
3. Run a query in the SQL Editor, and a SAS cell or the Viya part of Connections.
4. Check that `https://studio.<domain>/admin` shows you, your Studio and its memory.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `ImagePullBackOff` | The AKS isn't attached to the ACR (`az aks update -g <rg> -n <aks> --attach-acr <acr>`), or a pull secret is missing |
| Pod `Pending`, PVC `Pending` | Wrong `storageClassName`; `kubectl -n speedystore-studio describe pvc studio-data` |
| Pod rejected: "violates PodSecurity" | A changed securityContext; the manifests as shipped meet `restricted` |
| 502 / 504 from the ingress | The policy's `<ingress-controller-namespace>` label is wrong, or the Service / port name was changed |
| SAS Logon: "Invalid redirect" | The registered `redirect_uri` isn't exactly `STUDIO_PUBLIC_URL` + `/oauth/callback` (scheme, host, no trailing `/`) |
| Sign-in: `CERTIFICATE_VERIFY_FAILED` | Viya's CA isn't trusted: add the CA bundle (step 6) |
| Sign-in hangs, then fails | Egress to Viya is blocked: use the namespace rule for an in-cluster ingress (step 6) |
| "<user> isn't allowed to use this Studio" | The user isn't a direct member of `STUDIO_USERS_GROUP`; the audit line `login_denied` gives the reason |
| SingleStore Test times out | Egress to 3306 is blocked, or the Viya-side policy doesn't let the namespace in |
| Admin page: repository "off" / errors | `STUDIO_COLLECTOR_PASSWORD` is missing, or `STUDIO_DEFAULT_S2_HOST` / `_PORT` differ from the collector's |

Logs:

- `kubectl -n speedystore-studio logs deploy/studio-hub` shows the audit lines.
- Each user's Studio writes `/data/users/<id>/state/studio.log`.
- Nothing logs passwords or tokens.

## Upgrade and removal

- **Upgrade:** import the new tag (step 1) and set it in `40-deployment.yaml`. Then run
  `kubectl apply -f 40-deployment.yaml`. Users sign in again; their folders stay.
- **Remove:** `kubectl delete namespace speedystore-studio` deletes the users' folders with the PVC. Also delete the
  SAS Logon client (ADMIN-GUIDE §2) and, if it was used, the `SSSTUDIO` database and its service account.
- **A second customer on the same AKS:** install into another namespace. Every manifest names `speedystore-studio`,
  so change it in all of them (`sed -i 's/namespace: speedystore-studio/namespace: <ns>/'`, plus `00-namespace.yaml`).
