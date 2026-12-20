{{- define "aq.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}{{ .Release.Name | trunc 50 | trimSuffix "-" }}
{{- else -}}{{ printf "%s-%s" .Release.Name .Chart.Name | trunc 50 | trimSuffix "-" }}{{- end -}}
{{- end -}}

{{- define "aq.labels" -}}
app.kubernetes.io/name: agentqila
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* selector labels: (dict "ctx" $ "component" "proxy") */}}
{{- define "aq.selector" -}}
app.kubernetes.io/name: agentqila
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "aq.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}{{ default (include "aq.fullname" .) .Values.serviceAccount.name }}
{{- else -}}{{ default "default" .Values.serviceAccount.name }}{{- end -}}
{{- end -}}

{{- define "aq.image" -}}
{{- $tag := required "image.tag is required: build Dockerfile.proxy / Dockerfile.dashboard and set the tag you pushed" .ctx.Values.image.tag -}}
{{- if .ctx.Values.image.registry -}}{{ printf "%s/%s:%s" (trimSuffix "/" .ctx.Values.image.registry) .repo $tag }}
{{- else -}}{{ printf "%s:%s" .repo $tag }}{{- end -}}
{{- end -}}

{{- define "aq.dashboardLiveUrl" -}}
{{ printf "http://%s-dashboard-live:%v" (include "aq.fullname" .) .Values.dashboard.port }}
{{- end -}}

{{/* the Secret mounted at /run/secrets: (dict "ctx" $ "names" (list "dsn" ...)) */}}
{{- define "aq.secretVolume" -}}
- name: secrets
  secret:
    secretName: {{ .ctx.Values.secrets.existingSecret }}
    defaultMode: 0440
    items:
      {{- range .names }}
      {{- $key := index $.ctx.Values.secrets.keys . }}
      - {key: {{ $key }}, path: {{ $key }}}
      {{- end }}
{{- end -}}

{{- define "aq.writableVolumes" -}}
- name: tmp
  emptyDir: {sizeLimit: 256Mi}
{{- end -}}

{{- define "aq.affinity" -}}
{{- with .svc.nodeSelector }}
nodeSelector: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .svc.tolerations }}
tolerations: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .svc.affinity }}
affinity: {{- toYaml . | nindent 2 }}
{{- end }}
{{- if and .svc.topologySpread .svc.topologySpread.enabled }}
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: {{ .svc.topologySpread.topologyKey }}
    whenUnsatisfiable: {{ .svc.topologySpread.whenUnsatisfiable }}
    labelSelector:
      matchLabels: {{- include "aq.selector" (dict "ctx" .ctx "component" .component) | nindent 8 }}
{{- end }}
{{- end -}}

{{/* Dashboard container, shared by dashboard and dashboard-live: (dict "ctx" $ "resources" ...) */}}
{{- define "aq.dashboardContainer" -}}
{{- $v := .ctx.Values -}}
- name: dashboard
  image: {{ include "aq.image" (dict "ctx" .ctx "repo" $v.image.dashboardRepository) }}
  imagePullPolicy: {{ $v.image.pullPolicy }}
  args: ["--host", "0.0.0.0", "--port", "{{ $v.dashboard.port }}"]
  ports:
    - {name: http, containerPort: {{ $v.dashboard.port }}}
  envFrom:
    - configMapRef: {name: {{ include "aq.fullname" .ctx }}-config}
  env:
    - {name: CC_DASHBOARD_PORT, value: "{{ $v.dashboard.port }}"}
    - {name: CC_METRICS_DSN_FILE, value: /run/secrets/{{ $v.secrets.keys.dsn }}}
    - {name: CC_SECRET_KEY_FILE, value: /run/secrets/{{ $v.secrets.keys.secretKey }}}
    - {name: CC_ADMIN_PASSWORD_FILE, value: /run/secrets/{{ $v.secrets.keys.adminPassword }}}
    - {name: CC_DASHBOARD_PUSH_TOKEN_FILE, value: /run/secrets/{{ $v.secrets.keys.pushToken }}}
    - {name: CC_ENCRYPTION_KEY_FILE, value: /run/secrets/{{ $v.secrets.keys.encryptionKey }}}
    - {name: CC_DASHBOARD_USERS_PATH, value: /var/lib/cc/dashboard-users.json}
    - {name: CC_DASHBOARD_SECRET_PATH, value: /var/lib/cc/dashboard-secret.key}
  volumeMounts:
    - {name: secrets, mountPath: /run/secrets, readOnly: true}
    - {name: state, mountPath: /var/lib/cc}
    - {name: tmp, mountPath: /tmp}
  # The dashboard refuses an unknown Host, so readiness runs healthcheck.py (sends the first allowed host to /api/ready).
  startupProbe:
    tcpSocket: {port: http}
    periodSeconds: 5
    failureThreshold: 24
  livenessProbe:      # TCP only: a database outage must take the pod out of rotation, not restart it
    tcpSocket: {port: http}
    periodSeconds: 10
    failureThreshold: 3
  readinessProbe:     # /api/ready: 503 database_unreachable, schema_missing, core_unavailable
    exec: {command: ["python", "/usr/local/bin/healthcheck.py", "dashboard"]}
    periodSeconds: 10
    timeoutSeconds: 6
    failureThreshold: 2
  resources: {{- toYaml .resources | nindent 4 }}
  securityContext: {{- toYaml $v.containerSecurityContext | nindent 4 }}
{{- end -}}
