{{- define "archie.name" -}}
{{- if contains "archie" .Release.Name }}{{ .Release.Name | trunc 50 | trimSuffix "-" }}{{ else }}{{ printf "%s-archie" .Release.Name | trunc 50 | trimSuffix "-" }}{{ end }}
{{- end }}

{{- define "archie.selector" -}}
app.kubernetes.io/name: archie
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "archie.labels" -}}
{{ include "archie.selector" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end }}

{{- define "archie.secret" -}}
{{ .Values.existingSecret | default (include "archie.name" .) }}
{{- end }}

{{- define "archie.tag" -}}
{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end }}

{{/* The API and the worker: one image, one environment, the same volumes, and always the same node. */}}
{{- define "archie.backend" -}}
{{- $name := include "archie.name" .root -}}
{{- with .root.Values.image.pullSecrets }}
imagePullSecrets: {{ toYaml . | nindent 2 }}
{{- end }}
automountServiceAccountToken: false
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  fsGroup: 10001
  fsGroupChangePolicy: OnRootMismatch
  seccompProfile: { type: RuntimeDefault }
{{- with .root.Values.nodeSelector }}
nodeSelector: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .root.Values.tolerations }}
tolerations: {{ toYaml . | nindent 2 }}
{{- end }}
{{- if ne .root.Values.persistence.accessMode "ReadWriteMany" }}
affinity:
  podAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:
      - topologyKey: kubernetes.io/hostname
        labelSelector:
          matchLabels:
            {{- include "archie.selector" .root | nindent 12 }}
            archie/shares-state: "true"
{{- end }}
containers:
  - name: {{ .component }}
    image: {{ .root.Values.image.registry }}/ragkit-api:{{ include "archie.tag" .root }}
    imagePullPolicy: {{ .root.Values.image.pullPolicy }}
    {{- with .command }}
    command: {{ toJson . }}
    {{- end }}
    env:
      {{- range $key, $value := .root.Values.env }}
      - { name: {{ $key }}, value: {{ $value | quote }} }
      {{- end }}
      - name: RAG_QDRANT_URL
        value: {{ if .root.Values.qdrant.enabled }}http://{{ $name }}-qdrant:6333{{ else }}{{ required "set qdrant.url, or qdrant.enabled=true" .root.Values.qdrant.url }}{{ end }}
      # Only the ui service forwards to the API, and it sends a single checked address.
      - { name: RAG_TRUSTED_PROXIES, value: "*" }
    envFrom:
      - secretRef: { name: {{ include "archie.secret" .root }} }
    securityContext:
      allowPrivilegeEscalation: false
      capabilities: { drop: [ALL] }
    resources: {{ toYaml .resources | nindent 6 }}
    {{- if eq .component "api" }}
    ports: [{ name: http, containerPort: 8000 }]
    startupProbe: { httpGet: { path: /api/system/health, port: http }, periodSeconds: 3, failureThreshold: 60 }
    livenessProbe: { httpGet: { path: /api/system/health, port: http }, periodSeconds: 15, timeoutSeconds: 5 }
    readinessProbe: { httpGet: { path: /api/system/ready, port: http }, periodSeconds: 10, timeoutSeconds: 10 }
    {{- end }}
    volumeMounts:
      - { name: state, mountPath: /data/state }
      - { name: models, mountPath: /data/models }
      {{- if .root.Values.persistence.sourcesClaim }}
      - { name: sources, mountPath: /data/sources, readOnly: true }
      {{- end }}
volumes:
  - name: state
    persistentVolumeClaim: { claimName: {{ $name }}-state }
  - name: models
    persistentVolumeClaim: { claimName: {{ $name }}-models }
  {{- if .root.Values.persistence.sourcesClaim }}
  - name: sources
    persistentVolumeClaim: { claimName: {{ .root.Values.persistence.sourcesClaim }}, readOnly: true }
  {{- end }}
{{- end }}
