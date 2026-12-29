{{- define "q.labels" -}}
app.kubernetes.io/name: quaymaster
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}
{{- define "q.pods" -}}
app.kubernetes.io/name: quaymaster
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}
{{- define "q.lease" -}}
{{ dig "kubernetes" "lease" "quaymaster" .Values.settings }}
{{- end }}
