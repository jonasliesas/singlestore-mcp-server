# An open model on the cluster for Studio's Chat (server version)

This recipe puts an open model, served by **Ollama**, in its own namespace on the same Kubernetes cluster as Studio
(Zeus). Studio's **Chat** and **Ask Claude** then use that model instead of Anthropic.

It works the same way as the team's model server for the migration app (`gpt-oss:20b` on Ollama, see the migration repo's
`docs/llm-server-guide.md`). The difference is where it runs: here the model is inside the cluster, so prompts never
leave it.

```
browser ── hub ── user's Studio ── Claude Code (chat engine) ──https──> Ingress ──> Ollama (namespace llm, GPU) ── model on a PVC
```

**Which model:** use `gpt-oss:20b`. It is the open model that calls Studio's tools reliably through Claude Code.
`qwen3-coder:30b` writes tool calls as text, so it can only chat.

## 0. Check first

| Check | Command | Needed |
|---|---|---|
| A GPU node | `kubectl get nodes -o custom-columns=NAME:.metadata.name,GPU:.status.allocatable.nvidia\.com/gpu` | 1 GPU, 16+ GB VRAM (`gpt-oss:20b` needs ~14 GB). On CPU only, chat with tools is far too slow |
| The NVIDIA device plugin / GPU operator | the GPU column above shows a number | yes |
| Egress from the cluster to `registry.ollama.ai` | done once, for the download | yes (or a mirror) |
| Disk | a PVC of 50 Gi for the models | yes |
| A host name + TLS certificate for the model server | e.g. `llm.<internal-domain>`, signed by the CA that Studio already trusts (`SSL_CERT_FILE`, ADMIN-GUIDE §3) | yes: Studio talks to a server outside its own pod only over https |

## 1. Ollama in its own namespace

The pod runs as non-root, holds the model files on a PVC and asks for one GPU. It is reachable only through the
Ingress, and only from the Studio namespace.

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: llm
  labels:
    pod-security.kubernetes.io/enforce: baseline
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: ollama-models, namespace: llm}
spec:
  accessModes: ["ReadWriteOnce"]
  storageClassName: "<storage-class>"
  resources: {requests: {storage: 50Gi}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: ollama, namespace: llm}
spec:
  replicas: 1
  strategy: {type: Recreate}
  selector: {matchLabels: {app: ollama}}
  template:
    metadata: {labels: {app: ollama}}
    spec:
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001, fsGroup: 10001}
      containers:
        - name: ollama
          image: ollama/ollama:<version>          # pin a version; copy it into your registry like Studio's image
          env:
            - {name: HOME, value: /models}         # Ollama keeps its key in $HOME/.ollama
            - {name: OLLAMA_MODELS, value: /models/models}
            - {name: OLLAMA_HOST, value: "0.0.0.0:11434"}
            - {name: OLLAMA_KEEP_ALIVE, value: "24h"}       # keep the model in GPU memory: no 2-minute load per chat
            - {name: OLLAMA_CONTEXT_LENGTH, value: "65536"} # Claude Code's prompts are long
          ports: [{name: http, containerPort: 11434}]
          resources:
            requests: {cpu: "2", memory: 16Gi}
            limits: {memory: 32Gi, nvidia.com/gpu: 1}
          readinessProbe: {httpGet: {path: /api/version, port: http}, periodSeconds: 10}
          volumeMounts: [{name: models, mountPath: /models}]
      # tolerations / nodeSelector for the GPU node pool, if it is tainted
      volumes: [{name: models, persistentVolumeClaim: {claimName: ollama-models}}]
---
apiVersion: v1
kind: Service
metadata: {name: ollama, namespace: llm}
spec:
  selector: {app: ollama}
  ports: [{name: http, port: 11434, targetPort: http}]
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: ollama
  namespace: llm
  annotations:
    nginx.ingress.kubernetes.io/proxy-read-timeout: "600"   # long answers
    nginx.ingress.kubernetes.io/proxy-body-size: "16m"      # long prompts
spec:
  ingressClassName: "<ingress-class>"
  tls: [{hosts: ["llm.<internal-domain>"], secretName: llm-tls}]
  rules:
    - host: "llm.<internal-domain>"
      http: {paths: [{path: /, pathType: Prefix, backend: {service: {name: ollama, port: {name: http}}}}]}
```

**Ollama has no login of its own,** so access is limited with network rules:

- Add a NetworkPolicy in `llm` that lets in only the ingress controller's namespace on 11434.
- On the Ingress, allow only Studio's pods. With ingress-nginx, use `nginx.ingress.kubernetes.io/whitelist-source-range`
  with the cluster's pod range, or keep the host name internal.

Never expose the model server to the internet.

## 2. Download the model (on the cluster, not through a PC)

```bash
kubectl -n llm rollout status deploy/ollama
kubectl -n llm exec deploy/ollama -- ollama pull gpt-oss:20b      # ~14 GB, onto the PVC; once
kubectl -n llm exec deploy/ollama -- ollama list
kubectl -n llm exec deploy/ollama -- ollama run gpt-oss:20b "Say hello in Norwegian"   # first answer loads the model (~1-2 min)
```

**Other models** work the same way: `ollama pull <name>`, then add the name in Studio's Settings.

**No egress to `registry.ollama.ai`?** Pull the model on a machine that has access, copy the `models` folder to the
PVC with a server-side route, and check that `ollama list` shows it.

**Remove a model:** `kubectl -n llm exec deploy/ollama -- ollama rm <name>`.

## 3. Turn Chat on in Studio

1. **An image with Claude Code.** The published image has no Claude Code. Build one with
   `--build-arg INSTALL_CLAUDE=1` from the same tag and give it its own tag:

   ```bash
   docker build -f deploy/Dockerfile --build-arg INSTALL_CLAUDE=1 -t <registry>/speedystore-studio:<version>-claude .
   ```

   Then set that tag in `40-deployment.yaml`.
2. **ConfigMap:** `STUDIO_ASSISTANT: "1"`. Restart the hub with
   `kubectl -n speedystore-studio rollout restart deploy/studio-hub`; users sign in again.
3. **The hub's NetworkPolicy** (`70-networkpolicy.yaml`) must allow egress to the ingress controller on 443 for
   `llm.<internal-domain>`. If the model host uses the same ingress as Viya, this is already allowed.
4. **TLS:** `llm.<internal-domain>`'s certificate must be signed by a CA in Studio's `SSL_CERT_FILE` bundle. On Zeus
   that bundle already holds the SAS CAs.
5. **Each user, once:**
   - In Studio, go to **Settings → Assistant → + LLM on an external server**.
   - Endpoint: `https://llm.<internal-domain>`.
   - Models: `gpt-oss:20b`; default model: `gpt-oss:20b`.
   - Key: leave it empty. Ollama needs none; anything typed is kept encrypted in the user's own secrets file.
   - **Save**, then **Test connection**. It should list `gpt-oss:20b`.
   - Choose this server as the assistant.
6. **Chat:** start a new conversation. The first answer after the pod starts takes a minute or two while the model
   loads; after that, answers start within seconds.

## What to expect

- **Speed:** on an A100, `gpt-oss:20b` reads a 28k-token prompt in ~4 s and writes 130-160 tokens/s (measured on the
  team's server). A smaller GPU is slower, and several users at once share it.
- **Quality:** thinner than Claude on SAS / SingleStore details, and it can't see pictures. Check the SQL it proposes.
  Studio's own rules still hold: changes are previews you confirm, and the cluster stays read-only for the assistant.
- **Context:** 64k. Long conversations get compacted after 10-15 turns with tool output.
- **Data:** prompts, including query text and results the assistant reads, stay in the cluster on the `llm` pod. Nothing
  goes to Anthropic.

## When something does not work

| You see | Do |
|---|---|
| Studio Settings: "Ask Claude is off on this server" | `STUDIO_ASSISTANT` isn't `"1"`, or the hub wasn't restarted |
| "Claude Code (the `claude` command) isn't installed" | The image was built without `INSTALL_CLAUDE=1` |
| Save refuses `http://...` | External servers must use https: use the Ingress host, not the Service address |
| Test connection: certificate error | The model host's CA isn't in `SSL_CERT_FILE` |
| Test connection: timeout | The hub's NetworkPolicy has no egress to the ingress controller, or the Ingress source range blocks the pod |
| "Model gpt-oss:20b is not on the server" | `ollama pull gpt-oss:20b` (step 2); `ollama list` |
| Pod `Pending` | No GPU free, or the GPU node pool's taint isn't tolerated |
| The first answer takes minutes | The model is loading; `OLLAMA_KEEP_ALIVE` keeps it loaded afterwards |
