def app_label($name): {app: $name};
def metadata($name): {name: $name, labels: app_label($name)};
def mount($name; $path): {name: $name, mountPath: $path, readOnly: true};
def config($name): {name: $name, configMap: {name: $name}};
def deployment($name; $containers; $volumes): {
  apiVersion: "apps/v1", kind: "Deployment", metadata: metadata($name),
  spec: {replicas: 1, selector: {matchLabels: app_label($name)}, template: {
    metadata: {labels: app_label($name)}, spec: {containers: $containers, volumes: $volumes}
  }}
};
def service($name; $ports): {
  apiVersion: "v1", kind: "Service", metadata: metadata($name), spec: {
    selector: app_label($name), ports: [$ports[] | {name: "tcp-\(.)", port: ., targetPort: .}]
  }
};
def http($name; $version; $bind): {
  name: "app", image: "python:3.12.12-slim-bookworm",
  command: ["python", "-u", "/app/http_service.py", "--name", $name, "--version", $version,
            "--bind", $bind, "--port", "8080", "--control-port", "18080"],
  volumeMounts: [mount("lab-fixtures"; "/app"), mount("lab-fixtures"; "/fixtures")]
};
def envoy($name): {
  name: "envoy", image: "envoyproxy/envoy:v1.40.2", command: ["envoy"],
  args: ["-c", "/etc/envoy/study/\($name).yaml", "--concurrency", "2", "--disable-hot-restart"],
  securityContext: {runAsUser: 0},
  volumeMounts: [mount("lab-config"; "/etc/envoy/study"), mount("lab-certs"; "/certs")]
};
def certs: {name: "lab-certs", secret: {secretName: "lab-certs"}};
def proxyVolumes: [config("lab-config"), certs];
def proxy($name; $ports): deployment($name; [envoy($name)]; proxyVolumes), service($name; $ports);
def sidecar($letter):
  "sidecar-\($letter)" as $name |
  deployment($name; [envoy($name), http("app-\($letter)"; "1.0"; "127.0.0.1")]; proxyVolumes + [config("lab-fixtures")]),
  service($name; [15006]);
def origin($letter):
  "tls-\($letter)" as $name |
  deployment($name; [{name: "origin", image: "python:3.12.12-slim-bookworm",
    command: ["python", "-u", "/fixtures/tls_origin.py", $name, "partner-\($letter).test"],
    volumeMounts: [mount("lab-fixtures"; "/fixtures"), mount("lab-certs"; "/certs")]
  }]; [config("lab-fixtures"), certs]), service($name; [8443]);
def auth($name; $command):
  deployment($name; [{name: $name, image: "envoy-study-policy:local", imagePullPolicy: "Never", command: $command}]; []),
  service($name; [8080]);
def peer($name; $port): {to: [{podSelector: {matchLabels: app_label($name)}}], ports: [{port: $port}]};

{apiVersion: "v1", kind: "List", items: [
  deployment("stable"; [http("stable"; "1.0"; "0.0.0.0")]; [config("lab-fixtures")]), service("stable"; [8080]),
  deployment("canary"; [http("canary"; "2.0"; "0.0.0.0")]; [config("lab-fixtures")]), service("canary"; [8080]),
  sidecar("a"), sidecar("b"), sidecar("c"), proxy("envoy"; [8080, 8443]), proxy("egress"; [15008]),
  origin("a"), origin("b"), auth("authz"; ["python", "-u", "authz.py"]), auth("jwks"; ["python", "-u", "jwks.py", "serve"]),
  deployment("otel"; [{name: "otel", image: "otel/opentelemetry-collector:0.146.1",
    args: ["--config=/fixtures/otel.yaml"], volumeMounts: [mount("lab-fixtures"; "/fixtures")]
  }]; [config("lab-fixtures")]), service("otel"; [4317]),
  {apiVersion: "v1", kind: "PersistentVolumeClaim", metadata: {name: "xds-state"},
    spec: {accessModes: ["ReadWriteOnce"], resources: {requests: {storage: "128Mi"}}}},
  deployment("xds"; [{name: "xds", image: "envoy-study-xds:local", imagePullPolicy: "Never",
    volumeMounts: [{name: "state", mountPath: "/state"}]
  }]; [{name: "state", persistentVolumeClaim: {claimName: "xds-state"}}]), service("xds"; [18000, 18001]),
  {apiVersion: "networking.k8s.io/v1", kind: "NetworkPolicy", metadata: {name: "caller-egress"}, spec: {
    podSelector: {matchExpressions: [{key: "app", operator: "In", values: ["sidecar-a", "sidecar-c"]}]},
    policyTypes: ["Egress"], egress: [
      peer("sidecar-b"; 15006), peer("egress"; 15008), peer("otel"; 4317), peer("xds"; 18000),
      {to: [{namespaceSelector: {matchLabels: {"kubernetes.io/metadata.name": "kube-system"}},
             podSelector: {matchLabels: {"k8s-app": "kube-dns"}}}],
       ports: [{protocol: "UDP", port: 53}, {protocol: "TCP", port: 53}]}
    ]
  }}
]}
