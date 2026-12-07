{{- define "price-bot.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: price-bot-system
{{- end -}}
