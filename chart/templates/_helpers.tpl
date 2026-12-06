{{/* Per-role MCP key, derived from the Terraform-generated toolsKey. Usage: include "swarm.toolKey" (list $ "infra") */}}
{{- define "swarm.toolKey" -}}
{{- $root := index . 0 -}}
{{- printf "%s:%s" (required "toolsKey is set by Terraform" $root.Values.toolsKey) (index . 1) | sha256sum -}}
{{- end -}}

{{/* Nested-cluster manifests applied by the installer's sync loop: one MCP server per role, all pointing
at agentgateway with that role's key, and the static agents from values. */}}
{{- define "swarm.nestedAgents" -}}
{{- range $role, $_ := .Values.mcp.roles }}
apiVersion: api.kagent.dev/v1alpha3
kind: RemoteMCPServer
metadata: {name: tools-{{ $role }}, namespace: kagent}
spec:
  description: Swarm tools for the {{ $role }} role, through agentgateway
  protocol: STREAMABLE_HTTP
  url: https://{{ $.Values.hosts.tasks }}/mcp
  timeout: 120s
  headersFrom:
    - name: Authorization
      valueFrom: {type: Secret, name: swarm-tool-keys, key: {{ $role }}}
---
{{- end }}
{{- range $name, $a := .Values.agents }}
apiVersion: api.kagent.dev/v1alpha3
kind: Agent
metadata:
  name: {{ $name }}
  namespace: kagent
  annotations:
    swarm.montalabs.com/role: {{ $a.role }}
    swarm.montalabs.com/title: {{ $a.title | quote }}
    swarm.montalabs.com/reports-to: {{ $a.reportsTo }}
    swarm.montalabs.com/heartbeat-minutes: {{ $a.heartbeatMinutes | default 0 | quote }}
    swarm.montalabs.com/routine: {{ $a.routine | default "" | quote }}
spec:
  harnessRef: {name: codex-default}
  template:
    inline:
      description: {{ $a.description | quote }}
      modelConfig: {name: default-model-config}
      systemPrompt: |
{{ printf "%s\n%s" $a.prompt ($.Files.Get "files/manual.md") | indent 8 }}
      tools:
        - mcp:
            server: {kind: RemoteMCPServer, name: tools-{{ $a.role }}}
---
{{- end }}
{{- end -}}

{{/* The app image, pinned by digest when CI packages the chart. */}}
{{- define "swarm.image" -}}
{{- if .Values.image.digest -}}{{ .Values.image.repository }}@{{ .Values.image.digest }}{{- else -}}{{ .Values.image.repository }}:{{ .Values.image.tag }}{{- end -}}
{{- end }}

{{- define "swarm.pullSecrets" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
{{- range . }}
  - name: {{ . }}
{{- end }}
{{- end }}
{{- end }}
